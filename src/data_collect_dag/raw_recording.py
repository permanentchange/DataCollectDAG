"""Bounded source-time group assembly, ordered media commits and independent poses."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import queue
import threading
import time
from typing import Any, Dict
import uuid

import numpy as np

from data_collect_dag.io_utils import write_json
from data_collect_dag.models import NodeResult
from data_collect_dag.raw_sync import match_group
from data_collect_dag.raw_writer import RecordingFiles


@dataclass
class Recording:
    token: str
    poses: Any
    pose_stop: threading.Event = field(default_factory=threading.Event)
    next_index: int = 0
    last_pose_ns: Any = None
    end_reason: str = ""
    end_timestamp_ns: int = 0


@dataclass
class Group:
    index: int
    observations: Dict[str, Any]


class RawRecorder:
    def __init__(self, session: Any) -> None:
        self.session = session
        self.config = session.pipeline.raw_recording
        self.sync = self.config["sync"]
        self.reference_key = self.sync["reference_key"]
        self.cache = session.cache
        self.root = session.session_root / "raw_recordings"
        self.root.mkdir()
        self.tracker = session.storage_tracker
        self.sensors = {key: {"topic": session.app_config.topics[key].topic,
                             "sensor_name": session.app_config.topics[key].sensor_name}
                        for key in self.config["cameras"] + self.config["lidars"]}
        write_json(self.root / "calibration.json", session.calibration, self.tracker)
        write_json(self.root / "manifest.json", {
            "format_version": 2, "pipeline": session.pipeline.name,
            "main_source": self.reference_key, "recording": self.config, "sensors": self.sensors,
        }, self.tracker)
        self.condition = threading.Condition(threading.RLock())
        self._stop = threading.Event()
        self.assembler_done = threading.Event()
        self.error = None
        self._draining = False
        self._generation = 0
        self._pending = deque()
        # Only complete groups consume slots. End markers are bounded by admitted groups.
        self.queue = queue.Queue()
        self._inflight = 0
        self._records_pending = 0
        self._record = None
        self._last_root_ns = None
        self._last_pose_ns = None
        self._last_speed_ns = None
        self._last_selected_ns = None
        self._minimum_ns = 0
        self._pose_capacity = session.app_config.cache_policies[self.config["pose_source"]].max_frames
        speed_capacity = session.app_config.cache_policies[self.config["speed_source"]].max_frames
        self._speeds = deque(maxlen=speed_capacity)
        self._minimum_speed = float(np.float32(self.config["min_abs_speed_mps"]))
        self._speed_age = self.config["speed_max_age_ms"] / 1000.0
        self.media_pool = ThreadPoolExecutor(max_workers=session.app_config.runtime.node_workers,
                                              thread_name_prefix="raw-media")
        self._thread = threading.Thread(target=self._assemble_loop, name="raw-assembler", daemon=True)
        self._writer = threading.Thread(target=self._writer_loop, name="raw-writer", daemon=True)
        try:
            self._writer.start()
            self._thread.start()
        except Exception:
            self._stop.set()
            self.assembler_done.set()
            if self._writer.ident is not None:
                self._writer.join(timeout=session.app_config.runtime.stop_timeout_sec)
            self.media_pool.shutdown(wait=True)
            raise
        session.logger.info("raw v2 root=%s queue_size=%s complete groups including active write max_fps=%s",
                            self.reference_key, self.config["queue_size"], self.config["max_fps"])

    @property
    def draining(self) -> bool:
        with self.condition:
            return self._draining

    def accept(self, topic_key: str, frame: Any) -> None:
        if topic_key not in self.sensors and topic_key not in (self.config["pose_source"], self.config["speed_source"]):
            return
        try:
            with self.condition:
                if self._stop.is_set() or self.error is not None:
                    return
                if self._draining:
                    self.session.metrics.cache_dropped(topic_key, "raw_backpressure_paused")
                    return
                stamp = int(frame.meta.source_timestamp_ns)
                received = time.monotonic()
                # High-rate status/pose streams may reach the next bag loop before the root.
                previous = (self._last_pose_ns if topic_key == self.config["pose_source"] else
                            self._last_speed_ns if topic_key == self.config["speed_source"] else
                            self._last_root_ns if topic_key == self.reference_key else None)
                if previous is not None and stamp < previous:
                    self._close_segment_locked("timestamp_reset", previous)
                    self._clear_locked()
                gap = None
                if topic_key == self.reference_key:
                    if stamp == self._last_root_ns:
                        self.session.metrics.cache_dropped(topic_key, "raw_duplicate_reference")
                        return
                    if self._last_root_ns is not None and stamp - self._last_root_ns > self.sync["max_main_gap_ms"] * 1e6:
                        gap = ("main_timestamp_gap", self._last_root_ns + 1)
                    self._last_root_ns = stamp
                elif topic_key == self.config["pose_source"]:
                    self._last_pose_ns = stamp
                elif topic_key == self.config["speed_source"]:
                    self._last_speed_ns = stamp
                    self._speeds.append((frame, received))
                for reason in self.cache.append(topic_key, frame):
                    self.session.metrics.cache_dropped(topic_key, reason)
                if topic_key == self.config["pose_source"] and self._record is not None:
                    record = self._record
                    if record.last_pose_ns is None or stamp > record.last_pose_ns:
                        try:
                            record.poses.put_nowait(frame)
                            record.last_pose_ns = stamp
                        except queue.Full:
                            self.session.metrics.cache_dropped(topic_key, "raw_backpressure_paused")
                            self._overflow_locked("pose_queue_full", stamp)
                if topic_key == self.reference_key:
                    if len(self._pending) >= self.session.app_config.runtime.main_frame_queue_size:
                        self.session.metrics.cache_dropped(topic_key, "raw_backpressure_paused")
                        self._overflow_locked("reference_queue_full", stamp)
                    else:
                        self._pending.append((frame, received, gap, self._generation))
                        self.session.metrics.main_frame_event()
                self.condition.notify_all()
        except Exception as exc:
            self.fail(exc)

    def boundary(self, reason: str = "manual_pause") -> None:
        with self.condition:
            self._close_segment_locked(reason, self._last_root_ns or 0)
            self._clear_locked()
            self.condition.notify_all()

    def _clear_locked(self) -> None:
        self._generation += 1
        self._pending.clear()
        self.cache.clear()
        self._speeds.clear()
        self._last_root_ns = self._last_pose_ns = self._last_speed_ns = None
        self._last_selected_ns = None
        self._minimum_ns = 0

    def _close_segment_locked(self, reason: str, stamp: int) -> None:
        self._last_selected_ns = None
        self._minimum_ns = max(self._minimum_ns, stamp)
        if self._record is not None:
            record, self._record = self._record, None
            record.end_reason, record.end_timestamp_ns = reason, stamp
            record.pose_stop.set()
            self.queue.put(("end", record, None))

    def _overflow_locked(self, reason: str, stamp: int) -> None:
        if self.config["overflow_policy"] == "stop":
            raise RuntimeError("raw " + reason + "; stopping instead of dropping complete groups")
        if not self._draining:
            self._draining = True
            self._close_segment_locked(reason, stamp)
            self._clear_locked()
            self.session.logger.warning("raw %s; pausing until groups, media and poses all drain", reason)
            self.condition.notify_all()

    def _speed(self, stamp: int, received: float):
        # Check stream freshness separately from the historical source-time match.
        # A delayed camera (or slow bag replay) can legitimately need an older
        # status while new status messages are still arriving continuously.
        if not any(abs(received - arrival) <= self._speed_age for _, arrival in self._speeds):
            return None
        eligible = [(frame, arrival) for frame, arrival in self._speeds
                    if 0 <= stamp - frame.meta.source_timestamp_ns <= self._speed_age * 1e9]
        return max(eligible, key=lambda pair: pair[0].meta.source_timestamp_ns, default=(None, None))[0]

    def _skip(self, reason: str) -> None:
        self.session.metrics.sample_finished(NodeResult.SKIP_SAMPLE, reason)

    def _assemble_one(self, reference: Any, received: float, gap: Any, generation: int) -> None:
        stamp = int(reference.meta.source_timestamp_ns)
        # One end-to-end budget per candidate, including time in the root queue.
        # Otherwise startup misses can each wait a full timeout and accumulate
        # an ever older backlog faster than it can be matched.
        deadline = received + self.sync["wait_timeout_ms"] / 1000.0
        with self.condition:
            if generation != self._generation or self._draining:
                return
            if gap:
                self._close_segment_locked(*gap)
            fps = self.config["max_fps"]
            if fps is not None and self._last_selected_ns is not None and stamp - self._last_selected_ns < 1e9 / fps:
                self._skip("raw_fps_limited")
                return
            self.session.metrics.sample_started()
            while generation == self._generation and not self._draining and self.error is None:
                speed = self._speed(stamp, received)
                if speed is not None and (not math.isfinite(speed.speed_mps)
                                           or abs(speed.speed_mps) < self._minimum_speed):
                    self._skip("raw_speed_filtered")
                    self._close_segment_locked("speed_filtered", stamp)
                    return
                snapshot = self.cache.snapshot()
                selected, missing = match_group(snapshot, reference, self.sync, self._minimum_ns)
                if speed is not None and not missing:
                    if self._inflight >= self.config["queue_size"]:
                        if self._stop.is_set():
                            self.condition.wait(0.02)
                            continue
                        self._skip("raw_queue_full")
                        self._overflow_locked("group_queue_full", stamp)
                        return
                    if self._record is None:
                        record = Recording(uuid.uuid4().hex, queue.Queue(maxsize=self._pose_capacity))
                        seed = {int(p.meta.source_timestamp_ns): p for p in snapshot.get(self.config["pose_source"], ())
                                if p.meta.source_timestamp_ns >= stamp - 200_000_000}
                        for timestamp in sorted(seed):
                            record.poses.put_nowait(seed[timestamp])
                            record.last_pose_ns = timestamp
                        self._record = record
                        self._records_pending += 1
                    record = self._record
                    group = Group(record.next_index, selected)
                    record.next_index += 1
                    self._last_selected_ns = stamp
                    self._inflight += 1
                    self.queue.put(("group", record, group))
                    self.condition.notify_all()
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stop.is_set():
                    reason = "speed_stale" if speed is None else "sync_timeout"
                    self._skip("raw_" + reason)
                    self.session.logger.warning("raw %s root=%s timestamp_ns=%s missing=%s rules=%s",
                        reason, self.reference_key, stamp, missing, self.sync["rules"])
                    self._close_segment_locked(reason, stamp)
                    return
                self.condition.wait(min(remaining, 0.05))

    def _assemble_loop(self) -> None:
        try:
            while True:
                with self.condition:
                    while not self._pending and not self._stop.is_set():
                        self.condition.wait(0.05)
                    if self.error is not None or (self._stop.is_set() and not self._pending):
                        break
                    event = self._pending.popleft()
                self._assemble_one(*event)
        except Exception as exc:
            self.fail(exc)
        finally:
            with self.condition:
                self._close_segment_locked("failed" if self.error else "stop", self._last_root_ns or 0)
                self.assembler_done.set()
                self.condition.notify_all()

    def _writer_loop(self) -> None:
        files = None
        try:
            while not self.assembler_done.is_set() or not self.queue.empty():
                try:
                    kind, record, group = self.queue.get(timeout=0.05)
                except queue.Empty:
                    with self.condition:
                        self._recover_locked()
                    continue
                try:
                    if kind == "group":
                        if self.error is None:
                            if files is None:
                                files = RecordingFiles(self, record)
                            files.write_group(group)
                    elif files is not None:
                        try:
                            files.close()
                        finally:
                            files = None
                except Exception as exc:
                    if kind == "group":
                        self.session.metrics.sample_finished(NodeResult.FAIL_SAMPLE, "raw_group_write_failed")
                    self.fail(exc)
                finally:
                    with self.condition:
                        if kind == "group":
                            self._inflight -= 1
                        else:
                            self._records_pending -= 1
                        self._recover_locked()
                        self.condition.notify_all()
        finally:
            if files is not None:
                try:
                    files.close()
                except Exception as exc:
                    self.fail(exc)
            self.media_pool.shutdown(wait=True)

    def _recover_locked(self) -> None:
        if self._draining and not self._inflight and not self._records_pending:
            self._clear_locked()
            if not self._stop.is_set() and self.error is None:
                self._draining = False
                self.session.logger.info("raw backlog drained; waiting for fresh speed and a complete group")

    def fail(self, exc: Exception) -> None:
        first = False
        with self.condition:
            if self.error is None:
                self.error = exc
                first = True
            self._stop.set()
            self.condition.notify_all()
        if first:
            self.session._raw_recording_failed(exc)

    def close(self) -> None:
        deadline = time.monotonic() + self.session.app_config.runtime.stop_timeout_sec
        self._stop.set()
        with self.condition:
            self.condition.notify_all()
        for thread in (self._thread, self._writer):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                self.fail(RuntimeError("raw writer did not drain within stop_timeout_sec; recording incomplete"))
        if self.error is not None:
            raise RuntimeError(str(self.error))
