"""Dataset-neutral media, pose and index serialization."""
from __future__ import annotations

import csv
from io import BytesIO
from dataclasses import dataclass
import json
import math
from pathlib import Path
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

import numpy as np
from PIL import Image

from data_collect_dag.io_utils import write_json
from data_collect_dag.models import FrameLike, LocalizationFrame
from data_collect_dag.opencv_compat import load_cv2
from data_collect_dag.raw_data import save_raw_cloud
from data_collect_dag.ros_messages import ensure_image_frame_decoded
from data_collect_dag.storage import tracked_write
from data_collect_dag.transforms import build_transform_matrix, invert_transform


@dataclass
class MediaBatch:
    frames: Dict[str, FrameLike]
    references: Dict[str, str]
    poses: Tuple[LocalizationFrame, ...]

    @property
    def bytes(self) -> int:
        total = 0
        for frame in self.frames.values():
            data = getattr(frame.raw_msg_ref, "data", None)
            pixels = getattr(frame, "image_bgr", None)
            if data is not None:
                total += len(data)
            if pixels is not None:
                total += pixels.nbytes
        return total


def save_image(path: Path, frame, tracker, cv2) -> Tuple[float, float]:
    started = time.monotonic()
    msg = frame.raw_msg_ref
    if cv2 is not None:
        if frame.image_bgr is None and frame.encoding in {"bgr8", "mono8"}:
            channels = 3 if frame.encoding == "bgr8" else 1
            rows = np.frombuffer(msg.data, dtype=np.uint8).reshape(frame.height, msg.step)
            pixels = rows[:, :frame.width * channels]
            if channels == 3:
                pixels = pixels.reshape(frame.height, frame.width, channels)
        else:
            pixels = ensure_image_frame_decoded(frame).image_bgr
        ok, jpeg = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if not ok:
            raise OSError(f"JPEG encoding failed for {path}")
        encoded = time.monotonic()
        with tracked_write(path, tracker), path.open("wb") as handle:
            handle.write(jpeg)
    else:
        modes = {"bgr8": "BGR", "rgb8": "RGB", "bgra8": "BGRX", "rgba8": "RGBX", "mono8": "L"}
        if frame.image_bgr is None and frame.encoding in modes:
            image = Image.frombytes("L" if frame.encoding == "mono8" else "RGB",
                                   (frame.width, frame.height), bytes(msg.data), "raw",
                                   modes[frame.encoding], msg.step)
        else:
            image = Image.fromarray(ensure_image_frame_decoded(frame).image_bgr[:, :, ::-1])
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=95)
        encoded = time.monotonic()
        with tracked_write(path, tracker), path.open("wb") as handle:
            handle.write(buffer.getbuffer())
    return encoded - started, time.monotonic() - encoded


class MediaFiles:
    def __init__(self, sensors, tracker) -> None:
        self.sensors = sensors
        self.tracker = tracker
        try:
            self.cv2 = load_cv2()
        except RuntimeError:
            self.cv2 = None

    def write(self, staging: Path, key: str, frame):
        started = time.monotonic()
        topic = self.sensors[key]
        row = {"token": uuid.uuid4().hex, "topic_key": key,
               "timestamp_ns": str(frame.meta.source_timestamp_ns),
               "receive_timestamp_ns": str(frame.meta.receive_timestamp_ns), "frame_id": frame.meta.frame_id}
        if topic.role == "image":
            relative = Path("images") / (topic.sensor_name + ".jpg")
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            encode, write = save_image(path, frame, self.tracker, self.cv2)
            row.update(width=frame.width, height=frame.height)
        else:
            relative = Path("lidars") / (topic.sensor_name + ".npz")
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with tracked_write(path, self.tracker):
                save_raw_cloud(path, frame.raw_msg_ref)
            encode, write = 0.0, time.monotonic() - started
        row["filename"] = relative.as_posix()
        return row, encode, write

    def commit(self, directory, token, index, main_key, stamp, rows, references) -> Dict[str, float]:
        staging = directory / ".pending" / token
        destination = directory / "frames" / token
        destination.parent.mkdir(exist_ok=True)
        for key, reference in references.items():
            if key in rows and reference in rows:
                rows[key]["reference_key"] = reference
                rows[key]["offset_ms"] = (int(rows[key]["timestamp_ns"]) - int(rows[reference]["timestamp_ns"])) / 1e6
        document = {"token": token, "frame_index": index, "reference_key": main_key,
                    "reference_timestamp_ns": str(stamp), "observations": rows}

        started = time.monotonic()
        write_json(staging / "frame.json", document, self.tracker)
        frame_json_write = time.monotonic() - started

        started = time.monotonic()
        if self.tracker:
            paths = [Path(row["filename"]) for row in rows.values()]
            self.tracker.rename_tree(staging, destination, [*paths, Path("frame.json")])
        else:
            staging.rename(destination)
        frame_directory_publish = time.monotonic() - started

        entry = {key: document[key] for key in ("token", "frame_index", "reference_timestamp_ns")}
        entry["filename"] = (destination.relative_to(directory) / "frame.json").as_posix()
        path = directory / "index.jsonl"
        started = time.monotonic()
        try:
            with tracked_write(path, self.tracker), path.open("ab") as stream:
                cursor = stream.tell()
                try:
                    stream.write((json.dumps(entry) + "\n").encode())
                    stream.flush()
                except Exception:
                    stream.seek(cursor)
                    stream.truncate()
                    raise
        except Exception:
            self.remove(destination)
            raise
        return {
            "frame_json_write": frame_json_write,
            "frame_directory_publish": frame_directory_publish,
            "index_append": time.monotonic() - started,
        }

    def remove(self, directory: Path) -> None:
        paths = list(directory.rglob("*")) if self.tracker else ()
        shutil.rmtree(directory, ignore_errors=True)
        for path in paths:
            self.tracker.refresh(path)


