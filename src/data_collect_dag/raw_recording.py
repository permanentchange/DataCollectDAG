"""Bounded source-time group assembly, ordered media commits and independent poses."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import queue
import threading
import time
from typing import Any, Dict, Optional, Sequence, Set
import uuid

import numpy as np

from data_collect_dag.io_utils import write_json
from data_collect_dag.control import ControlCommand
from data_collect_dag.input_recovery import InputClocks, expired_windows, lagging_inputs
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


@dataclass
class InputRecovery:
    request_id: str
    topics: Set[str]
    diagnostics: Dict[str, Any]
    next_attempt: float
    in_progress: bool = False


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
        self._clocks = InputClocks()
        self._input_recovery: Optional[InputRecovery] = None
        self._lag_since: Optional[float] = None
        self._last_admitted = time.monotonic()
        self._last_input_attempt = -float("inf")
        self._recovery_attempts = 0
        self._input_alarm: Optional[str] = None
        self._pose_capacity = session.app_config.cache_policies[self.config["pose_source"]].max_frames
        self._speed_enabled = self.config["speed_source"] is not None
        speed_capacity = (session.app_config.cache_policies[self.config["speed_source"]].max_frames
                          if self._speed_enabled else 0)
        self._speeds = deque(maxlen=speed_capacity)
        self._minimum_speed = float(np.float32(self.config["min_abs_speed_mps"]))
        self._speed_age = self.config["speed_max_age_ms"] / 1000.0
        self.media_pool = ThreadPoolExecutor(max_workers=session.app_config.runtime.node_workers,
                                              thread_name_prefix="raw-media")
        self._thread = threading.Thread(target=self._assemble_loop, name="raw-assembler", daemon=True)
        self._writer = threading.Thread(target=self._writer_loop, name="raw-writer", daemon=True)
        self._input_thread = threading.Thread(target=self._input_loop, name="raw-input-monitor", daemon=True)
        try:
            self._writer.start()
            self._thread.start()
            self._input_thread.start()
        except Exception:
            self._stop.set()
            self.assembler_done.set()
            if self._writer.ident is not None:
                self._writer.join(timeout=session.app_config.runtime.stop_timeout_sec)
            if self._thread.ident is not None:
                with self.condition:
                    self.condition.notify_all()
                self._thread.join(timeout=session.app_config.runtime.stop_timeout_sec)
            self.media_pool.shutdown(wait=True)
            raise
        session.logger.info("raw v2 root=%s queue_size=%s complete groups including active write max_fps=%s",
                            self.reference_key, self.config["queue_size"], self.config["max_fps"])

    @property
    def draining(self) -> bool:
        with self.condition:
            return self._draining or self._input_recovery is not None

    def accept(self, topic_key: str, frame: Any) -> None:
        if topic_key not in self.sensors and topic_key not in (self.config["pose_source"], self.config["speed_source"]):
            return
        try:
            with self.condition:
                if self._stop.is_set() or self.error is not None:
                    return
                stamp = int(frame.meta.source_timestamp_ns)
                received = time.monotonic()
                previous_head = self._clocks.heads.get(topic_key)
                previous_stamp = previous_head.timestamp_ns if previous_head else None
                advanced, current = self._clocks.update(topic_key, stamp, received)
                if advanced:
                    self._close_segment_locked("timestamp_reset", previous_stamp or stamp)
                    # Do not forget other channels' last timestamps: their later
                    # rollbacks join this epoch instead of clearing it again.
                    self._clear_locked(reset_clocks=False)
                if self._draining:
                    self.session.metrics.cache_dropped(topic_key, "raw_backpressure_paused")
                    return
                if not current:
                    self.session.metrics.cache_dropped(topic_key, "raw_old_epoch")
                    return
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
                    if self._input_recovery is not None:
                        self.session.metrics.cache_dropped(topic_key, "raw_input_recovering")
                        self.condition.notify_all()
                        return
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
            self._input_recovery = None
            self._close_segment_locked(reason, self._last_root_ns or 0)
            self._clear_locked()
            self.condition.notify_all()

    def _clear_locked(self, reset_clocks: bool = True) -> None:
        self._generation += 1
        self._pending.clear()
        self.cache.clear()
        self._speeds.clear()
        self._last_root_ns = self._last_pose_ns = self._last_speed_ns = None
        self._last_selected_ns = None
        self._minimum_ns = 0
        self._lag_since = None
        if reset_clocks:
            self._clocks = InputClocks()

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
            if generation != self._generation or self._draining or self._input_recovery is not None:
                return
            if gap:
                self._close_segment_locked(*gap)
            fps = self.config["max_fps"]
            if fps is not None and self._last_selected_ns is not None and stamp - self._last_selected_ns < 1e9 / fps:
                self._skip("raw_fps_limited")
                return
            self.session.metrics.sample_started()
            while (generation == self._generation and not self._draining
                   and self._input_recovery is None and self.error is None):
                speed = self._speed(stamp, received)
                speed_ready = not self._speed_enabled or speed is not None
                if speed is not None and (not math.isfinite(speed.speed_mps)
                                           or abs(speed.speed_mps) < self._minimum_speed):
                    self._skip("raw_speed_filtered")
                    self._close_segment_locked("speed_filtered", stamp)
                    return
                snapshot = self.cache.snapshot()
                selected, missing = match_group(snapshot, reference, self.sync, self._minimum_ns)
                now = time.monotonic()
                expired = [key for key in expired_windows(snapshot, selected, self.sync)
                           if key in self._clocks.heads and now-self._clocks.heads[key].received <= self._speed_age]
                history_expired = (speed is None and self._speeds
                                   and min(item.meta.source_timestamp_ns for item, _ in self._speeds) > stamp)
                if self.config["input_recovery"]["enabled"] and (expired or history_expired):
                    self.session.metrics.cache_dropped(self.reference_key, "raw_input_expired")
                    self._skip("raw_input_expired")
                    self._close_segment_locked("input_expired", stamp)
                    return
                if speed_ready and not missing:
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
                    self._last_admitted = time.monotonic()
                    self._lag_since = None
                    self._clear_input_alarm_locked()
                    self.queue.put(("group", record, group))
                    self.condition.notify_all()
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stop.is_set():
                    reason = "speed_stale" if not speed_ready else "sync_timeout"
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
            self._clear_locked(reset_clocks=False)
            if not self._stop.is_set() and self.error is None:
                self._draining = False
                self.session.logger.info("raw backlog drained; waiting for fresh inputs and a complete group")

    def _clear_input_alarm_locked(self) -> None:
        if self._input_alarm is not None:
            self.session.status_manager.clear_last_error_if(self._input_alarm)
            self._input_alarm = None
            with self.session._warnings_lock:
                self.session._warnings[:] = [w for w in self.session._warnings if not w.startswith("input_recovery:")]
            self.session.logger.info("input recovery resolved; complete groups are being accepted")

    def _input_loop(self) -> None:
        try:
            while not self._stop.wait(0.05):
                command = None
                with self.condition:
                    if (self.error is not None or self._draining or self.session._paused
                            or self.session._completion_requested or not self.config["input_recovery"]["enabled"]):
                        continue
                    now = time.monotonic()
                    settings = self.config["input_recovery"]
                    if self._input_recovery is None:
                        topics, details = lagging_inputs(self._clocks, self.cache.snapshot(), self.sync,
                            self.config["speed_source"], self.config["pose_source"],
                            self.config["speed_max_age_ms"], now)
                        # Intentional low-speed filtering is not an input fault.
                        if self._speeds:
                            latest = self._speeds[-1][0].speed_mps
                            if not math.isfinite(latest) or abs(latest) < self._minimum_speed:
                                topics = set()
                        if not topics:
                            self._lag_since = None
                            continue
                        if self._lag_since is None:
                            self._lag_since = now
                        if min(now-self._lag_since, now-self._last_admitted) < settings["confirm_ms"]/1000.0:
                            continue
                        self._close_segment_locked("input_lag", self._last_root_ns or 0)
                        self._generation += 1
                        self._pending.clear()
                        self._input_recovery = InputRecovery(uuid.uuid4().hex, topics, details,
                            max(now, self._last_input_attempt+settings["retry_interval_ms"]/1000.0))
                        self.condition.notify_all()
                    recovery = self._input_recovery
                    if (not recovery.in_progress and not self._inflight and not self._records_pending
                            and now >= recovery.next_attempt):
                        recovery.in_progress = True
                        self._last_input_attempt = now
                        self._recovery_attempts += 1
                        command = ControlCommand(kind="recover_inputs", session_id=self.session.session_id,
                            params={"request_id": recovery.request_id, "topic_keys": sorted(recovery.topics)})
                        alarm = "input_recovery: topics={} attempt={} reason={}".format(
                            ",".join(sorted(recovery.topics)), self._recovery_attempts, recovery.diagnostics.get("reason"))
                        self._input_alarm = alarm
                        self.session.metrics.warning()
                        self.session.status_manager.update_metrics(self.session.metrics.metrics)
                        self.session.status_manager.set_last_error(alarm)
                        with self.session._warnings_lock:
                            self.session._warnings[:] = [w for w in self.session._warnings if not w.startswith("input_recovery:")] + [alarm]
                        self.session.logger.warning("%s diagnostics=%s", alarm, recovery.diagnostics)
                if command is not None:
                    self.session._command_callback(command)
        except Exception as exc:
            self.fail(exc)

    def input_recovery_ready(self, request_id: str) -> bool:
        with self.condition:
            return (not self._stop.is_set() and self.error is None and self._input_recovery is not None
                    and self._input_recovery.request_id == request_id and self._input_recovery.in_progress
                    and not self._inflight and not self._records_pending)

    def inputs_reconnecting(self, request_id: str, keys: Sequence[str]) -> None:
        with self.condition:
            if not self.input_recovery_ready(request_id):
                return
            self._clocks.reconnect(keys)
            self.cache.clear_keys(keys)
            if self.config["speed_source"] in keys:
                self._speeds.clear()
            if self.reference_key in keys:
                self._last_root_ns = None
            self._minimum_ns = 0
            self._last_selected_ns = None

    def inputs_recovered(self, request_id: str, error: Optional[str] = None) -> None:
        with self.condition:
            if not self.input_recovery_ready(request_id):
                return
            recovery = self._input_recovery
            if error is not None:
                recovery.in_progress = False
                recovery.next_attempt = time.monotonic()+self.config["input_recovery"]["retry_interval_ms"]/1000.0
                self.session.logger.warning("input recovery failed; continuing retries: %s", error)
            else:
                self._input_recovery = None
                self._lag_since = None
                self.session.logger.info("input subscriptions rebuilt; waiting for a complete group")
            self.condition.notify_all()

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
        for thread in (self._thread, self._writer, self._input_thread):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                self.fail(RuntimeError("raw writer did not drain within stop_timeout_sec; recording incomplete"))
        if self.error is not None:
            raise RuntimeError(str(self.error))
