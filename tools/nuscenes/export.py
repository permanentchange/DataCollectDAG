#!/usr/bin/env python3
"""Export closed raw recordings to the Custom nuScenes delivery format."""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
import json
import os
import sys
from pathlib import Path
import uuid
from typing import Any, Dict, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import numpy as np

from data_collect_dag.config import load_app_config, validate_storage_name
from data_collect_dag.raw_data import interpolate_pose, load_raw_cloud, rotation_quaternion
from data_collect_dag.ros_messages import _parse_pointcloud_message
from data_collect_dag.storage import nearest_existing_path
from data_collect_dag.transforms import quaternion_to_rotation_matrix, quaternion_to_rotation_matrix_many


TABLES = ("recording", "scene", "sensor", "calibrated_sensor", "sample", "sample_data", "ego_pose")


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _token(recording: str, value: str) -> str:
    return uuid.uuid5(uuid.UUID(hex=recording), value).hex


def _nearest(observations, times, timestamp, tolerance_ns):
    index = bisect_left(times, timestamp)
    candidates = range(max(0, index-1), min(len(times), index+1))
    selected = min(candidates, key=lambda i: abs(times[i]-timestamp), default=None)
    if selected is None or abs(times[selected]-timestamp) > tolerance_ns:
        raise ValueError("sensor observation outside synchronization tolerance")
    return observations[selected]


def _poses(path: Path):
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    times = np.array([int(row["timestamp_ns"]) for row in rows], dtype=np.int64)
    positions = np.array([[float(row[k]) for k in ("x", "y", "z")] for row in rows])
    quaternions = np.array([[float(row[k]) for k in ("qx", "qy", "qz", "qw")] for row in rows])
    segments = np.array([int(row["pose_segment"]) for row in rows])
    if (len(times) < 2 or np.any(np.diff(times) <= 0) or not np.isfinite(positions).all()
            or not np.isfinite(quaternions).all() or np.any(np.linalg.norm(quaternions, axis=1) == 0)):
        raise ValueError("recording needs at least two finite, strictly ordered poses")
    return times, positions, quaternions, segments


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


def _calibration(recording, key, sensor, params, dimensions):
    matrix = np.asarray(params["camera_matrix"], dtype=float).copy()
    width, height = dimensions
    original_width, original_height = params["resolution"]
    if width * original_height != height * original_width:
        raise ValueError("camera aspect ratio differs from calibration: " + key)
    matrix[0] *= width / original_width
    matrix[1] *= height / original_height
    model = params["dist_model"]
    models = {"equidistant": "opencv_fisheye", "opencv_fisheye": "opencv_fisheye",
              "opencv_pinhole": "opencv_pinhole", "opencv_rational": "opencv_rational"}
    if model not in models:
        raise ValueError("unsupported camera model: " + model)
    coefficients = params["dist_coeffs"]
    expected = {"opencv_fisheye": (4,), "opencv_pinhole": (4, 5), "opencv_rational": (8,)}
    if len(coefficients) not in expected[models[model]] or not np.isfinite(coefficients).all():
        raise ValueError("invalid camera distortion: " + key)
    transform = np.linalg.inv(np.asarray(params["base2camera"], dtype=float))
    q = rotation_quaternion(transform[:3, :3])
    return {"token": _token(recording, "calibration:" + key), "sensor_token": sensor,
            "translation": transform[:3, 3].tolist(), "rotation": [q[3], *q[:3]],
            "camera_intrinsic": matrix.tolist(), "camera_model": models[model],
            "camera_distortion": coefficients}


