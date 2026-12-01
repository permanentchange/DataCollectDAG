"""Publish whole media groups; write each recording's continuous poses separately."""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import queue
import shutil
import threading
from typing import Any, Dict
import uuid

from PIL import Image

from data_collect_dag.io_utils import save_jpg, write_json
from data_collect_dag.raw_data import save_raw_cloud
from data_collect_dag.ros_messages import ensure_image_frame_decoded
from data_collect_dag.storage import tracked_write
from data_collect_dag.transforms import build_transform_matrix, invert_transform


class RecordingFiles:
    def __init__(self, owner: Any, recording: Any) -> None:
        self.owner, self.recording = owner, recording
        self.directory = owner.root / recording.token
        self.directory.mkdir()
        (self.directory / "frames").mkdir()
        (self.directory / ".pending").mkdir()
        self.metadata = {"token": recording.token, "closed": False, "map_from_odom": None}
        self.tracker = owner.tracker
        self.index = None
        self.poses = None
        self.pose_thread = None
        self.origin = None
        self.last_pose_ns = None
        try:
            write_json(self.directory / "recording_meta.json", self.metadata, self.tracker)
            self.index = (self.directory / "index.jsonl").open("w", encoding="utf-8")
            self.poses = (self.directory / "odom.csv").open("w", encoding="utf-8", newline="")
            self.pose_writer = csv.writer(self.poses)
            self.pose_writer.writerow(["timestamp_ns", "x", "y", "z", "qw", "qx", "qy", "qz", "pose_segment"])
            self.pose_thread = threading.Thread(target=self._pose_loop, name="raw-poses", daemon=True)
            self.pose_thread.start()
        except Exception:
            for handle in (self.index, self.poses):
                if handle is not None:
                    handle.close()
            raise
        owner.session.logger.info("raw recording started token=%s", recording.token)

    def write_group(self, group: Any) -> None:
        token = uuid.uuid4().hex
        staging = self.directory / ".pending" / token
        destination = self.directory / "frames" / token
        staging.mkdir()
        futures = []
        rows = {}
        try:
            for key, frame in group.observations.items():
                futures.append((key, self.owner.media_pool.submit(self.save_media, staging, key, frame)))
            failure = None
            for key, future in futures:
                try:
                    rows[key] = future.result()
                except Exception as exc:
                    failure = failure or exc
            if failure is not None:
                raise failure
            if self.owner.error is not None:
                raise RuntimeError(str(self.owner.error))
            root = self.owner.config["sync"]["reference_key"]
            for key, rule in self.owner.config["sync"]["rules"].items():
                rows[key]["reference_key"] = rule["reference_key"]
                rows[key]["offset_ms"] = (int(rows[key]["timestamp_ns"])
                    - int(rows[rule["reference_key"]]["timestamp_ns"])) / 1e6
            document = {"token": token, "frame_index": group.index, "reference_key": root,
                        "reference_timestamp_ns": rows[root]["timestamp_ns"], "observations": rows}
            write_json(staging / "frame.json", document, self.tracker)
            if self.tracker:
                self.tracker.rename_tree(staging, destination)
            else:
                staging.rename(destination)
            entry = {key: document[key] for key in ("token", "frame_index", "reference_timestamp_ns")}
            entry["filename"] = (destination.relative_to(self.directory) / "frame.json").as_posix()
            self.index.write(json.dumps(entry) + "\n")
            self.index.flush()
            if self.tracker:
                self.tracker.refresh(self.directory / "index.jsonl")
            self.owner.session.metrics.sample_saved()
            self.owner.session._check_saved_sample_limit()
            self.owner.session.status_manager.update_metrics(self.owner.session.metrics.metrics)
        except Exception:
            # All submitted writers must finish before their staging files are removed.
            for _, future in futures:
                try:
                    future.result()
                except Exception:
                    pass
            paths = list(staging.rglob("*")) if staging.exists() else []
            shutil.rmtree(staging, ignore_errors=True)
            if self.tracker:
                for path in paths:
                    self.tracker.refresh(path)
            raise

    def save_media(self, staging: Path, key: str, frame: Any) -> Dict[str, Any]:
        token = uuid.uuid4().hex
        row = {"token": token, "topic_key": key, "timestamp_ns": str(frame.meta.source_timestamp_ns),
               "receive_timestamp_ns": str(frame.meta.receive_timestamp_ns), "frame_id": frame.meta.frame_id}
        name = self.owner.sensors[key]["sensor_name"]
        if key in self.owner.config["cameras"]:
            relative = Path("images") / (name + ".jpg")
            path = staging / relative
            path.parent.mkdir(exist_ok=True)
            modes = {"bgr8": "BGR", "rgb8": "RGB", "bgra8": "BGRX", "rgba8": "RGBX", "mono8": "L"}
            if frame.image_bgr is None and frame.encoding in modes:
                image = Image.frombytes("L" if frame.encoding == "mono8" else "RGB",
                    (frame.width, frame.height), bytes(frame.raw_msg_ref.data), "raw",
                    modes[frame.encoding], int(frame.raw_msg_ref.step))
                if image.mode == "L":
                    image = image.convert("RGB")
                with tracked_write(path, self.tracker):
                    image.save(str(path), format="JPEG", quality=95)
            else:
                image = ensure_image_frame_decoded(frame)
                save_jpg(path, image.image_bgr, storage_tracker=self.tracker)
            row.update(width=frame.width, height=frame.height)
        else:
            relative = Path("lidars") / (name + ".npz")
            path = staging / relative
            path.parent.mkdir(exist_ok=True)
            with tracked_write(path, self.tracker):
                save_raw_cloud(path, frame.raw_msg_ref)
        row["filename"] = relative.as_posix()
        return row

    def _pose_loop(self) -> None:
        count = 0
        try:
            while not self.recording.pose_stop.is_set() or not self.recording.poses.empty():
                try:
                    frame = self.recording.poses.get(timeout=0.05)
                except queue.Empty:
                    continue
                self._write_pose(frame)
                count += 1
                if count % 200 == 0:
                    self.poses.flush()
                    if self.tracker:
                        self.tracker.refresh(self.directory / "odom.csv")
        except Exception as exc:
            self.owner.fail(exc)
        finally:
            try:
                self.poses.close()
                if self.tracker:
                    self.tracker.refresh(self.directory / "odom.csv")
            except Exception as exc:
                self.owner.fail(exc)

    def _write_pose(self, frame: Any) -> None:
        position = [float(value) for value in frame.position_xyz]
        quaternion = [float(value) for value in frame.quaternion_xyzw]
        if not all(math.isfinite(value) for value in position + quaternion):
            raise ValueError("non-finite localization pose")
        norm = math.sqrt(sum(value*value for value in quaternion))
        if norm == 0:
            raise ValueError("zero localization quaternion")
        timestamp = int(frame.meta.source_timestamp_ns)
        if self.last_pose_ns is not None and timestamp <= self.last_pose_ns:
            raise ValueError("localization timestamps must be strictly increasing within a recording")
        self.last_pose_ns = timestamp
        bx, by, bz, bw = [value/norm for value in quaternion]
        if self.origin is None:
            pose = build_transform_matrix(position, [bx, by, bz, bw])
            self.origin = invert_transform(pose)
            self.local_rotation = self.origin[:3, :3].tolist()
            self.local_translation = self.origin[:3, 3].tolist()
            self.inverse_quaternion = [-bx, -by, -bz, bw]
            self.metadata["map_from_odom"] = pose.tolist()
        local = [sum(a*b for a, b in zip(row, position))+offset
                 for row, offset in zip(self.local_rotation, self.local_translation)]
        ax, ay, az, aw = self.inverse_quaternion
        q = [aw*bw-ax*bx-ay*by-az*bz, aw*bx+ax*bw+ay*bz-az*by,
             aw*by-ax*bz+ay*bw+az*bx, aw*bz+ax*by-ay*bx+az*bw]
        self.pose_writer.writerow([str(timestamp), *local, *q, 0])

    def close(self) -> None:
        self.recording.pose_stop.set()
        self.pose_thread.join(timeout=self.owner.session.app_config.runtime.stop_timeout_sec)
        if self.pose_thread.is_alive():
            self.owner.fail(RuntimeError("pose writer did not drain within stop_timeout_sec"))
            # Do not close a handle still used by a live thread or mark the recording closed.
            self.index.close()
            return
        failure = None
        for handle, name in ((self.index, "index.jsonl"), (self.poses, "odom.csv")):
            try:
                handle.close()
                if self.tracker:
                    self.tracker.refresh(self.directory / name)
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            self.owner.fail(failure)
        self.metadata.update(closed=self.owner.error is None, end_reason=self.recording.end_reason,
                             end_timestamp_ns=str(self.recording.end_timestamp_ns))
        write_json(self.directory / "recording_meta.json", self.metadata, self.tracker)
        for name in ("index.jsonl", "odom.csv"):
            self.owner.session.metrics.save_output(str(self.directory / name))
        self.owner.session.logger.info("raw recording ended token=%s closed=%s reason=%s timestamp_ns=%s",
            self.recording.token, self.metadata["closed"], self.recording.end_reason, self.recording.end_timestamp_ns)
