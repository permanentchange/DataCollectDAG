"""Ordered asynchronous output, bounded admission and recording boundaries."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass
import json
from pathlib import Path
from queue import Queue
import threading
import time
from typing import Dict, Optional
import uuid

from data_collect_dag.io_utils import write_json
from data_collect_dag.calibration import recording_calibration
from data_collect_dag.models import NodeResult
from data_collect_dag.recording_files import MediaBatch, MediaFiles, LocalizationWriter
from data_collect_dag.storage import tracked_write
from data_collect_dag.workers import WorkerPool


@dataclass
class Recording:
    directory: Path
    next_index: int = 0
    saved: int = 0
    first_ns: Optional[int] = None
    last_ns: Optional[int] = None
    error: Optional[str] = None


@dataclass
class SaveJob:
    recording: Recording
    token: str
    index: int
    timestamp_ns: int
    size: int
    media: Dict[str, Future]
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
                          "pose_source": self.pose_source,
                          "pose_file": "odom.csv" if self.pose_source else None},
            "sensors": {key: {"topic": topic.topic, "sensor_name": topic.sensor_name} for key, topic in self.sources.items()},
        }, self.tracker)
        self.catalog = self.root / "recordings.jsonl"
        self.catalog.touch()
        self.localization = None
        if self.pose_source:
            factory = getattr(session.ros_adapter, "create_localization_writer", None)
            if factory is not None:
                self.localization = factory(session, self.root, config.pose_queue_size, self.pose_source)
            if self.localization is None:
                self.localization = LocalizationWriter(self.root, config.pose_queue_size, self.tracker,
                                                       session.metrics, session.logger)
        self._media_pool = None
        try:
            self._media_pool = WorkerPool(config.media_workers, "media")
            self._writer = threading.Thread(target=self._write, name="recording-index", daemon=True)
            self._writer.start()
        except BaseException:
            if self._media_pool is not None:
                self._media_pool.shutdown(wait=False)
            if self.localization is not None:
                self.localization.close(time.monotonic() + 1)
            raise
        session.metrics.save_output(str(self.catalog))

    def prepare_gate(self) -> bool:
        """Called under the session condition before a main event is enqueued."""
        if self.error or self.draining:
            return False
        if self.gate_open:
            return True
        # Also wait for older recordings closed by manual pause/input recovery.
        if self._segments > int(self._current is not None) or self._groups:
            return False
        self.gate_open = True
        self.session.metrics.count("recording_gate_opened")
        self.session.logger.info("recording admission ready")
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
            return "reused_observation"
        size = batch.bytes
        budget = self.config.save_buffer_mib * 1024**2
        if size > budget:
            self._fail(RuntimeError("single group exceeds save_buffer_mib"))
            return "group_exceeds_buffer"
        record = self._current
        if self._groups >= self.config.save_queue_size:
            return self.backpressure("save_queue_full")
        if self._bytes + size > budget:
            return self.backpressure("save_buffer_full")

        if record is None:
            record = self._current = Recording(self.root / uuid.uuid4().hex)
            self._segments += 1
        token = uuid.uuid4().hex
        staging = record.directory / ".pending" / token
        self._admitted += 1
        self._groups += 1
        self._bytes += size
        self._queues()
        media = {key: self._media_pool.submit(self._media.write, staging, key, frame)
                 for key, frame in batch.frames.items()}
        self._jobs.put(SaveJob(record, token, record.next_index, stamp, size, media,
                               dict(batch.references), time.monotonic()))
        record.next_index += 1
        self._last_main_ns = stamp
        self._last_media = stamps
        self.session.metrics.count("save_admitted")
        return None

    def boundary(self, reason: str, *, reset_clock: bool = False) -> None:
        if self._current is not None:
            record, self._current = self._current, None
            self._jobs.put((record, reason))
        self._last_main_ns = None
        if reset_clock:
            self._last_media.clear()

    def backpressure(self, reason: str) -> str:
        if self.draining:
            return reason
        self.draining = True
        self.session.logger.warning("recording admission paused reason=%s groups=%d bytes=%d poses=%d",
                                    reason, self._groups, self._bytes, self._poses)
        self.session.reset_inputs(reason)
        self._resume_if_empty()
        return reason

    def _resume_if_empty(self) -> None:
        if self.draining and not self.error and not self._groups:
            self.draining = False
            self.session.logger.info("recording backlog drained")

    def _queues(self) -> None:
        for name, count in (("save_groups", self._groups), ("save_bytes", self._bytes)):
            self.session.metrics.queue_size(name, count)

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
                self._resume_if_empty()

    def _finish(self, record: Recording, reason: str) -> None:
        try:
            duration = (record.last_ns - record.first_ns) / 1e9 if record.saved else 0.0
            meta = {
                "token": record.directory.name, "closed": not record.error and not self._abort.is_set(),
                "end_reason": "save_failed" if record.error else reason,
                "end_timestamp_ns": str(record.last_ns) if record.saved else None,
                "start_timestamp_ns": str(record.first_ns) if record.saved else None,
                "duration_sec": duration, "saved": record.saved, "pose_file": "../odom.csv" if self.pose_source else None,
                "meets_target": not record.error and not self._abort.is_set() and duration >= self.config.target_sec,
                "error": record.error, "map_from_odom": (
                    self.localization.file.origin.tolist() if self.localization is not None
                    and self.localization.file.origin is not None else None),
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
        # Keep independent pose reception alive throughout media draining.
        pose_error = None
        if self.localization is not None:
            try:
                self.localization.close(deadline)
            except Exception as exc:
                pose_error = exc
        if timed_out:
            raise TimeoutError("recording did not drain within stop_timeout_sec; unfinished groups are not counted")
        if self.error is not None:
            raise RuntimeError(self.error)
        if pose_error is not None:
            raise pose_error
