"""Build static, per-frame previews while retaining references to delivery JPEGs."""
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import base64
import gzip
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any, Dict, Optional, Sequence
from urllib.parse import quote

import numpy as np
from PIL import Image

from data_collect_dag.opencv_compat import load_cv2
from tools.lib.cloud_io import load_point_cloud
from tools.nuscenes.geometry import bev_image, camera_transform, projection_colors, project_points


TABLES = ("recording", "scene", "sensor", "calibrated_sensor", "sample", "sample_data", "ego_pose")


def relative_url(path: Path, output: Path) -> str:
    return quote(Path(os.path.relpath(path, output)).as_posix(), safe="/")


def media_path(root: Path, observation: Dict[str, Any]) -> Path:
    if not observation.get("valid"):
        raise ValueError("observation marked invalid")
    filename = observation.get("filename")
    if not filename:
        raise ValueError("media filename missing")
    path = (root/filename).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError("media filename is outside delivery")
    if not path.is_file():
        raise ValueError("media file missing: " + filename)
    return path


def _safe_asset_token(token: str) -> str:
    # Tokens identify assets; channel names and source filenames do not.
    return quote(str(token), safe="").replace(".", "%2E")


def _camera_preview(root, output, assets, row, sensor, calibrations, poses, recording, lidar, points, cloud_error, projection, payload):
    camera = {"channel": sensor["channel"], "sensor_token": sensor["token"],
              "timestamp_ns": row.get("timestamp_ns"), "image": None, "overlay": None,
              "error": None, "points_in_image": None, "offset_ms": None}
    try:
        source = media_path(root, row)
        camera["image"] = relative_url(source, output)
        with Image.open(source) as image:
            width, height = image.size
        camera.update(width=width, height=height)
    except (ValueError, OSError) as exc:
        camera["error"] = str(exc)
        return camera
    try:
        if row.get("alignment_status") == "invalid":
            raise ValueError("camera alignment marked invalid")
        if cloud_error:
            raise ValueError(cloud_error)
        calibration = calibrations.get(row.get("calibrated_sensor_token"))
        if calibration is None:
            raise ValueError("camera calibration missing")
        if calibration["sensor_token"] != sensor["token"]:
            raise ValueError("calibration belongs to another sensor")
        camera["offset_ms"] = (int(row["timestamp_ns"])-int(lidar["timestamp_ns"]))/1e6
        transform = camera_transform(calibration, lidar, row, poses, recording)
        pixels, indices, stats = project_points(points, calibration, transform, width, height)
        payload["cameras"][sensor["token"]] = {
            "indices": pack_array(indices, "<u4"), "pixels": pack_array(pixels, "<u4")}
        camera.update(stats, overlay=True, model=calibration["camera_model"])
    except (ValueError, KeyError, np.linalg.LinAlgError) as exc:
        camera["error"] = str(exc)
    return camera


def _frame_preview(root, output, sample, rows, sensors, calibrations, poses, bounds, z_range, resolution, projection):
    sample_token, recording = sample["token"], sample["recording_token"]
    assets = output/"assets"/_safe_asset_token(sample_token)
    assets.mkdir(parents=True)
    result = {"token": sample_token, "recording_token": recording, "frame_index": sample["frame_index"],
              "timestamp_ns": None, "bev": None, "input_points": 0, "bev_points": 0,
              "error": None, "cameras": []}
    lidar_rows = [row for row in rows if sensors.get(row.get("sensor_token"), {}).get("modality") == "lidar_fusion"]
    lidar = lidar_rows[0] if len(lidar_rows) == 1 else None
    points = np.empty((0, 3))
    try:
        if lidar is None:
            raise ValueError("expected one fused lidar observation")
        result["timestamp_ns"] = lidar.get("timestamp_ns")
        points = load_point_cloud(media_path(root, lidar)).points
    except (ValueError, OSError) as exc:
        result["error"] = str(exc)
    if result["error"] is None:
        image, count = bev_image(points, bounds, resolution, z_range)
        target = assets/"bev.png"
        image.save(target)
        result.update(bev=relative_url(target, output), input_points=len(points), bev_points=count)
    payload = {"xyz": pack_array(points, "<f4"),
               "colors": pack_array(projection_colors(points, projection["color_by"], projection["color_range"]), "u1"),
               "cameras": {}}
    rows_by_sensor = {row.get("sensor_token"): row for row in rows}
    for sensor in sensors.values():
        if sensor["modality"] != "camera":
            continue
        # The frame's recording selects its sensors. The caller limits this map.
        row = rows_by_sensor.get(sensor["token"], {"valid": False})
        camera = _camera_preview(root, output, assets, row, sensor, calibrations, poses, recording,
                                 lidar, points, result["error"], projection, payload)
        result["cameras"].append(camera)
    packed = base64.b64encode(gzip.compress(json.dumps(payload, separators=(",", ":")).encode(), compresslevel=1, mtime=0)).decode("ascii")
    target = assets/"projection.js"
    target.write_text("window.receiveProjection("+json.dumps(sample_token)+","+json.dumps(packed)+");", encoding="utf-8")
    result["projection_data"] = relative_url(target, output)
    return result