def export_dataset(source: Path, config: Path, output: Path, dry_run: bool = False,
                   camera_map: Optional[Dict[str, str]] = None, lidar_name: str = "LIDAR") -> Dict[str, Any]:
    source = source.expanduser().resolve()
    root = source / "raw_recordings" if (source / "raw_recordings").is_dir() else source
    manifest = _json(root / "manifest.json")
    if manifest["format_version"] not in (1, 2):
        raise ValueError("unsupported raw recording format")
    app = load_app_config(config)
    pipeline = app.pipelines.get(manifest["pipeline"])
    if pipeline is None or pipeline.raw_recording is None:
        raise ValueError("configuration must contain the recorded raw pipeline")
    capture = manifest["recording"]
    cameras, lidars = capture["cameras"], capture["lidars"]
    if len(cameras) not in (5, 7) or len(lidars) != 5:
        raise ValueError("expected five/seven cameras and five lidars")
    captured = manifest.get("sensors", {})
    names, topics = {}, {}
    for key in cameras + lidars:
        sensor = captured.get(key)
        # Old recordings used topic-key directories. Current config names must
        # not retroactively rename those files or change their default export.
        names[key] = validate_storage_name(sensor["sensor_name"] if sensor is not None else key)
        topics[key] = sensor["topic"] if sensor is not None else app.topics[key].topic
    camera_map = {} if camera_map is None else dict(camera_map)
    unknown = set(camera_map) - {names[key] for key in cameras}
    if unknown:
        raise ValueError("unknown captured camera name: " + ", ".join(sorted(unknown)))
    output_names = {key: validate_storage_name(camera_map.get(names[key], names[key])) for key in cameras}
    output_names[None] = validate_storage_name(lidar_name)
    if len(set(output_names.values())) != len(output_names):
        raise ValueError("camera and fused lidar output names must be unique")
    directories = sorted(path.parent for path in root.glob("*/recording_meta.json"))
    if not directories:
        raise ValueError("no recordings found")
    for directory in directories:
        if not _json(directory / "recording_meta.json")["closed"]:
            raise ValueError("recording is incomplete: " + str(directory))
    calibration = _json(root / "calibration.json")
    output = output.expanduser().resolve()
    partial = output.with_name(output.name + ".partial")
    report_path = output.with_name(output.name + ".report.json")
    if output.exists() or partial.exists() or report_path.exists():
        raise ValueError("output, partial directory or report already exists")
    if root.stat().st_dev != nearest_existing_path(output.parent).stat().st_dev:
        raise ValueError("delivery must be on the same filesystem as raw images (hard links only)")
    if not dry_run:
        partial.mkdir(parents=True)
    tables = _Tables(None if dry_run else partial)
    report = {"camera_profile": "seven" if len(cameras) == 7 else "five_camera_transition",
              "candidates": 0, "saved": 0, "skipped": []}
    try:
        for directory in directories:
            _export_recording(directory, manifest, output_names, topics, calibration, tables,
                              None if dry_run else partial, report)
    finally:
        tables.close()
    if not dry_run:
        # Publish only a completely generated package; failures retain .partial.
        partial.rename(output)
        with report_path.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
    return report


