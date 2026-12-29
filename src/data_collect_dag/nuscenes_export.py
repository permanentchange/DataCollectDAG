#!/usr/bin/env python3
"""Export closed raw recordings to the Custom nuScenes delivery format."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
from contextlib import nullcontext
from pathlib import Path
import uuid
from typing import Any, Callable, Dict, Optional
from zipfile import BadZipFile

import numpy as np

from data_collect_dag.calibration import read_extrinsics
from data_collect_dag.camera_calibration import read_camera_matrix, read_resolution
from data_collect_dag.config import validate_storage_name
from data_collect_dag.raw_data import interpolate_pose, load_raw_cloud, rotation_quaternion
from data_collect_dag.ros_messages import _parse_pointcloud_message
from data_collect_dag.ros_tools import add_continuity_arguments
from data_collect_dag.storage import nearest_existing_path
from data_collect_dag.transforms import quaternion_to_rotation_matrix, quaternion_to_rotation_matrix_many


TABLES = ("recording", "scene", "sensor", "calibrated_sensor", "sample", "sample_data", "ego_pose")
ProgressCallback = Optional[Callable[[Dict[str, Any]], None]]


def _progress(callback: ProgressCallback, **event: Any) -> None:
    if callback is not None:
        try:
            callback(event)
        except Exception as exc:
            # Observation error handlers must not mistake a callback failure
            # for corrupt media and silently exclude otherwise valid groups.
            raise RuntimeError(f"export progress callback failed: {exc}") from exc


def _progress_frames(rows, report, callback: ProgressCallback):
    """Count visited groups even when validation or scene selection skips one."""
    before = report["saved"]
    for processed, row in enumerate(rows):
        _progress(callback, processed=processed, frame_index=row["frame_index"],
                  operation="validate", sensor=None)
        yield row
        valid = report["saved"] - before
        _progress(callback, processed=processed + 1, valid=valid, excluded=processed + 1 - valid,
                  operation=None, sensor=None)


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _token(recording: str, value: str) -> str:
    return uuid.uuid5(uuid.UUID(hex=recording), value).hex


def _poses(path: Path, max_gap_ms=150):
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    epochs, current, previous, segment = [], [], None, 0
    def finish():
        if current:
            epochs.append(current[:])
    for row in rows:
        try:
            stamp = int(row["timestamp_ns"])
            position = [float(row[k]) for k in ("x", "y", "z")]
            quaternion = [float(row[k]) for k in ("qx", "qy", "qz", "qw")]
            declared = int(row.get("pose_segment", 0))
            receive = int(row.get("receive_timestamp_ns") or 0)
            if stamp <= 0 or not np.isfinite(position + quaternion).all() or not np.linalg.norm(quaternion):
                raise ValueError("invalid pose")
        except (ValueError, KeyError, TypeError):
            segment += 1
            continue
        if previous is not None:
            if stamp <= previous[0] or declared != previous[1]:
                finish()
                current.clear()
                segment += 1
            elif stamp - previous[0] > max_gap_ms * 1e6:
                segment += 1
        current.append((stamp, position, quaternion, segment, receive))
        previous = stamp, declared
    finish()
    result = []
    for epoch in epochs:
        if len(epoch) >= 2:
            result.append((np.array([r[0] for r in epoch], dtype=np.int64),
                           np.array([r[1] for r in epoch]), np.array([r[2] for r in epoch]),
                           np.array([r[3] for r in epoch]), np.array([r[4] for r in epoch], dtype=np.int64)))
    if not result:
        raise ValueError("pose coverage missing: fewer than two valid poses")
    return result


def _trajectory_for(epochs, stamp, receive):
    candidates = []
    for epoch in epochs:
        times = epoch[0]
        if times[0] <= stamp <= times[-1]:
            i = min(len(times)-1, int(np.searchsorted(times, stamp)))
            candidates.append((abs(int(epoch[4][i])-receive) if epoch[4][i] else 0, epoch))
    if not candidates:
        raise ValueError("pose coverage missing")
    return min(candidates, key=lambda item: item[0])[1][:4]


def _pose_at(trajectory, query):
    times, positions, quaternions, segments = trajectory
    query = np.asarray(query, dtype=np.int64)
    if len(times) < 2 or np.any(query < times[0]) or np.any(query > times[-1]):
        raise ValueError("pose coverage missing")
    low, high = int(query.min()), int(query.max())
    first = max(0, int(np.searchsorted(times, low, side="right"))-1)
    last = min(len(times)-1, int(np.searchsorted(times, high, side="left")))
    if np.any(segments[first:last+1] != segments[first]):
        raise ValueError("pose segment boundary")
    position, quaternion = interpolate_pose(times, positions, quaternions, query)
    return position, quaternion, int(segments[first])


def _compensate(message, extrinsic, trajectory, reference_ns):
    points, timestamps, _, _ = _parse_pointcloud_message(message)
    if timestamps is None:
        raise ValueError("lidar needs per-point timestamps")
    valid = np.isfinite(points).all(axis=1) & (timestamps > 0)
    if not np.any(valid):
        raise ValueError("lidar has no valid points with timestamps")
    points, timestamps = points[valid], timestamps[valid]
    queries = np.concatenate((timestamps, [reference_ns]))
    positions, quaternions, segment = _pose_at(trajectory, queries)
    sensor_to_base = np.asarray(extrinsic, dtype=np.float64)
    base = points @ sensor_to_base[:3, :3].T + sensor_to_base[:3, 3]
    world = np.einsum("nij,nj->ni", quaternion_to_rotation_matrix_many(quaternions[:-1]), base) + positions[:-1]
    compensated = (world-positions[-1]) @ quaternion_to_rotation_matrix(quaternions[-1])
    return compensated, segment


def _static_cloud(message, extrinsic):
    """Transform finite XYZ into base_link without requiring time or poses."""
    points, _, _, _ = _parse_pointcloud_message(message)
    points = points[np.isfinite(points).all(axis=1)]
    if not len(points):
        raise ValueError("lidar has no valid XYZ points")
    return points @ extrinsic[:3, :3].T + extrinsic[:3, 3]


def _binary_pcd(path: Path, points: np.ndarray) -> None:
    points = np.asarray(points, dtype="<f4")
    header = ("# .PCD v0.7\nVERSION 0.7\nFIELDS x y z\nSIZE 4 4 4\nTYPE F F F\n"
              "COUNT 1 1 1\nWIDTH {0}\nHEIGHT 1\nVIEWPOINT 0 0 0 1 0 0 0\n"
              "POINTS {0}\nDATA binary\n").format(len(points))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(header.encode("ascii"))
        handle.write(points.tobytes())


class _Tables:
    """Stream JSON arrays rather than retaining the whole delivery in memory."""
    def __init__(self, root):
        self.handles = {}
        self.counts = dict.fromkeys(TABLES, 0)
        if root is not None:
            for name in TABLES:
                handle = (root / (name + ".json")).open("w", encoding="utf-8")
                self.handles[name] = handle
                handle.write("[\n")

    def add(self, name, record):
        if name in self.handles:
            handle = self.handles[name]
            if self.counts[name]:
                handle.write(",\n")
            handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False))
        self.counts[name] += 1

    def close(self):
        for handle in self.handles.values():
            try:
                handle.write("\n]\n")
            finally:
                handle.close()


class _PreparedRecording:
    """Private, per-invocation spool: one JSON row and one PCD per valid group."""

    def __init__(self, root: Path, progress: ProgressCallback) -> None:
        self.root, self.progress = root, progress
        self.handle = None

    def __enter__(self) -> "_PreparedRecording":
        self.root.mkdir()
        self.handle = (self.root / "groups.jsonl").open("x", encoding="utf-8")
        return self

    def append(self, index: int, cloud: np.ndarray, pcd: Path, tables: dict, links: list) -> None:
        _progress(self.progress, operation="write_cached_pcd", sensor=None)
        _binary_pcd(self.root / f"{index}.pcd", cloud)
        row = {"frame_index": index, "pcd": pcd.as_posix(), "tables": tables, "links": links}
        self.handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.handle.close()


def _publish_recording(cache: Path, output: Path, scenes: list, tables: _Tables,
                       total: int, progress: ProgressCallback) -> int:
    """Publish selected prepared groups without reloading RAW media or poses."""
    saved = 0
    expected = sum(row["samples"] for row in scenes)
    emitted = {name: set() for name in ("recording", "sensor", "calibrated_sensor", "ego_pose")}
    ranges = iter(scenes)
    scene = next(ranges, None)
    if scene is not None:
        previous = -1
        with (cache / "groups.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                group = json.loads(line)
                index = group["frame_index"]
                if type(index) is not int or index <= previous or index >= total:
                    raise ValueError("prepared group index is out of order")
                previous = index
                _progress(progress, processed=index, valid=saved, excluded=index-saved,
                          frame_index=index, operation="read_cache", sensor=None)
                while scene is not None and index >= scene["end_frame_index"]:
                    scene = next(ranges, None)
                selected = scene is not None and index >= scene["start_frame_index"]
                if selected:
                    _progress(progress, operation="publish_cached_pcd")
                    destination = output / group["pcd"]
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    (cache / f"{index}.pcd").rename(destination)
                    for source, relative in group["links"]:
                        _progress(progress, operation="link_image")
                        path = output / relative
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if not path.exists():
                            os.link(source, path)
                    for name, records in group["tables"].items():
                        for record in records:
                            if name in emitted:
                                if record["token"] in emitted[name]:
                                    continue
                                emitted[name].add(record["token"])
                            tables.add(name, record)
                    saved += 1
                _progress(progress, processed=index+1, valid=saved, excluded=index+1-saved,
                          operation=None, sensor=None)
    if saved != expected:
        raise ValueError(f"prepared cache is incomplete: expected {expected} groups, found {saved}")
    for row in scenes:
        tables.add("scene", {"token": row["scene_token"], "recording_token": row["recording_token"],
                             "start_frame_index": row["start_frame_index"], "end_frame_index": row["end_frame_index"]})
    _progress(progress, event="recording_completed", processed=total, total=total,
              valid=saved, excluded=total-saved, operation=None, sensor=None)
    return saved


def _calibration(recording, key, sensor, params, dimensions):
    matrix = np.asarray(params["camera_matrix"], dtype=float).copy()
    width, height = dimensions
    original_width, original_height = params["resolution"]
    if width * original_height != height * original_width:
        raise ValueError("camera aspect ratio differs from calibration: " + key)
    matrix[0] *= width / original_width
    matrix[1] *= height / original_height
    model = params["dist_model"]
    models = {"equidistant": "fisheye", "opencv_fisheye": "fisheye", "fisheye": "fisheye",
              "opencv_pinhole": "pinhole", "pinhole": "pinhole",
              "opencv_rational": "rational", "rational": "rational"}
    if model not in models:
        raise ValueError("unsupported camera model: " + model)
    coefficients = params["dist_coeffs"]
    expected = {"fisheye": (4,), "pinhole": (4, 5), "rational": (8,)}
    if len(coefficients) not in expected[models[model]] or not np.isfinite(coefficients).all():
        raise ValueError("invalid camera distortion: " + key)
    transform, _ = read_extrinsics(params, "camera " + key)
    q = rotation_quaternion(transform[:3, :3])
    return {"token": _token(recording, "calibration:" + key), "sensor_token": sensor,
            "translation": transform[:3, 3].tolist(), "rotation": [q[3], *q[:3]],
            "camera_intrinsic": matrix.tolist(), "camera_model": models[model],
            "camera_distortion": coefficients}


def _read_calibration(path: Path):
    payload = path.read_bytes()
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError(f"calibration must be a JSON object: {path}")
    return data, hashlib.sha256(payload).hexdigest()


def _lidar_extrinsics(calibration, resolved):
    clouds = calibration.get("pointclouds")
    if not isinstance(clouds, dict):
        raise ValueError("lidar calibration must contain a pointclouds mapping")
    extrinsics = {}
    for key, topic in resolved.items():
        if topic not in clouds:
            raise ValueError(
                "lidar calibration missing for {} ({}); use --lidar-calibration-map "
                "KEY=CALIBRATION_TOPIC; available: {}".format(
                    key, topic, ", ".join(sorted(clouds))))
        entry = clouds[topic]
        # Accept both template cali.json entries and normalized RAW snapshots.
        value = entry.get("sensor2base") if isinstance(entry, dict) else entry
        try:
            matrix = np.asarray(value, dtype=np.float64)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("invalid lidar extrinsic: " + topic) from exc
        if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
                or not np.allclose(matrix[3], [0, 0, 0, 1])):
            raise ValueError("invalid lidar extrinsic: " + topic)
        extrinsics[key] = matrix
    return extrinsics


def export_dataset(source: Path, output: Path, dry_run: bool = False,
                   camera_map: Optional[Dict[str, str]] = None, lidar_name: Optional[str] = None,
                   meets_target_only: bool = False,
                   lidar_calibration_map: Optional[Dict[str, str]] = None,
                   lidar_calibration: Optional[Path] = None, mode: str = "raw",
                   min_scene_sec: float = 1, max_scene_sec: float = 10, max_frame_gap_ms: float = 2000,
                   max_pose_gap_ms: float = 150, pose_padding_ms: float = 80,
                   progress: ProgressCallback = None) -> Dict[str, Any]:
    """Export RAW inputs, or rename an existing delivery with explicit mode=nus."""
    if mode not in ("raw", "nus"):
        raise ValueError("export mode must be raw or nus")
    if mode == "nus":
        if meets_target_only or lidar_calibration_map or lidar_calibration is not None:
            raise ValueError("--meets-target-only, --lidar-calibration and --lidar-calibration-map require --mode raw")
        from data_collect_dag.nuscenes_delivery import rename_delivery
        _progress(progress, stage="rename", operation="rename_delivery")
        return rename_delivery(source, output, dry_run, camera_map, lidar_name)
    _progress(progress, stage="prepare", operation="validate_source")
    limits = (min_scene_sec, max_scene_sec, max_frame_gap_ms, max_pose_gap_ms, pose_padding_ms)
    if (not all(np.isfinite(x) for x in limits) or min_scene_sec < 0 or pose_padding_ms < 0
            or max_scene_sec <= 0 or min_scene_sec > max_scene_sec
            or max_frame_gap_ms <= 0 or max_pose_gap_ms <= 0):
        raise ValueError("invalid export continuity thresholds")
    lidar_name = "LIDAR_FUSED" if lidar_name is None else lidar_name
    source = source.expanduser().resolve()
    if not source.is_dir():
        raise ValueError("source directory does not exist: " + str(source))

    # A recording owns frame/index/pose files, while manifest and calibration
    # are session-level files in its parent raw_recordings directory.
    single_recording = (source / "recording_meta.json").is_file()
    if single_recording:
        root = source.parent
        directories = [source]
        source_mode = "recording"
    else:
        root = source / "raw_recordings" if (source / "raw_recordings").is_dir() else source
        directories = sorted(path.parent for path in root.glob("*/recording_meta.json"))
        source_mode = "session"

    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("RAW session manifest not found: " + str(manifest_path))
    manifest = _json(manifest_path)
    if manifest["format_version"] != 2:
        raise ValueError("unsupported raw recording format")
    capture = manifest["recording"]
    cameras, lidars = capture["cameras"], capture["lidars"]
    if len(cameras) not in (0, 5, 7) or len(lidars) != 5:
        raise ValueError("expected zero/five/seven cameras and five lidars")
    captured = manifest["sensors"]
    names = {key: validate_storage_name(captured[key]["sensor_name"]) for key in cameras + lidars}
    topics = {key: captured[key]["topic"] for key in cameras + lidars}
    camera_map = {} if camera_map is None else dict(camera_map)
    unknown = set(camera_map) - {names[key] for key in cameras}
    if unknown:
        raise ValueError("unknown captured camera name: " + ", ".join(sorted(unknown)))
    output_names = {key: validate_storage_name(camera_map.get(names[key], names[key])) for key in cameras}
    output_names[None] = validate_storage_name(lidar_name)
    if len(set(output_names.values())) != len(output_names):
        raise ValueError("camera and fused lidar output names must be unique")
    if not directories:
        raise ValueError("no recordings found")

    eligible = []
    excluded = []
    for directory in directories:
        meta_path = directory / "recording_meta.json"
        meta = _json(meta_path)
        token = str(meta.get("token") or directory.name)
        if meta.get("error"):
            excluded.append({"recording_token": token, "duration_sec": meta.get("duration_sec"),
                             "reason": "recording_error"})
            continue
        if meta.get("closed") is not True:
            raise ValueError("recording is incomplete: " + str(directory))
        if meets_target_only and meta.get("meets_target") is not True:
            excluded.append({"recording_token": token, "duration_sec": meta.get("duration_sec"),
                             "reason": "recording_below_target"})
            continue
        eligible.append(directory)
    if not eligible:
        if meets_target_only:
            raise ValueError("no closed recordings meeting target_sec")
        raise ValueError("no closed, error-free recordings to export")

    calibration_path = root / "calibration.json"
    if not calibration_path.is_file():
        raise ValueError("RAW session calibration not found: " + str(calibration_path))
    calibration, snapshot_digest = _read_calibration(calibration_path)
    for key in cameras:
        params = calibration.get("images", {}).get(topics[key])
        if params is None:
            raise ValueError(f"missing camera calibration for {key} ({topics[key]})")
        try:
            read_extrinsics(params, topics[key])
            read_camera_matrix(params)
            dimensions = read_resolution(params)
            # Validate the snapshot itself before creating any delivery files.
            _calibration("0" * 32, key, "", params, dimensions)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"invalid camera calibration for {key} ({topics[key]}): {exc}") from exc
    lidar_path = calibration_path.resolve()
    lidar_digest = snapshot_digest
    lidar_params = calibration
    if lidar_calibration is not None:
        lidar_path = lidar_calibration.expanduser().resolve()
        if not lidar_path.is_file():
            raise ValueError("lidar calibration file not found: " + str(lidar_path))
        lidar_params, lidar_digest = _read_calibration(lidar_path)
    mapping = {} if lidar_calibration_map is None else dict(lidar_calibration_map)
    unknown = set(mapping) - set(lidars)
    if unknown:
        raise ValueError("unknown captured lidar key: " + ", ".join(sorted(unknown)))
    resolved = {key: mapping.get(key, topics[key]) for key in lidars}
    extrinsics = _lidar_extrinsics(lidar_params, resolved)
    static_fusion = not cameras and not capture.get("pose_source")
    output = output.expanduser().resolve()
    if output == root or root in output.parents:
        raise ValueError("delivery output must be outside raw_recordings")
    partial = output.with_name(output.name + ".partial")
    report_path = output.with_name(output.name + ".report.json")
    if output.exists() or partial.exists() or report_path.exists():
        raise ValueError("output, partial directory or report already exists")
    if cameras and root.stat().st_dev != nearest_existing_path(output.parent).stat().st_dev:
        raise ValueError("delivery must be on the same filesystem as raw images (hard links only)")
    tables = _Tables(None)
    report = {
        "camera_profile": ("seven" if len(cameras) == 7 else "five_camera_transition") if cameras else "lidar_only",
        "pointcloud_processing": "static_fusion" if static_fusion else "motion_compensated",
        "pointcloud_frame": "base_link",
        "lidar_calibration_map": resolved,
        "lidar_calibration_source": "override" if lidar_calibration is not None else "session_snapshot",
        "lidar_calibration_path": str(lidar_path),
        "lidar_calibration_sha256": lidar_digest,
        "source_mode": source_mode,
        "meets_target_only": meets_target_only,
        "selected_recordings": [str(_json(path / "recording_meta.json").get("token") or path.name)
                                for path in eligible],
        "thresholds": {"min_scene_sec": min_scene_sec, "max_scene_sec": max_scene_sec,
                       "max_frame_gap_ms": max_frame_gap_ms,
                       "max_pose_gap_ms": max_pose_gap_ms, "pose_padding_ms": pose_padding_ms},
        "excluded_scenes": [], "candidates": 0, "saved": 0, "partial_samples": 0, "skipped": [],
        "invalid_observations": [], "scenes": [], "excluded_recordings": excluded,
    }
    cache_root = partial / ".prepared"
    if not dry_run:
        cache_root.mkdir(parents=True)
    prepared_recordings = []
    # Compute each group once; only small metadata is kept alongside cached PCDs.
    for number, directory in enumerate(eligible, 1):
        _progress(progress, stage="index", phase="preflight", recording=directory.name,
                  recording_index=number, recordings_total=len(eligible), processed=0, total=None,
                  valid=0, excluded=0, operation="read_index", sensor=None, frame_index=None)
        before = report["candidates"]
        cache_dir = cache_root / str(number)
        with (_PreparedRecording(cache_dir, progress) if not dry_run else nullcontext(None)) as prepared:
            _export_recording(directory, manifest, output_names, topics, calibration, tables,
                              report, extrinsics, static_fusion, prepared=prepared, progress=progress)
        prepared_recordings.append((report["selected_recordings"][number-1], cache_dir, report["candidates"]-before))
    tables.close()
    qualified = [row for row in report["scenes"] if row["duration_sec"] >= min_scene_sec]
    report["excluded_scenes"] = [dict(row, reason="below_min_scene_sec") for row in report["scenes"]
                                 if row["duration_sec"] < min_scene_sec]
    report["scenes"] = qualified
    selected = sum(row["samples"] for row in qualified)
    report["saved"] = selected
    _progress(progress, stage="select", phase=None, recording=None, processed=report["candidates"],
              total=report["candidates"], valid=selected, excluded=report["candidates"]-selected,
              operation="filter_scenes", sensor=None, frame_index=None)
    if not qualified:
        raise ValueError("no qualifying continuous scenes: " + json.dumps(report, ensure_ascii=False))
    if dry_run:
        return report
    tables = _Tables(partial)
    saved = 0
    try:
        for number, (recording, cache_dir, total) in enumerate(prepared_recordings, 1):
            _progress(progress, stage="write", phase=None, recording=recording,
                      recording_index=number, recordings_total=len(eligible), processed=0, total=total,
                      valid=0, excluded=0, operation="read_cache", sensor=None, frame_index=None)
            scenes = [row for row in qualified if row["recording_token"] == recording]
            saved += _publish_recording(cache_dir, partial, scenes, tables, total, progress)
    finally:
        if sys.exc_info()[0] is None:
            _progress(progress, operation="close_tables", sensor=None)
        tables.close()
    report["saved"] = saved
    _progress(progress, stage="publish", phase=None, recording=None, processed=report["candidates"],
              total=report["candidates"], valid=report["saved"], excluded=report["candidates"]-report["saved"],
              operation="publish_delivery", sensor=None, frame_index=None)
    _progress(progress, operation="remove_cache")
    shutil.rmtree(cache_root)
    _progress(progress, operation="publish_delivery")
    partial.rename(output)
    with report_path.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return report


# Recover observation data errors, not delivery write failures.
_OBSERVATION_ERRORS = (ValueError, OSError, KeyError, TypeError, EOFError, BadZipFile, OverflowError)


def _observation_stamp(value) -> int:
    stamp = int(value)
    if stamp <= 0 or stamp > np.iinfo(np.int64).max:
        raise ValueError("invalid observation timestamp")
    return stamp


def _pose_record(recording, trajectory, stamp):
    position, quaternion, segment = _pose_at(trajectory, [stamp])
    q = quaternion[0]
    return {"token": _token(recording, "pose:" + str(stamp)), "recording_token": recording,
            "timestamp_ns": str(stamp), "translation": position[0].tolist(),
            "rotation": [q[3], *q[:3]], "pose_segment": segment}


def _camera_observation(directory, recording, key, sensor, row, params, trajectory, calibrations):
    """Resolve one image independently; keep known metadata even if invalid."""
    stamp = pose = source = calibration = None
    errors = []
    if row is None:
        return stamp, pose, source, calibration, ["camera observation missing"]
    try:
        stamp = _observation_stamp(row["timestamp_ns"])
        pose = _pose_record(recording, trajectory, stamp)
    except _OBSERVATION_ERRORS as exc:
        errors.append(str(exc))
    try:
        dimensions = (row["width"], row["height"])
        if any(type(size) is not int or size <= 0 for size in dimensions):
            raise ValueError("invalid camera dimensions")
        identity = (key, dimensions)
        if identity not in calibrations:
            record = _calibration(recording, key, sensor, params, dimensions)
            record["token"] = _token(recording, "calibration:{}:{}x{}".format(key, *dimensions))
            calibrations[identity] = record
        calibration = calibrations[identity]
    except _OBSERVATION_ERRORS as exc:
        errors.append(str(exc))
    try:
        candidate = directory / row["filename"]
        if not candidate.is_file():
            raise ValueError("image file missing")
        token = row.get("token")
        if not isinstance(token, str) or not token or Path(token).name != token:
            raise ValueError("invalid image observation token")
        source = candidate
    except _OBSERVATION_ERRORS as exc:
        errors.append(str(exc))
    return stamp, pose, source, calibration, errors


def _scene_record(recording, start, end, first_stamp, last_stamp, complete, max_gap):
    # Preserve the legacy token for a scene that starts at frame zero.
    token = _token(recording, "scene" if start == 0 else "scene:" + str(start))
    row = {"token": token, "recording_token": recording,
           "start_frame_index": start, "end_frame_index": end}
    stats = {"scene_token": token, "recording_token": recording,
             "start_frame_index": start, "end_frame_index": end, "samples": complete,
             "complete_samples": complete, "duration_sec": (last_stamp-first_stamp)/1e9,
             "max_gap_ms": max_gap/1e6}
    return row, stats


def _export_recording(directory, manifest, names, topics, calibration, tables, report,
                      extrinsics, static_fusion, prepared=None, progress: ProgressCallback = None):
    before_saved = report["saved"]
    recording = _json(directory / "recording_meta.json")["token"]
    capture = manifest["recording"]
    cameras, lidars = capture["cameras"], capture["lidars"]
    keys = cameras + lidars
    main = []
    with (directory / "index.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            entry = json.loads(line)
            path = directory / entry["filename"]
            group = _json(path)
            matched = group["observations"]
            if set(matched) - set(keys):
                raise ValueError("committed group contains unknown media: " + str(path))
            if group["frame_index"] != len(main):
                raise ValueError("recording index is out of order: " + str(path))
            for row in matched.values():
                if isinstance(row, dict) and isinstance(row.get("filename"), str):
                    row["filename"] = (path.parent.relative_to(directory) / row["filename"]).as_posix()
            main.append({"token": group["token"], "frame_index": group["frame_index"],
                         "timestamp_ns": group["reference_timestamp_ns"], "matched": matched})
            _progress(progress, processed=len(main), frame_index=group["frame_index"])
    _progress(progress, stage="preflight", phase=None,
              total=len(main), processed=0, valid=0, excluded=0, operation="read_poses",
              sensor=None, frame_index=None)
    if not main:
        report["excluded_recordings"].append({"recording_token": recording, "reason": "no_valid_samples"})
        _progress(progress, event="recording_completed", processed=len(main), valid=0, excluded=len(main), operation=None)
        return
    try:
        pose_path = directory.parent / capture["pose_file"] if capture.get("pose_file") else directory / "odom.csv"
        epochs = None if static_fusion else _poses(pose_path, report["thresholds"]["max_pose_gap_ms"])
    except _OBSERVATION_ERRORS as exc:
        # Every dynamic observation requires a pose; none can be valid.
        report["candidates"] += len(main)
        report["skipped"].extend({"recording_token": recording, "frame_index": row["frame_index"],
                                  "reason": str(exc)} for row in main)
        report["excluded_recordings"].append({"recording_token": recording, "reason": "no_valid_samples"})
        _progress(progress, event="recording_completed", processed=len(main), valid=0, excluded=len(main), operation=None)
        return

    delivered = cameras + [None]
    sensors = {key: _token(recording, "sensor:camera:" + key) for key in cameras}
    sensors[None] = _token(recording, "sensor:lidar_fusion")
    calibrations = {}
    previous_timestamp = -1
    scene = None
    previous_segment = None
    recording_written = False
    max_scene_ns = report["thresholds"]["max_scene_sec"] * 1e9
    max_frame_gap_ns = report["thresholds"]["max_frame_gap_ms"] * 1e6

    def close_scene():
        if scene is not None:
            row, stats = _scene_record(recording, *scene)
            tables.add("scene", row)
            report["scenes"].append(stats)

    for reference in _progress_frames(main, report, progress):
        index = reference["frame_index"]
        report["candidates"] += 1
        try:
            timestamp = _observation_stamp(reference["timestamp_ns"])
            if timestamp <= previous_timestamp:
                raise ValueError("non-increasing reference timestamp")
        except _OBSERVATION_ERRORS as exc:
            report["skipped"].append({"recording_token": recording, "frame_index": index, "reason": str(exc)})
            continue
        previous_timestamp = timestamp
        sample = reference["token"]
        matched = reference["matched"]
        trajectory = None
        if not static_fusion:
            try:
                receive = int(next(iter(matched.values())).get("receive_timestamp_ns", 0))
                trajectory = _trajectory_for(epochs, timestamp, receive)
                stamps = [_observation_stamp(row["timestamp_ns"]) for row in matched.values()]
                padding = int(report["thresholds"]["pose_padding_ms"] * 1e6)
                _pose_at(trajectory, [min(stamps)-padding, max(stamps)+padding])
            except _OBSERVATION_ERRORS as exc:
                report["skipped"].append({"recording_token": recording, "frame_index": index, "reason": str(exc)})
                continue


        # Never publish an incomplete (fewer than five lidars) fusion.
        fusion_pose = None
        cloud = None
        fusion_errors = []
        if not static_fusion:
            try:
                fusion_pose = _pose_record(recording, trajectory, timestamp)
            except _OBSERVATION_ERRORS as exc:
                fusion_errors.append(str(exc))
        if not fusion_errors:
            clouds = []
            for key in lidars:
                try:
                    row = matched.get(key)
                    if row is None:
                        raise ValueError("lidar observation missing")
                    _progress(progress, sensor=key, operation="read_cloud")
                    message = load_raw_cloud(directory / row["filename"])
                    _progress(progress, sensor=key, operation="static_fusion" if static_fusion else "motion_compensation")
                    if static_fusion:
                        points = _static_cloud(message, extrinsics[key])
                    else:
                        points, segment = _compensate(message, extrinsics[key], trajectory, timestamp)
                        if segment != fusion_pose["pose_segment"]:
                            raise ValueError("pose segment boundary")
                    clouds.append(points)
                except _OBSERVATION_ERRORS as exc:
                    fusion_errors.append(key + ": " + str(exc))
            if not fusion_errors:
                cloud = np.vstack(clouds)

        # Each camera has its own timestamp, pose and validity.
        resolved = {}
        for key in cameras:
            _progress(progress, sensor=key, operation="validate_image")
            resolved[key] = _camera_observation(
                directory, recording, key, sensors[key], matched.get(key),
                calibration["images"][topics[key]], trajectory, calibrations)
        failures = {key: item[4] for key, item in resolved.items() if item[4]}
        if fusion_errors:
            failures[None] = fusion_errors
        if failures:
            reason = "; ".join(names[key] + ": " + "; ".join(errors) for key, errors in failures.items())
            report["skipped"].append({"recording_token": recording, "frame_index": index, "reason": reason})
            continue

        group_tables = {name: [] for name in TABLES if name != "scene"}
        group_tables["recording"].append({"token": recording, "sensor_tokens": list(sensors.values())})
        for key in delivered:
            group_tables["sensor"].append({"token": sensors[key], "channel": names[key],
                                           "modality": "camera" if key in cameras else "lidar_fusion"})
        recording_written = True
        fusion_path = Path("samples") / names[None] / (sample + ".pcd")
        links = []

        for key in delivered:
            stamp, pose, source, camera_calibration, errors = (
                resolved[key] if key in cameras else (timestamp, fusion_pose, None, None, fusion_errors))
            if pose is not None:
                group_tables["ego_pose"].append(pose)
            if camera_calibration is not None:
                group_tables["calibrated_sensor"].append(camera_calibration)
            identity = "camera:" + key if key is not None else "lidar_fusion"
            # Camera exposure timing has not been independently verified.
            # Known discontinuous pose segments cannot be aligned.
            alignment = "unknown" if key in cameras else None
            if (key in cameras and pose is not None and fusion_pose is not None
                    and pose["pose_segment"] != fusion_pose["pose_segment"]):
                alignment = "invalid"
            relative = fusion_path if key is None else None
            if source is not None:
                row = matched[key]
                relative = Path("samples") / names[key] / (row["token"] + ".jpg")
                links.append((str(source), relative.as_posix()))
            record = {"token": _token(recording, "data:" + sample + ":" + identity),
                      "sample_token": sample, "sensor_token": sensors[key],
                      "calibrated_sensor_token": camera_calibration["token"] if camera_calibration is not None else None,
                      "timestamp_ns": str(stamp) if stamp is not None else None,
                      "ego_pose_token": pose["token"] if pose is not None else None,
                      "filename": relative.as_posix() if relative is not None else None,
                      "valid": not errors, "alignment_status": alignment}
            group_tables["sample_data"].append(record)
            if errors:
                report["invalid_observations"].append(
                    {"recording_token": recording, "frame_index": index, "sensor_token": sensors[key],
                     "channel": names[key], "reason": "; ".join(errors)})

        group_tables["sample"].append({"token": sample, "recording_token": recording, "frame_index": index})
        if prepared is not None:
            prepared.append(index, cloud, fusion_path, group_tables, links)
        report["saved"] += 1
        if failures:
            report["partial_samples"] += 1
        complete = int(not failures)
        # Preserve RAW indices; only valid-frame gaps, pose boundaries and the
        # maximum source-time span split scenes. No boundary sample is reused.
        segment = fusion_pose["pose_segment"] if fusion_pose is not None else None
        if (scene is None or timestamp-scene[3] > max_frame_gap_ns
                or timestamp-scene[2] > max_scene_ns
                or segment != previous_segment):
            close_scene()
            scene = [index, index+1, timestamp, timestamp, complete, 0]
        else:
            scene[1] = index+1
            scene[4] += complete
            scene[5] = max(scene[5], timestamp-scene[3])
            scene[3] = timestamp
        previous_segment = segment

    close_scene()
    valid = report["saved"] - before_saved
    _progress(progress, event="recording_completed", processed=len(main), valid=valid,
              excluded=len(main)-valid, operation=None, sensor=None)
    if not recording_written:
        report["excluded_recordings"].append({"recording_token": recording, "reason": "no_valid_samples"})


def parse_camera_map(items, option="--camera-map") -> Dict[str, str]:
    """Parse repeated source=target mappings, rejecting duplicate sources."""
    camera_map = {}
    for item in items:
        old, separator, new = item.partition("=")
        if not separator or not old or not new:
            syntax = "OLD=NEW" if option == "--camera-map" else "KEY=CALIBRATION_TOPIC"
            raise ValueError(option + " requires " + syntax)
        if old in camera_map:
            raise ValueError("duplicate " + option + " source: " + old)
        camera_map[old] = new
    return camera_map


def run_export(source: Path, output: Path, dry_run: bool = False,
               camera_map_items=(), lidar_name: Optional[str] = None,
               meets_target_only: bool = False, lidar_calibration_map_items=(),
               lidar_calibration: Optional[Path] = None, mode: str = "raw",
               min_scene_sec: float = 1, max_scene_sec: float = 10, max_frame_gap_ms: float = 2000,
               max_pose_gap_ms: float = 150, pose_padding_ms: float = 80,
               progress: ProgressCallback = None) -> Dict[str, Any]:
    """Shared export entry used by the installed CLI and compatibility script."""
    return export_dataset(
        source, output, dry_run,
        camera_map=parse_camera_map(camera_map_items),
        lidar_name=lidar_name,
        meets_target_only=meets_target_only,
        lidar_calibration_map=parse_camera_map(lidar_calibration_map_items, "--lidar-calibration-map"),
        lidar_calibration=lidar_calibration,
        mode=mode, min_scene_sec=min_scene_sec, max_scene_sec=max_scene_sec, max_frame_gap_ms=max_frame_gap_ms,
        max_pose_gap_ms=max_pose_gap_ms, pose_padding_ms=pose_padding_ms, progress=progress,
    )


def format_export_summary(report: Dict[str, Any]) -> str:
    """Return the concise JSON summary printed by both export entry points."""
    summary = {key: len(value) if key in ("skipped", "invalid_observations", "scenes") else value
               for key, value in report.items()}
    return json.dumps(summary)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export RAW recordings or rename a Custom nuScenes delivery")
    parser.add_argument("source", type=Path, help="RAW session/recording, or delivery directory with --mode nus")
    parser.add_argument("--mode", choices=("raw", "nus"), default="raw", help="input format (default: raw)")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="check input and processing without creating output")
    parser.add_argument("--camera-map", action="append", default=[], metavar="OLD=NEW",
                        help="rename a camera directory and channel using current names; repeat as needed")
    parser.add_argument("--lidar-calibration", type=Path, metavar="PATH",
                        help="override lidar extrinsics from a calibration JSON; keep recorded camera calibration")
    parser.add_argument("--lidar-calibration-map", action="append", default=[], metavar="KEY=CALIBRATION_TOPIC",
                        help="map a captured lidar key to a calibration topic; repeat as needed")
    parser.add_argument("--lidar-name", help="fused lidar directory and channel (raw default: LIDAR_FUSED; nus: preserve current)")
    parser.add_argument("--meets-target-only", action="store_true",
                        help="export only recordings with meets_target=true (default: include all closed, error-free recordings)")
    add_continuity_arguments(parser)
    args = parser.parse_args()
    try:
        camera_map = parse_camera_map(args.camera_map)
        lidar_map = parse_camera_map(args.lidar_calibration_map, "--lidar-calibration-map")
    except ValueError as exc:
        parser.error(str(exc))
    try:
        from data_collect_dag.export_progress import ExportProgressLogger

        with ExportProgressLogger(args.source, args.output) as progress:
            report = export_dataset(args.source, args.output, args.dry_run,
                                    camera_map=camera_map, lidar_name=args.lidar_name,
                                    meets_target_only=args.meets_target_only, lidar_calibration_map=lidar_map,
                                    lidar_calibration=args.lidar_calibration, mode=args.mode,
                                    min_scene_sec=args.min_scene_sec, max_scene_sec=args.max_scene_sec,
                                    max_frame_gap_ms=args.max_frame_gap_ms,
                                    max_pose_gap_ms=args.max_pose_gap_ms, pose_padding_ms=args.pose_padding_ms,
                                    progress=progress.update)
    except (ValueError, OSError, ImportError, RuntimeError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1
    print(format_export_summary(report))
    return 0





if __name__ == "__main__":
    raise SystemExit(main())