def pack_array(values: np.ndarray, dtype: str) -> str:
    return base64.b64encode(np.asarray(values, dtype=dtype).tobytes()).decode("ascii")


def generate_preview(dataset: Path, output: Optional[Path] = None,
                     bounds: Sequence[float] = (-20., 30., -20., 20.),
                     z_range: Sequence[float] = (-2., 3.), resolution: float = .1,
                     pcd_range: Sequence[float] = (-50.,50.,-50.,50.,-3.,5.),
                     color_by: str = "d", color_range: Sequence[float] = (0.,70.),
                     point_size: float = 1, workers: int = 4) -> Path:
    """Generate an offline viewer, processing independent frames in a bounded thread pool."""
    root = dataset.expanduser().resolve()
    output = (root.with_name(root.name+"_viewer") if output is None else output.expanduser().resolve())
    if output.exists():
        raise ValueError("preview output already exists: " + str(output))
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError("workers must be a positive integer")
    values = (*bounds, *z_range, resolution)
    if (len(bounds) != 4 or len(z_range) != 2 or not np.isfinite(values).all() or resolution <= 0
            or bounds[0] >= bounds[1] or bounds[2] >= bounds[3] or z_range[0] >= z_range[1]):
        raise ValueError("finite increasing BEV/height bounds and positive resolution required")
    if np.ceil((bounds[1]-bounds[0])/resolution)*np.ceil((bounds[3]-bounds[2])/resolution) > 16_000_000:
        raise ValueError("BEV exceeds 16 million cells; increase --resolution or reduce --bev-range")
    tables = {name: json.loads((root/(name+".json")).read_text(encoding="utf-8")) for name in TABLES}
    if any(not isinstance(rows, list) for rows in tables.values()):
        raise ValueError("delivery tables must be JSON arrays")
    if not tables["sample"]:
        raise ValueError("delivery has no samples")
    if (len(pcd_range) != 6 or not np.isfinite(pcd_range).all()
            or any(pcd_range[i] >= pcd_range[i+1] for i in (0,2,4))):
        raise ValueError("finite increasing projection bounds required")
    if (color_by not in ("x","y","z","d") or len(color_range) != 2
            or not np.isfinite(color_range).all() or color_range[0] >= color_range[1]
            or isinstance(point_size, bool) or not isinstance(point_size, (int, float))
            or not np.isfinite(point_size) or not .5 <= point_size <= 8):
        raise ValueError("valid color mode/range and point size in 0.5–8 screen pixels required")
    projection = {"pcd_range": list(pcd_range), "color_by": color_by,
                  "color_range": list(color_range), "point_size": point_size}
    if any(sensor["modality"] == "camera" for sensor in tables["sensor"]):
        load_cv2()  # Camera projection only; BEV uses NumPy and Pillow.
    sensors = {row["token"]: row for row in tables["sensor"]}
    calibrations = {row["token"]: row for row in tables["calibrated_sensor"]}
    poses = {row["token"]: row for row in tables["ego_pose"]}
    recordings = {row["token"]: row for row in tables["recording"]}
    observations = defaultdict(list)
    samples = defaultdict(list)
    for row in tables["sample_data"]:
        observations[row["sample_token"]].append(row)
    for sample in tables["sample"]:
        if sample["recording_token"] not in recordings:
            raise ValueError("sample references unknown recording: " + sample["recording_token"])
        samples[sample["recording_token"]].append(sample)

    # Build tasks in the same deterministic recording/frame order as the serial
    # implementation. Each task owns one sample token and therefore one assets dir.
    tasks = []
    preview = {"dataset": root.name, "bounds": list(bounds), "z_range": list(z_range),
               "resolution": resolution, "projection": projection, "recordings": [], "frames": []}
    for recording, record in recordings.items():
        selected = sorted(samples[recording], key=lambda sample: sample["frame_index"])
        if not selected:
            continue
        tokens = set(record["sensor_tokens"])
        local_sensors = {key: value for key, value in sensors.items() if key in tokens}
        preview["recordings"].append({"token": recording, "count": len(selected)})
        for sample in selected:
            tasks.append((sample, observations[sample["token"]], local_sensors))

    output.mkdir(parents=True)

    def process_frame(sample, rows, local_sensors):
        try:
            return _frame_preview(root, output, sample, rows, local_sensors,
                                  calibrations, poses, bounds, z_range,
                                  resolution, projection)
        except OSError:
            # Output write failures must abort generation rather than look like
            # a recoverable bad input frame.
            raise
        except Exception as exc:
            # A bad frame or projection should be visible without discarding
            # completed work for every other frame.
            assets = output/"assets"/_safe_asset_token(sample["token"])
            shutil.rmtree(assets, ignore_errors=True)
            message = "{}: {}".format(type(exc).__name__, exc)
            return {
                "token": sample["token"],
                "recording_token": sample["recording_token"],
                "frame_index": sample["frame_index"],
                "timestamp_ns": sample.get("timestamp_ns"),
                "bev": None,
                "input_points": 0,
                "bev_points": 0,
                "error": "frame processing failed: " + message,
                "cameras": [
                    {"channel": sensor["channel"], "sensor_token": sensor["token"],
                     "timestamp_ns": None, "image": None, "overlay": None,
                     "error": "frame processing failed", "points_in_image": None,
                     "offset_ms": None}
                    for sensor in local_sensors.values()
                    if sensor["modality"] == "camera"
                ],
                "projection_data": None,
            }

    total = len(tasks)
    frames = [None] * total
    worker_count = min(workers, total)
    completed = 0
    frame_issues = 0
    next_task = 0
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="nuscenes-viewer") as executor:
        pending = {}

        # Keep at most worker_count frames in flight. Point-cloud arrays and
        # compressed projection payloads can be large, so do not enqueue the
        # entire dataset in the executor at once.
        while next_task < total and len(pending) < worker_count:
            sample, rows, local_sensors = tasks[next_task]
            future = executor.submit(process_frame, sample, rows, local_sensors)
            pending[future] = next_task
            next_task += 1

        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                index = pending.pop(future)
                sample = tasks[index][0]
                try:
                    frame = future.result()
                except OSError:
                    raise
                except Exception as exc:
                    # Covers executor/future failures outside process_frame.
                    frame = process_frame(sample, tasks[index][1], tasks[index][2])
                    if frame.get("error") is None:
                        frame["error"] = "worker failed: {}: {}".format(type(exc).__name__, exc)
                frames[index] = frame
                completed += 1
                errors = []
                if frame.get("error"):
                    errors.append(frame["error"])
                errors.extend(camera["channel"] + ": " + camera["error"]
                              for camera in frame.get("cameras", []) if camera.get("error"))
                if errors:
                    frame_issues += 1
                    print("Frame {}: {}".format(sample["token"], "; ".join(errors)), flush=True)
                if completed == 1 or completed % 10 == 0 or completed == total:
                    elapsed = max(time.perf_counter() - started, 1e-9)
                    print("Prepared {}/{} frames ({} issues, {:.2f} frames/s, {} workers)".format(
                        completed, total, frame_issues, completed / elapsed, worker_count), flush=True)

                if next_task < total:
                    next_sample, next_rows, next_sensors = tasks[next_task]
                    next_future = executor.submit(process_frame, next_sample, next_rows, next_sensors)
                    pending[next_future] = next_task
                    next_task += 1

    preview["frames"] = frames
    content = json.dumps(preview, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    index = output/"index.html"
    index.write_text(template.replace("__PREVIEW_DATA__", content).replace(
        "__PROJECTION_JS__",
        Path(__file__).with_name("projection_layer.js").read_text(encoding="utf-8")
    ), encoding="utf-8")
    elapsed = max(time.perf_counter() - started, 1e-9)
    print("Prepared {} frames in {:.2f}s ({:.2f} frames/s, {} workers); "
          "original images are referenced, not copied".format(
              len(frames), elapsed, len(frames) / elapsed, worker_count))
    return index