def _export_recording(directory, manifest, names, topics, calibration, tables, output, report):
    recording = _json(directory / "recording_meta.json")["token"]
    capture = manifest["recording"]
    cameras, lidars = capture["cameras"], capture["lidars"]
    keys = cameras + lidars
    observations = {key: [] for key in keys}
    main = []
    with (directory / "index.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            entry = json.loads(line)
            if manifest["format_version"] == 1:
                if entry["topic_key"] in observations:
                    observations[entry["topic_key"]].append(entry)
            else:
                path = directory / entry["filename"]
                group = _json(path)
                matched = group["observations"]
                if set(matched) != set(keys):
                    raise ValueError("committed group must contain exactly the configured media: " + str(path))
                for key, row in matched.items():
                    row["filename"] = (path.parent.relative_to(directory) / row["filename"]).as_posix()
                    observations[key].append(row)
                main.append({"token": group["token"], "frame_index": group["frame_index"],
                             "timestamp_ns": group["reference_timestamp_ns"], "matched": matched})
    if manifest["format_version"] == 1:
        main = list(observations[manifest["main_source"]])
    if main and "frame_index" in main[0]:
        main.sort(key=lambda row: row["frame_index"])
    for key in keys:
        observations[key].sort(key=lambda row: int(row["timestamp_ns"]))
    times = {key: [int(row["timestamp_ns"]) for row in rows] for key, rows in observations.items()}
    if not main:
        return
    try:
        trajectory = _poses(directory / "odom.csv")
    except ValueError as exc:
        report["candidates"] += len(main)
        report["skipped"].extend({"recording_token": recording, "frame_index": row.get("frame_index", index),
                                  "reason": str(exc)} for index, row in enumerate(main))
        return
    # The fusion has its own identity, independent of any camera's source key
    # or the chosen output label. Renaming never changes tokens or geometry.
    delivered = cameras + [None]
    sensors = {key: _token(recording, "sensor:camera:" + key) for key in cameras}
    sensors[None] = _token(recording, "sensor:lidar_fusion")
    calibrations = {}
    # Calibration changes caused by actual image size get distinct records.
    for key in cameras:
        params = calibration["images"][topics[key]]
        for row in observations[key]:
            dimensions = (row["width"], row["height"])
            if (key, dimensions) not in calibrations:
                record = _calibration(recording, key, sensors[key], params, dimensions)
                record["token"] = _token(recording, "calibration:{}:{}x{}".format(key, *dimensions))
                calibrations[(key, dimensions)] = record
    extrinsics = {key: calibration["pointclouds"][topics[key]] for key in lidars}
    tables.add("recording", {"token": recording, "sensor_tokens": list(sensors.values())})
    tables.add("scene", {"token": _token(recording, "scene"), "recording_token": recording,
                         "start_frame_index": main[0].get("frame_index", 0),
                         "end_frame_index": main[-1].get("frame_index", len(main)-1)+1})
    for key in delivered:
        tables.add("sensor", {"token": sensors[key], "channel": names[key],
                              "modality": "camera" if key in cameras else "lidar_fusion"})
    for record in calibrations.values():
        tables.add("calibrated_sensor", record)
    emitted_poses = set()
    previous_timestamp = -1
    for index, reference in enumerate(main):
        index = reference.get("frame_index", index)
        report["candidates"] += 1
        timestamp = int(reference["timestamp_ns"])
        try:
            if timestamp <= previous_timestamp:
                raise ValueError("non-increasing reference timestamp")
            if manifest["format_version"] == 2:
                matched_cameras = {key: reference["matched"][key] for key in cameras}
                matched_lidars = {key: reference["matched"][key] for key in lidars}
            else:
                matched_cameras = {key: (reference if key == manifest["main_source"] else
                                    _nearest(observations[key], times[key], timestamp, 20_000_000))
                               for key in cameras}
                # Legacy v1 matching remains independent of the current YAML rules.
                front = lidars[0]
                primary = _nearest(observations[front], times[front], timestamp, 50_000_000)
                matched_lidars = {key: (primary if key == front else _nearest(
                    observations[key], times[key], int(primary["timestamp_ns"]), 20_000_000)) for key in lidars}
            clouds = []
            segments = []
            for key, row in matched_lidars.items():
                cloud, segment = _compensate(load_raw_cloud(directory / row["filename"]),
                                             extrinsics[key], trajectory, timestamp)
                clouds.append(cloud)
                segments.append(segment)
            observation_times = [int(matched_cameras[k]["timestamp_ns"]) for k in cameras] + [timestamp]
            position, quaternion, segment = _pose_at(trajectory, observation_times)
            if any(value != segment for value in segments):
                raise ValueError("pose segment boundary")
            for row in matched_cameras.values():
                if not (directory / row["filename"]).is_file():
                    raise ValueError("image file missing")
        except (ValueError, OSError) as exc:
            report["skipped"].append({"recording_token": recording, "frame_index": index, "reason": str(exc)})
            continue
        finally:
            previous_timestamp = max(previous_timestamp, timestamp)
        sample = reference["token"] if manifest["format_version"] == 2 else _token(recording, "sample:" + reference["token"])
        fusion_path = Path("samples") / names[None] / (sample + ".pcd")
        if output is not None:
            _binary_pcd(output / fusion_path, np.vstack(clouds))
        for i, key in enumerate(delivered):
            stamp = observation_times[i]
            pose = _token(recording, "pose:" + str(stamp))
            if pose not in emitted_poses:
                q = quaternion[i]
                tables.add("ego_pose", {"token": pose, "recording_token": recording,
                                        "timestamp_ns": str(stamp), "translation": position[i].tolist(),
                                        "rotation": [q[3], *q[:3]], "pose_segment": segment})
                emitted_poses.add(pose)
            identity = "camera:" + key if key is not None else "lidar_fusion"
            record = {"token": _token(recording, "data:" + sample + ":" + identity),
                      "sample_token": sample, "sensor_token": sensors[key],
                      "timestamp_ns": str(stamp), "ego_pose_token": pose, "valid": True}
            if key in cameras:
                row = matched_cameras[key]
                relative = Path("samples") / names[key] / (row["token"] + ".jpg")
                if output is not None:
                    path = output / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if not path.exists():
                        os.link(directory / row["filename"], path)
                record["calibrated_sensor_token"] = calibrations[(key, (row["width"], row["height"]))]["token"]
            else:
                relative = fusion_path
            record["filename"] = relative.as_posix()
            tables.add("sample_data", record)
        tables.add("sample", {"token": sample, "recording_token": recording, "frame_index": index})
        report["saved"] += 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Export raw recordings as a Custom nuScenes delivery")
    parser.add_argument("source", type=Path, help="session directory or its raw_recordings directory")
    parser.add_argument("--config", type=Path, required=True, help="collection YAML (also supplies ROS topics for old recordings)")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="process candidates without creating output")
    parser.add_argument("--camera-map", action="append", default=[], metavar="OLD=NEW",
                        help="rename a captured camera directory and channel; repeat for multiple cameras")
    parser.add_argument("--lidar-name", default="LIDAR", help="fused lidar directory and channel (default: LIDAR)")
    args = parser.parse_args()
    camera_map = {}
    for item in args.camera_map:
        old, separator, new = item.partition("=")
        if not separator or not old or not new:
            parser.error("--camera-map requires OLD=NEW")
        if old in camera_map:
            parser.error("duplicate --camera-map source: " + old)
        camera_map[old] = new
    try:
        report = export_dataset(args.source, args.config, args.output, args.dry_run,
                                camera_map=camera_map, lidar_name=args.lidar_name)
    except (ValueError, OSError, ImportError, RuntimeError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1
    print(json.dumps({key: value if key != "skipped" else len(value) for key, value in report.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