class PoseFile:
    def __init__(self, path: Path) -> None:
        self.handle = path.open("w", encoding="utf-8", newline="")
        self.origin = None
        self.last_stamp = None
        self.segment = 0
        self.writer = csv.writer(self.handle)
        try:
            self.writer.writerow(["timestamp_ns", "x", "y", "z", "qw", "qx", "qy", "qz", "pose_segment", "receive_timestamp_ns"])
        except Exception:
            self.handle.close()
            raise

    def write(self, frame) -> None:
        position = tuple(map(float, frame.position_xyz))
        quaternion = tuple(map(float, frame.quaternion_xyzw))
        norm = math.hypot(*quaternion)
        if not norm or not all(map(math.isfinite, (*position, *quaternion))):
            raise ValueError("invalid localization pose")
        bx, by, bz, bw = [value / norm for value in quaternion]
        if self.origin is None:
            self.origin = build_transform_matrix(position, [bx, by, bz, bw])
            inverse = invert_transform(self.origin)
            self.rotation = inverse[:3, :3].tolist()
            self.translation = inverse[:3, 3].tolist()
            self.inverse_quaternion = -bx, -by, -bz, bw
        x, y, z = [sum(a * b for a, b in zip(row, position)) + offset
                   for row, offset in zip(self.rotation, self.translation)]
        ax, ay, az, aw = self.inverse_quaternion
        q = [aw*bw-ax*bx-ay*by-az*bz, aw*bx+ax*bw+ay*bz-az*by,
             aw*by-ax*bz+ay*bw+az*bx, aw*bz+ax*by-ay*bx+az*bw]
        stamp = frame.meta.source_timestamp_ns
        if self.last_stamp is not None and stamp <= self.last_stamp:
            self.segment += 1
        self.last_stamp = stamp
        self.writer.writerow([stamp, x, y, z, *q, self.segment, frame.meta.receive_timestamp_ns])


class LocalizationWriter:
    """Session-owned bounded stream, independent of media admission."""

    def __init__(self, root: Path, capacity: int, tracker: Any, metrics: Any, logger: Any) -> None:
        import queue
        import threading
        self.root, self.tracker, self.metrics, self.logger = root, tracker, metrics, logger
        self.queue = queue.Queue(maxsize=capacity)
        self.stopping = threading.Event()
        self.rows = 0
        self.error = None
        self.file = PoseFile(root / "odom.csv")
        self.thread = threading.Thread(target=self._run, name="localization-writer", daemon=True)
        self.thread.start()

    @property
    def map_from_odom(self) -> Optional[List[List[float]]]:
        origin = self.file.origin
        return origin.tolist() if origin is not None else None

    def append(self, frame: LocalizationFrame) -> None:
        from queue import Full
        if self.stopping.is_set():
            return
        try:
            self.queue.put_nowait(frame)
            self.metrics.queue_size("poses", self.queue.qsize())
        except Full:
            self.metrics.count("pose_queue_full")

    def _run(self) -> None:
        from queue import Empty
        try:
            while not self.stopping.is_set() or not self.queue.empty():
                try:
                    frame = self.queue.get(timeout=.1)
                    self.metrics.queue_size("poses", self.queue.qsize())
                except Empty:
                    continue
                try:
                    self.file.write(frame)
                    self.rows += 1
                    self.metrics.count("poses_written")
                    if self.rows % 20 == 0 or self.queue.empty():
                        self.file.handle.flush()
                        if self.tracker:
                            self.tracker.refresh(self.root / "odom.csv")
                except Exception as exc:
                    self.metrics.count("pose_write_errors")
                    if self.error is None:
                        self.error = str(exc)
                        self.logger.warning("localization write error: %s", exc)
        finally:
            try:
                self.file.handle.close()
                write_json(self.root / "pose_meta.json", {
                    "poses": self.rows, "error": self.error,
                    "map_from_odom": self.map_from_odom,
                }, self.tracker)
                if self.tracker:
                    self.tracker.refresh(self.root / "odom.csv")
            except Exception as exc:
                self.error = str(exc)
                self.metrics.count("pose_write_errors")
                self.logger.warning("localization finalization error: %s", exc)

    def close(self, deadline: float) -> None:
        import time
        self.stopping.set()
        self.thread.join(max(0, deadline - time.monotonic()))
        if self.thread.is_alive():
            self.metrics.count("unfinished_pose_rows", self.queue.qsize())
            raise TimeoutError("localization writer did not drain within stop_timeout_sec")
