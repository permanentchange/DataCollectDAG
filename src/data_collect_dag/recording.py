"""Ordered asynchronous output, bounded admission and recording boundaries."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass
import json
import math
from pathlib import Path
from queue import Queue
import threading
import time
from typing import Dict, Optional
import uuid

from data_collect_dag.io_utils import write_json
from data_collect_dag.calibration import recording_calibration
from data_collect_dag.models import NodeResult
from data_collect_dag.recording_files import MediaBatch, MediaFiles, PoseFile
from data_collect_dag.storage import tracked_write
from data_collect_dag.workers import WorkerPool


@dataclass
class Recording:
    directory: Path
    next_index: int = 0
    saved: int = 0
    first_ns: Optional[int] = None
    last_ns: Optional[int] = None
    pose_ns: int = -1
    poses_written: int = 0
    pose_file: Optional[PoseFile] = None
    error: Optional[str] = None


@dataclass
class SaveJob:
    recording: Recording
    token: str
    index: int
    timestamp_ns: int
    size: int
    media: Dict[str, Future]
    poses: Future
    references: Dict[str, str]
    admitted_at: float


class RecordingRuntime:
    def __init__(self, session, config, sink) -> None:
        self.session = session
        self.config = config
        self.condition = session._state_condition
        self.root = session.session_root / "raw_recordings"
        self.root.mkdir()
        self.tracker = session.storage_tracker
        self.main_source = session.pipeline.main_source
        self.sources = {key: session.app_config.topics[key] for key in sink.config["sources"]}
        self.pose_source = sink.config.get("pose_source")
        self.pose_gap_ns = int(sink.config.get("pose_max_gap_ms", 30) * 1e6)
        self.pose_padding_ns = int(sink.config.get("pose_padding_ms", 80) * 1e6)
        gate = next((node for node in session.pipeline.nodes_by_id.values()
                     if node.node_type == "recording_gate"), None)
        self.gate_enabled = gate is not None
        self.gate_open = not self.gate_enabled
        self._warmup_ns = int(gate.config.get("warmup_ms", 500) * 1e6) if gate else 0
        self._min_groups = self._min_pose_rows = 0
        self._capacity_checked = False
        self._current = None
        self._last_media = {}
        self._last_main_ns = None
        self._jobs = Queue()
        self._abort = threading.Event()
        self._media = MediaFiles(self.sources, self.tracker)
        self._groups, self._bytes, self._poses, self._segments = 0, 0, 0, 0
        self._admitted = 0
        stop = session.pipeline.stop_conditions
        self._save_limit = stop.max_saved_samples if stop else None
        self.draining = False
        self.error = None
        write_json(self.root / "calibration.json", recording_calibration(session.calibration), self.tracker)
        write_json(self.root / "manifest.json", {
            "format_version": 2, "pipeline": session.pipeline.name, "main_source": self.main_source,
            "recording": {"cameras": [key for key, topic in self.sources.items() if topic.role == "image"],
                          "lidars": [key for key, topic in self.sources.items() if topic.role == "pointcloud"],
                          "pose_source": self.pose_source},
            "sensors": {key: {"topic": topic.topic, "sensor_name": topic.sensor_name} for key, topic in self.sources.items()},
        }, self.tracker)
        self.catalog = self.root / "recordings.jsonl"
        self.catalog.touch()
        self._media_pool = WorkerPool(config.media_workers, "media")
        try:
            self._pose_pool = WorkerPool(1, "trajectory")
            self._writer = threading.Thread(target=self._write, name="recording-index", daemon=True)
            self._writer.start()
        except BaseException:
            self._media_pool.shutdown(wait=False)
            if hasattr(self, "_pose_pool"):
                self._pose_pool.shutdown(wait=False)
            raise
        session.metrics.save_output(str(self.catalog))

    def prepare_gate(self, stamp: int, now: float) -> bool:
        """Called under the session condition before a main event is enqueued."""
        if self.error or self.draining:
            return False
        if self.gate_open:
            return True
        # Also wait for older recordings closed by manual pause/input recovery.
        if self._segments or self._groups or self._poses:
            return False
        histories = {}
        for key in self.session._sources:
            is_pose = key == self.pose_source
            history = self.session.cache.continuous_history(
                key, stamp, int(now * 1e9), self._warmup_ns,
                self.pose_gap_ns if is_pose else int(self.config.max_gap_ms * 1e6),
                self.pose_padding_ns if is_pose else 0,
            )
            if history is None:
                return False
            histories[key] = history
        count, span = histories[self.main_source]
        self._min_groups = math.ceil(self.config.target_sec * (count - 1) * 1e9 / span) + 1
        self._min_pose_rows = 0
        if self.pose_source:
            count, span = histories[self.pose_source]
            self._min_pose_rows = math.ceil(
                (self.config.target_sec + 2 * self.pose_padding_ns / 1e9) * (count - 1) * 1e9 / span
            ) + 2
        self._capacity_checked = False
        self.gate_open = True
        self.session.metrics.count("recording_gate_opened")
        self.session.logger.info("recording gate opened after continuous input warmup")
        return True

    def close_gate(self) -> None:
        """Called under the session condition when input generation is reset."""
        if self.gate_enabled and self.gate_open:
            self.gate_open = False
            self.session.metrics.count("recording_gate_closed")

    def allows_sample(self, generation: Optional[int]) -> bool:
        with self.condition:
            return (self.gate_open and not self.draining and not self.error
                    and generation == self.session.cache.generation)

    def _check_gate_capacity(self, batch: MediaBatch) -> None:
        if not self.gate_enabled or self._capacity_checked:
            return
        self._capacity_checked = True
        # Estimate using warmup rates and first group size. Actual payload sizes
        # and rates may vary; admission still enforces each hard capacity.
        needed_bytes = self._min_groups * batch.bytes
        if (self._min_groups > self.config.save_queue_size
                or needed_bytes > self.config.save_buffer_mib * 1024**2
                or self._min_pose_rows > self.config.pose_queue_size):
            self.session.metrics.count("recording_gate_capacity_warning")
            self.session.logger.warning(
                "recording buffer may not cover target_sec=%s without writer progress: "
                "estimated groups=%d bytes=%d poses=%d; limits=%d/%d/%d",
                self.config.target_sec, self._min_groups, needed_bytes, self._min_pose_rows,
                self.config.save_queue_size, self.config.save_buffer_mib * 1024**2,
                self.config.pose_queue_size,
            )

    def admit(self, stamp: int, batch: MediaBatch) -> Optional[str]:
        """Called in source order under the session condition, with no disk I/O."""
        if self.error or self.draining:
            return "save_unavailable"
        if self.gate_enabled and not self.gate_open:
            return "recording_gate_closed"
        if self._save_limit is not None and self._admitted >= self._save_limit:
            return "save_limit_pending"
        stamps = {key: int(frame.meta.source_timestamp_ns) for key, frame in batch.frames.items()}
        if any(value <= self._last_media.get(key, -1) for key, value in stamps.items()):
            if self.gate_enabled:
                return self.backpressure("reused_observation")
            self.boundary("reused_observation")
            return "reused_observation"
        max_gap_ns = self.config.max_gap_ms * 1e6
        if self._last_main_ns is not None:
            if stamp - self._last_main_ns > max_gap_ns:
                if self.gate_enabled:
                    return self.backpressure("main_timestamp_gap")
                self.boundary("main_timestamp_gap")
            else:
                gaps = [key for key, value in stamps.items() if value - self._last_media[key] > max_gap_ns]
                if gaps:
                    for key in gaps:
                        self.session.metrics.count(f"media_gap/{key}")
                    if self.gate_enabled:
                        return self.backpressure("media_timestamp_gap")
                    self.boundary("media_timestamp_gap")
        self._check_gate_capacity(batch)
        size = batch.bytes
        budget = self.config.save_buffer_mib * 1024**2
        if size > budget or len(batch.poses) > self.config.pose_queue_size:
            self._fail(RuntimeError("single group exceeds save_buffer_mib or pose_queue_size"))
            return "group_exceeds_buffer"
        record = self._current
        poses = tuple(frame for frame in batch.poses
                      if record is None or frame.meta.source_timestamp_ns > record.pose_ns)
        if record and poses and record.pose_ns > 0 and poses[0].meta.source_timestamp_ns - record.pose_ns > self.pose_gap_ns:
            # This batch has valid internal pose coverage, but it cannot extend
            # the previous trajectory. Close that segment and let this complete
            # batch start a new Recording without resetting the input gate.
            self.boundary("pose_gap")
            record, poses = None, batch.poses
        if self._groups >= self.config.save_queue_size:
            return self.backpressure("save_queue_full")
        if self._bytes + size > budget:
            return self.backpressure("save_buffer_full")
        if self._poses + len(poses) > self.config.pose_queue_size:
            return self.backpressure("pose_queue_full")

        if record is None:
            record = self._current = Recording(self.root / uuid.uuid4().hex)
            self._segments += 1
        token = uuid.uuid4().hex
        staging = record.directory / ".pending" / token
        self._admitted += 1
        self._groups += 1
        self._bytes += size
        self._poses += len(poses)
        self._queues()
        media = {key: self._media_pool.submit(self._media.write, staging, key, frame)
                 for key, frame in batch.frames.items()}
        pose_job = self._pose_pool.submit(self._write_poses, record, poses)
        self._jobs.put(SaveJob(record, token, record.next_index, stamp, size, media,
                               pose_job, dict(batch.references), time.monotonic()))
        record.next_index += 1
        if poses:
            record.pose_ns = poses[-1].meta.source_timestamp_ns
        self._last_main_ns = stamp
        self._last_media = stamps
        self.session.metrics.count("save_admitted")
        return None

    def boundary(self, reason: str, *, reset_clock: bool = False) -> None:
        if self._current is not None:
            record, self._current = self._current, None
            self._jobs.put((record, reason, self._pose_pool.submit(self._close_pose_file, record)))
        self._last_main_ns = None
        if reset_clock:
            self._last_media.clear()

    def backpressure(self, reason: str) -> str:
        if self.draining:
            return reason
        self.draining = True
        self.boundary(reason)
        self.session.logger.warning("recording admission paused reason=%s groups=%d bytes=%d poses=%d",
                                    reason, self._groups, self._bytes, self._poses)
        self.session.reset_inputs(reason)
        self._resume_if_empty()
        return reason

    def _resume_if_empty(self) -> None:
        if self.draining and not self.error and not self._segments and not self._groups and not self._poses:
            self.draining = False
            self.session.logger.info("recording backlog drained")

    def _queues(self) -> None:
        for name, count in (("save_groups", self._groups), ("save_bytes", self._bytes), ("poses", self._poses)):
            self.session.metrics.queue_size(name, count)

    def _write_poses(self, record: Recording, frames) -> None:
        count = 0
        try:
            if not frames:
                return
            if record.pose_file is None:
                record.directory.mkdir(parents=True, exist_ok=True)
                record.pose_file = PoseFile(record.directory / "odom.csv")
            for frame in frames:
                if self._abort.is_set():
                    raise RuntimeError("trajectory drain aborted")
                record.pose_file.write(frame)
                count += 1
            record.pose_file.handle.flush()
            record.poses_written += count
            self.session.metrics.count("poses_written", count)
            if self.tracker:
                self.tracker.refresh(record.directory / "odom.csv")
        finally:
            with self.condition:
                self._poses -= len(frames)
                self._queues()

    def _close_pose_file(self, record: Recording) -> None:
        if record.pose_file is not None:
            record.pose_file.handle.close()

    def _write(self) -> None:
        while (job := self._jobs.get()) is not None:
            if isinstance(job, SaveJob):
                self._commit(job)
            else:
                self._finish(*job)
            del job

    def _commit(self, job: SaveJob) -> None:
        record = job.recording
        failure = None
        rows = {}
        try:
            for key, future in job.media.items():
                try:
                    row, encode, write = future.result()
                    rows[key] = row
                    self.session.metrics.duration("jpeg_encode" if encode else "cloud_write", encode or write)
                    if encode:
                        self.session.metrics.duration("jpeg_write", write)
                except Exception as exc:
                    failure = failure or exc
            job.poses.result()
            if failure is not None:
                raise failure
            if self._abort.is_set() or record.error or self.error:
                raise RuntimeError(record.error or self.error or "save drain aborted")
            if job.index == 0:
                write_json(record.directory / "recording_meta.json",
                           {"token": record.directory.name, "closed": False}, self.tracker)
            started = time.monotonic()
            try:
                commit_timings = self._media.commit(
                    record.directory, job.token, job.index, self.main_source,
                    job.timestamp_ns, rows, job.references,
                )
            finally:
                self.session.metrics.duration("index_commit", time.monotonic() - started)
            for name, elapsed in commit_timings.items():
                self.session.metrics.duration(name, elapsed)
            if self._abort.is_set():
                raise RuntimeError("save drain expired during index commit")
            self.session.metrics.duration("save_latency", time.monotonic() - job.admitted_at)
            record.first_ns = job.timestamp_ns if record.first_ns is None else record.first_ns
            record.last_ns = job.timestamp_ns
            record.saved += 1
            self.session.media_saved()
        except Exception as exc:
            record.error = str(exc)
            self._media.remove(record.directory / ".pending" / job.token)
            self.session.metrics.sample_finished(NodeResult.FAIL_SAMPLE, "save_failed")
            self._fail(exc)
        finally:
            with self.condition:
                self._groups -= 1
                self._bytes -= job.size
                self._queues()

    def _finish(self, record: Recording, reason: str, poses_closed: Future) -> None:
        try:
            poses_closed.result()
            duration = (record.last_ns - record.first_ns) / 1e9 if record.saved else 0.0
            pose = record.pose_file
            meta = {
                "token": record.directory.name, "closed": not record.error and not self._abort.is_set(),
                "end_reason": "save_failed" if record.error else reason,
                "end_timestamp_ns": str(record.last_ns) if record.saved else None,
                "start_timestamp_ns": str(record.first_ns) if record.saved else None,
                "duration_sec": duration, "saved": record.saved, "poses": record.poses_written,
                "meets_target": not record.error and not self._abort.is_set() and duration >= self.config.target_sec,
                "error": record.error, "map_from_odom": pose.origin.tolist() if pose and pose.origin is not None else None,
            }
            record.directory.mkdir(exist_ok=True)
            write_json(record.directory / "recording_meta.json", meta, self.tracker)
            with tracked_write(self.catalog, self.tracker), self.catalog.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(meta) + "\n")
            self.session.metrics.count("recordings")
            if meta["meets_target"]:
                self.session.metrics.count("recordings_meeting_target")
            elif meta["closed"]:
                self.session.metrics.count("recordings_below_target")
            else:
                self.session.metrics.count("recordings_incomplete")
        except Exception as exc:
            self._fail(exc)
        finally:
            with self.condition:
                self._segments -= 1
                self._resume_if_empty()

    def _fail(self, exc: Exception) -> None:
        with self.condition:
            if self.error is None:
                self.error = str(exc)
                self.session.runtime_failed(exc, "save_failed")

    def close(self, reason: str, deadline: float) -> None:
        with self.condition:
            self.boundary(reason)
            self._jobs.put(None)
        self._writer.join(max(0, deadline - time.monotonic()))
        timed_out = self._writer.is_alive()
        if timed_out:
            self._abort.set()
            with self.condition:
                self.session.metrics.count("unfinished_save_groups", self._groups)
                self.session.metrics.count("unfinished_pose_rows", self._poses)
        self._media_pool.shutdown(wait=False, cancel_futures=timed_out)
        self._pose_pool.shutdown(wait=False, cancel_futures=timed_out)
        if timed_out:
            raise TimeoutError("recording did not drain within stop_timeout_sec; unfinished groups are not counted")
        if self.error is not None:
            raise RuntimeError(self.error)
