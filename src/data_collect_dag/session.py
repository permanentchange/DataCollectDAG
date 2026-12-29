from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from data_collect_dag.cache import SessionInputCache
from data_collect_dag.control import ControlCommand
from data_collect_dag.input_recovery import InputClocks
from data_collect_dag.workers import WorkerPool
from data_collect_dag.dag import DagExecutor
from data_collect_dag.io_utils import write_json
from data_collect_dag.logging_utils import BACKGROUND_LOG_FILENAME, attach_session_log_file, configure_logging, detach_handler
from data_collect_dag.metrics import MetricsRecorder
from data_collect_dag.models import (
    AppConfig,
    MainFrameEvent,
    NodeResult,
    PipelineDefinition,
    RecentSessionStatus,
    SessionSummary,
    make_session_id,
    utc_now_iso,
)
from data_collect_dag.node_registry import load_node_type
from data_collect_dag.ros_adapter import RosAdapter, TopicPrecheckCancelled
from data_collect_dag.sample_context import SampleContext
from data_collect_dag.status import StatusManager
from data_collect_dag.storage import StorageError, StorageTracker, check_disk_free
from data_collect_dag.summary import SummaryWriter


STORAGE_RECONCILE_INTERVAL_SEC = 30.0
STORAGE_LOG_INTERVAL_SEC = 1.0
STORAGE_STATUS_INTERVAL_SEC = 1.0
STORAGE_MONITOR_STOP_GRACE_SEC = 0.25


class SessionRuntime:
    def __init__(
        self,
        app_config: AppConfig,
        pipeline: PipelineDefinition,
        calibration: Dict[str, Any],
        ros_adapter: RosAdapter,
        status_manager: StatusManager,
        command_callback: Callable[[ControlCommand], None],
    ) -> None:
        self.app_config = app_config
        self.pipeline = pipeline
        self.runtime = pipeline.runtime or app_config.runtime
        self.calibration = calibration
        self.ros_adapter = ros_adapter
        self.status_manager = status_manager
        self._command_callback = command_callback
        self.session_id = make_session_id()
        self.session_root = app_config.output_root_dir / self.session_id
        self.cache = SessionInputCache(app_config.cache_policies)
        self.metrics = MetricsRecorder(self.session_root / ".save_outputs.jsonl")
        self.summary_writer = SummaryWriter()
        self.cancel_event = threading.Event()
        self._startup_cancel_event = threading.Event()
        self._startup_cancel_reason: Optional[str] = None
        self.main_frame_queue: "queue.Queue[MainFrameEvent]" = queue.Queue(maxsize=self.runtime.main_frame_queue_size)
        self._workers = []
        self._nodes = {}
        self.recording = None
        self._sources = set(pipeline.topics) if pipeline.continuity is not None else None
        self._clocks = InputClocks()
        self._next_sequence = self._next_commit = 0
        self._last_arrival = {}
        self._bound_at = 0.0
        self._recovery_thread = None
        self._recovery_keys = ()
        self._recovery_due = 0.0
        self._dag = None
        self._node_pool = None
        self._warnings = []
        self._warnings_lock = threading.Lock()
        self._fps_gate_lock = threading.Lock()
        self._fps_gate_last_timestamp_ns: Dict[str, int] = {}
        self._last_error = None
        self._sample_records = self.session_root / ".saved_samples.jsonl"
        self._sample_records_lock = threading.Lock()
        self._start_time = utc_now_iso()
        self._end_status = RecentSessionStatus.STOPPED
        self._end_reason = "external_stop"
        self._active = False
        self._paused = False
        self._accepting_frames = False
        self._completion_requested = False
        self._active_elapsed_sec = 0.0
        self._run_started_monotonic = None
        self._state_lock = threading.RLock()
        self._state_condition = threading.Condition(self._state_lock)
        self._duration_thread = None
        self._log_handler = None
        self._storage_stop = threading.Event()
        self._storage_thread = None
        self._storage_status_lock = threading.Lock()
        self._storage_status_published_at = 0.0
        self._inflight_samples = 0
        self._storage_failure: Optional[StorageError] = None
        self._storage_completion_sent = False
        self.storage_tracker = (
            StorageTracker(
                app_config.output_root_dir, app_config.disk_storage_limit_gb, self._check_storage,
                on_timing=self._record_storage_timing,
            )
            if app_config.disk_storage_limit_gb else None
        )
        self.logger = logging.getLogger("data_collect_dag.session")

    def cancel_startup(self, reason: str) -> None:
        """Request cooperative cancellation while this session is being initialized."""
        if self._startup_cancel_reason is None:
            self._startup_cancel_reason = reason
        self._startup_cancel_event.set()
        self.ros_adapter.cancel_topic_waits(reason)

    def _raise_if_startup_cancelled(self) -> None:
        if self._startup_cancel_event.is_set():
            raise TopicPrecheckCancelled(self._startup_cancel_reason or "external_shutdown")

    def _run_startup_stage(self, name: str, operation: Callable[[], Any]) -> Any:
        started = time.monotonic()
        self.logger.info(
            "session startup stage=%s state=started session_id=%s pipeline=%s",
            name, self.session_id, self.pipeline.name,
        )
        try:
            result = operation()
        except TopicPrecheckCancelled as exc:
            elapsed = time.monotonic() - started
            self.metrics.duration("startup/" + name, elapsed)
            self.logger.info(
                "session startup stage=%s state=cancelled elapsed_sec=%.3f session_id=%s reason=%s",
                name, elapsed, self.session_id, exc.reason,
            )
            raise
        except Exception:
            elapsed = time.monotonic() - started
            self.metrics.duration("startup/" + name, elapsed)
            self.logger.exception(
                "session startup stage=%s state=failed elapsed_sec=%.3f session_id=%s",
                name, elapsed, self.session_id,
            )
            raise
        elapsed = time.monotonic() - started
        self.metrics.duration("startup/" + name, elapsed)
        self.logger.info(
            "session startup stage=%s state=completed elapsed_sec=%.3f session_id=%s",
            name, elapsed, self.session_id,
        )
        return result

    def _reconcile_storage_for_startup(self) -> None:
        completed = self.storage_tracker.reconcile(cancel_event=self._startup_cancel_event)
        if not completed:
            self._raise_if_startup_cancelled()
            # A failed scan records its I/O error in StorageTracker; check() raises
            # that error rather than allowing startup with an incomplete capacity view.
            self.storage_tracker.check()
            raise RuntimeError("storage reconciliation did not complete")
        self._raise_if_startup_cancelled()

    def _start_sample_workers(self) -> None:
        effective_workers = self.runtime.sample_workers
        self._workers = []
        for worker_idx in range(effective_workers):
            self._raise_if_startup_cancelled()
            worker = threading.Thread(
                target=self._sample_loop,
                name=f"sample-worker-{self.session_id}-{worker_idx}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)

    def _start_monitor_threads(self) -> None:
        self._raise_if_startup_cancelled()
        if self.recording is not None and self.pipeline.continuity.recover_after_sec:
            self._recovery_thread = threading.Thread(
                target=self._monitor_inputs, name="input-monitor", daemon=True,
            )
            self._recovery_thread.start()
        if self.pipeline.stop_conditions and self.pipeline.stop_conditions.max_duration_sec is not None:
            self._duration_thread = threading.Thread(
                target=self._duration_monitor_loop,
                name=f"duration-monitor-{self.session_id}",
                daemon=True,
            )
            self._duration_thread.start()
        if self.storage_tracker is not None:
            self._storage_thread = threading.Thread(
                target=self._storage_monitor_loop, name=f"storage-monitor-{self.session_id}", daemon=True,
            )
            self._storage_thread.start()

    def start(self) -> None:
        configure_logging("DEBUG" if self.runtime.debug else None)
        self.logger.info(
            "session startup state=started session_id=%s pipeline=%s",
            self.session_id, self.pipeline.name,
        )
        try:
            self._raise_if_startup_cancelled()
            self._publish_storage()
            if self.storage_tracker is not None:
                self._run_startup_stage("storage_reconcile", self._reconcile_storage_for_startup)
                self._run_startup_stage("storage_limit_check", self.storage_tracker.check)
            self._run_startup_stage(
                "disk_free_check",
                lambda: check_disk_free(self.app_config.output_root_dir, self.app_config.disk_storage_need_gb),
            )
            self._raise_if_startup_cancelled()
            self._publish_storage()
            self._run_startup_stage(
                "session_directory_create",
                lambda: self.session_root.mkdir(parents=True, exist_ok=False),
            )
        except TopicPrecheckCancelled as exc:
            self.logger.info(
                "session startup cancelled before session directory session_id=%s reason=%s",
                self.session_id, exc.reason,
            )
            self.status_manager.set_last_error(None)
            self.status_manager.set_idle(
                RecentSessionStatus.STOPPED, session_id=self.session_id, pipeline_name=self.pipeline.name,
            )
            raise
        except Exception as exc:
            self._last_error = str(exc)
            self.logger.exception("session admission or directory creation failed session_id=%s", self.session_id)
            self.status_manager.set_last_error(self._last_error)
            self.status_manager.set_idle(RecentSessionStatus.FAILED, session_id=self.session_id,
                                         pipeline_name=self.pipeline.name)
            raise
        try:
            self._raise_if_startup_cancelled()
            self._log_handler = self._run_startup_stage(
                "session_log_attach", lambda: attach_session_log_file(self.session_root / "debug.log"),
            )
            self._run_startup_stage("topic_precheck", self._precheck_topics)
            self._raise_if_startup_cancelled()
            self._run_startup_stage("nodes_setup", self._build_nodes)
            self._raise_if_startup_cancelled()
            self._active = True
            self._accepting_frames = True
            self._run_started_monotonic = time.monotonic()
            self.status_manager.set_running(self.session_id, self.pipeline.name, self._start_time,
                                            session_root=self.session_root)
            self._run_startup_stage("session_bind", lambda: self.ros_adapter.bind_session(self))
            self._raise_if_startup_cancelled()
            self._bound_at = time.monotonic()
            self._log_risky_runtime_configuration()
            self.logger.info(
                "session started session_id=%s pipeline=%s debug=%s sample_workers=%s node_workers=%s queue_size=%s delay_ms=%s",
                self.session_id,
                self.pipeline.name,
                self.runtime.debug,
                self.runtime.sample_workers,
                self.runtime.node_workers,
                self.runtime.main_frame_queue_size,
                self.runtime.main_frame_delay_ms,
            )
            self._run_startup_stage("sample_workers_start", self._start_sample_workers)
            self._run_startup_stage("monitor_threads_start", self._start_monitor_threads)
            self._raise_if_startup_cancelled()
            self.logger.info(
                "session startup state=completed session_id=%s pipeline=%s",
                self.session_id, self.pipeline.name,
            )
        except Exception as exc:
            cancelled = isinstance(exc, TopicPrecheckCancelled)
            if cancelled:
                self.logger.info("session startup cancelled session_id=%s reason=%s", self.session_id, exc.reason)
            else:
                self.logger.exception("session start failed session_id=%s", self.session_id)
            cleanup_errors: List[str] = []
            with self._state_condition:
                self._active = False
                self._accepting_frames = False
                self._paused = False
                self._completion_requested = True
                self._run_started_monotonic = None
                self._state_condition.notify_all()
            self._release_runtime_resources(cleanup_errors)
            if self._log_handler is not None:
                log_handler = self._log_handler
                self._run_cleanup_step(cleanup_errors, "detach_log_handler", lambda: detach_handler(log_handler))
                self._log_handler = None
            self._last_error = "; ".join(cleanup_errors) if cancelled else "; ".join([str(exc)] + cleanup_errors)
            self._last_error = self._last_error or None
            end_status = RecentSessionStatus.STOPPED if cancelled and not cleanup_errors else RecentSessionStatus.FAILED
            end_reason = exc.reason if cancelled else "setup_failed"
            summary = self._build_summary(end_status, end_reason)
            try:
                self.summary_writer.write(self.session_root / "session_summary.json", summary)
            except Exception as summary_exc:
                self.logger.exception("failed to write failed-session summary session_id=%s", self.session_id)
                cleanup_errors.append(f"write_session_summary: {summary_exc}")
                self._last_error = "; ".join(cleanup_errors) if cancelled else "; ".join([str(exc)] + cleanup_errors)
                end_status = RecentSessionStatus.FAILED
            self._refresh_storage_metadata()
            self.status_manager.set_last_error(self._last_error)
            self.status_manager.set_idle(end_status, session_id=self.session_id,
                                         pipeline_name=self.pipeline.name, session_root=self.session_root)
            if cleanup_errors:
                raise RuntimeError(self._last_error) from exc
            raise

    def _precheck_topics(self) -> None:
        if not self.pipeline.topics:
            return
        missing_topics = self.ros_adapter.wait_for_topic_messages(
            self.pipeline.topics,
            self.pipeline.time_delay_ms,
        )
        if missing_topics:
            missing = ", ".join(sorted(missing_topics))
            raise RuntimeError(
                f"topic precheck timed out after {self.pipeline.time_delay_ms} ms; missing topics: {missing}"
            )

    def stop(self, *, reason: str = "external_stop", status: RecentSessionStatus = RecentSessionStatus.STOPPED) -> None:
        self.logger.info("stopping session session_id=%s reason=%s status=%s", self.session_id, reason, status.value)
        self._end_reason = reason
        self._end_status = status
        cleanup_errors: List[str] = []
        with self._state_condition:
            self._accepting_frames = False
            self._paused = False
            self._completion_requested = True
            self._active = False
            if self._run_started_monotonic is not None:
                self._active_elapsed_sec += max(0.0, time.monotonic() - self._run_started_monotonic)
                self._run_started_monotonic = None
            self._state_condition.notify_all()
        self._release_runtime_resources(cleanup_errors)
        self._run_cleanup_step(cleanup_errors, "write_saved_samples", self._write_sample_records)
        if self._log_handler is not None:
            log_handler = self._log_handler
            self._run_cleanup_step(cleanup_errors, "detach_log_handler", lambda: detach_handler(log_handler))
            self._log_handler = None
        if cleanup_errors:
            self._end_status = RecentSessionStatus.FAILED
            self._end_reason = f"{reason}_failed"
            self._last_error = "; ".join(cleanup_errors)
        summary = self._build_summary(self._end_status, self._end_reason)
        try:
            self.summary_writer.write(self.session_root / "session_summary.json", summary)
        except Exception as exc:
            self.logger.exception("failed to write session summary session_id=%s", self.session_id)
            cleanup_errors.append(f"write_session_summary: {exc}")
            self._end_status = RecentSessionStatus.FAILED
            self._end_reason = f"{reason}_failed"
            self._last_error = "; ".join(cleanup_errors)
        self.status_manager.update_metrics(self.metrics.metrics)
        self._refresh_storage_metadata()
        if self._last_error is not None:
            self.status_manager.set_last_error(self._last_error)
        self.status_manager.set_idle(self._end_status, session_id=self.session_id,
                                     pipeline_name=self.pipeline.name, session_root=self.session_root)
        self.logger.info(
            "session stopped session_id=%s samples_started=%s samples_saved=%s samples_skipped=%s samples_failed=%s",
            self.session_id,
            self.metrics.metrics.samples_started,
            self.metrics.metrics.samples_saved,
            self.metrics.metrics.samples_skipped,
            self.metrics.metrics.samples_failed,
        )
        if cleanup_errors:
            raise RuntimeError(self._last_error)

    def _release_runtime_resources(self, cleanup_errors: List[str]) -> None:
        started = time.monotonic()
        deadline = started + self.runtime.stop_timeout_sec
        with self._state_condition:
            if self.recording is None:
                self.cancel_event.set()
            self._state_condition.notify_all()
        self._run_cleanup_step(cleanup_errors, "unbind_session", lambda: self.ros_adapter.unbind_session(self))
        self._run_cleanup_step(cleanup_errors, "storage_monitor_shutdown", lambda: self._stop_storage_monitor(deadline))
        for worker in self._workers:
            remaining = max(0, deadline - time.monotonic())
            if worker.ident is not None:
                worker.join(remaining)
        running = any(worker.is_alive() for worker in self._workers)
        if running:
            cleanup_errors.append("sample workers did not drain within stop_timeout_sec")
        with self._state_condition:
            self.cancel_event.set()
            if running:
                self.reset_inputs("stop_timeout")
            self._state_condition.notify_all()
        if self.recording is not None:
            self._run_cleanup_step(cleanup_errors, "recording_close",
                                   lambda: self.recording.close(self._end_reason, deadline))
        for thread in (self._duration_thread, self._recovery_thread):
            if thread is not None and thread.ident is not None:
                thread.join(max(0, deadline - time.monotonic()))
        if not running:
            for node_id, node in reversed(list(self._nodes.items())):
                self._run_cleanup_step(cleanup_errors, f"node_teardown[{node_id}]", node.teardown)
        if self._node_pool is not None:
            self._node_pool.shutdown(wait=False, cancel_futures=running)
        self.metrics.duration("stop_drain", time.monotonic() - started)

    def _build_summary(self, status: RecentSessionStatus, reason: str) -> SessionSummary:
        return SessionSummary(
            session_id=self.session_id,
            pipeline_name=self.pipeline.name,
            start_time=self._start_time,
            end_time=utc_now_iso(),
            end_status=status.value,
            end_reason=reason,
            config_path=str(self.app_config.config_path),
            session_root=str(self.session_root),
            pipeline_params={},
            metrics=self.metrics.report(),
            save_outputs=list(self.metrics.metrics.save_outputs),
            last_error=self._last_error,
            warnings=list(self._warnings),
            save_outputs_log=self.metrics.save_outputs_log,
        )

    def _run_cleanup_step(self, errors: List[str], stage: str, operation: Callable[[], None]) -> None:
        try:
            operation()
        except Exception as exc:
            self.logger.exception("session cleanup failed session_id=%s stage=%s", self.session_id, stage)
            errors.append(f"{stage}: {exc}")

    def wants_frame(self, topic_key: str) -> bool:
        return self._accepting_frames and (self._sources is None or topic_key in self._sources)

    def accept_frame(self, topic_key: str, frame: Any) -> None:
        if not self.wants_frame(topic_key):
            return
        now = time.monotonic()
        with self._state_condition:
            if not self.wants_frame(topic_key):
                return
            self.metrics.received_message(topic_key, now)
            if self.recording is not None:
                stamp = frame.meta.source_timestamp_ns
                previous = self._clocks.heads.get(topic_key)
                if previous and previous.timestamp_ns is not None:
                    delta = stamp - previous.timestamp_ns
                    gap_ms = self.pipeline.continuity.max_gap_ms
                    if -gap_ms * 1e6 <= delta <= 0:
                        self.metrics.cache_dropped(topic_key, "duplicate_or_reordered")
                        return
                    limit = self.recording.pose_gap_ns if topic_key == self.recording.pose_source else gap_ms * 1e6
                    if delta > limit:
                        self.metrics.count(f"source_gap/{topic_key}")
                advanced, current = self._clocks.update(topic_key, stamp, now)
                self._last_arrival[topic_key] = now
                if advanced:
                    self.recording.boundary("timestamp_reset", reset_clock=True)
                    self.reset_inputs("timestamp_reset")
                if not current or self.recording.draining or self._recovery_keys:
                    self.metrics.cache_dropped(topic_key, "old_epoch" if not current else "admission_paused")
                    return
            for reason in self.cache.append(topic_key, frame, int(now * 1e9)):
                self.metrics.cache_dropped(topic_key, reason)
            if topic_key == self.pipeline.main_source:
                if (self.recording is not None
                        and not self.recording.prepare_gate(frame.meta.source_timestamp_ns, now)):
                    self.metrics.count("recording_gate_wait_main_frames")
                    return
                event = MainFrameEvent(frame, now + max(0, self.runtime.main_frame_delay_ms / 1000),
                                       now, self.cache.generation, self._next_sequence)
                if self.recording is not None:
                    try:
                        self.main_frame_queue.put_nowait(event)
                    except queue.Full:
                        self.metrics.main_frame_event_dropped("main_frame_queue_full")
                        self.recording.backpressure("main_frame_queue_full")
                        return
                    self._next_sequence += 1
                    self.metrics.main_frame_event()
                else:
                    self._enqueue_main_frame_event(event)
                self.metrics.queue_size("main_frames", self.main_frame_queue.qsize())
                self._state_condition.notify_all()

    def reset_inputs(self, reason: str) -> None:
        if self.recording is not None:
            self.recording.close_gate()
        self.cache.clear()
        self._next_commit = self._next_sequence
        while True:
            try:
                self.main_frame_queue.get_nowait()
            except queue.Empty:
                break
            self.metrics.main_frame_event_dropped(reason)
        self.metrics.queue_size("main_frames", 0)
        self._state_condition.notify_all()

    def _monitor_inputs(self) -> None:
        config = self.pipeline.continuity
        while not self.cancel_event.wait(0.25):
            with self._state_condition:
                now = time.monotonic()
                if (not self._accepting_frames or self.recording.draining or self._recovery_keys
                        or now < self._recovery_due or now - self._bound_at < config.recover_after_sec):
                    continue
                stale = tuple(key for key in self._sources
                              if now - self._last_arrival.get(key, self._bound_at) >= config.recover_after_sec)
                if stale and len(stale) == len(self._sources):
                    self.recording.boundary("all_inputs_silent")
                    if self.recording.gate_enabled and self.recording.gate_open:
                        self.reset_inputs("all_inputs_silent")
                    continue
                if not stale:
                    continue
                self._recovery_keys = stale
                self._recovery_due = now + config.recovery_interval_sec
                self.recording.boundary("input_silent")
                self.reset_inputs("input_silent")
                self.metrics.count("recovery_requested")
            self._command_callback(ControlCommand(kind="recover_inputs", session_id=self.session_id,
                                                  params={"topic_keys": stale}))

    def recovery_ready(self) -> bool:
        with self._state_lock:
            return bool(self._recovery_keys and self._accepting_frames and not self.recording.draining)

    def inputs_recovered(self, error: Optional[str]) -> None:
        with self._state_condition:
            if not error:
                # Keep the previous source clocks to detect a restarted publisher.
                self.metrics.count("recovery_completed")
            else:
                self.metrics.count("recovery_failed")
                self.logger.warning("input recovery failed: %s", error)
            self._recovery_keys = ()
            self._bound_at = time.monotonic()

    def get_fps_gate_last_timestamp_ns(self, gate_id: str) -> Optional[int]:
        with self._fps_gate_lock:
            return self._fps_gate_last_timestamp_ns.get(gate_id)

    def mark_fps_gate_timestamp_ns(self, gate_id: str, timestamp_ns: int) -> None:
        with self._fps_gate_lock:
            previous = self._fps_gate_last_timestamp_ns.get(gate_id)
            if previous is None or timestamp_ns > previous:
                self._fps_gate_last_timestamp_ns[gate_id] = timestamp_ns

    def _sample_loop(self) -> None:
        while not self.cancel_event.is_set():
            with self._state_condition:
                self._state_condition.wait_for(
                    lambda: not self._active or not self.main_frame_queue.empty() or self.cancel_event.is_set())
                if self.cancel_event.is_set() or self.main_frame_queue.empty():
                    return
                event = self.main_frame_queue.get_nowait()
                self.metrics.queue_size("main_frames", self.main_frame_queue.qsize())
            remaining = event.ready_at_monotonic - time.monotonic()
            if remaining > 0 and self.cancel_event.wait(timeout=remaining):
                return
            if self.recording is None and not self._wait_until_sample_can_run():
                return
            self._check_storage()
            with self._state_condition:
                if self.recording is None and self._completion_requested:
                    return
                if self.recording is not None and event.generation != self.cache.generation:
                    self.metrics.main_frame_event_dropped("input_boundary")
                    continue
                self._inflight_samples += 1
            try:
                self._process_sample(event)
            except Exception as exc:
                self.logger.exception("sample processing failed")
                self.runtime_failed(exc, "sample_processing_failed")
                if self.recording is not None:
                    with self._state_condition:
                        self.reset_inputs("sample_processing_failed")
            finally:
                self._check_storage()
                with self._state_condition:
                    self._inflight_samples -= 1
                    self._finish_storage_stop_locked()

    def _process_sample(self, event: MainFrameEvent) -> None:
        self.metrics.sample_started()
        stamp = event.main_frame.meta.source_timestamp_ns
        sample = SampleContext(sample_id=str(stamp), cancel_event=threading.Event())
        sample.put("main_frame", event.main_frame, "main_source")
        sample.metadata.update(received_monotonic=event.received_monotonic, input_generation=event.generation)
        started = time.monotonic()
        if event.received_monotonic:
            self.metrics.duration("dag_queue_wait", started - event.received_monotonic)
        outcome = self._dag.run_sample(sample)
        self.metrics.duration("dag", time.monotonic() - started)
        self.metrics.record_node_performance(sample.metadata.get("node_performance_ms", {}))
        self._record_sample_warnings(sample)
        if self.recording is not None:
            self._finish_ordered(event, sample, outcome)
        if sample.metadata.get("save_result", {}).get("saved"):
            self._append_sample_record(sample)
            self.media_saved()
        self.metrics.sample_finished(outcome.status, outcome.reason)
        if outcome.status in {NodeResult.FAIL_SESSION, NodeResult.CANCEL_SESSION}:
            self._request_completion(outcome.reason, RecentSessionStatus.FAILED if outcome.status == NodeResult.FAIL_SESSION
                                     else RecentSessionStatus.STOPPED)
        self.status_manager.update_metrics(self.metrics.metrics)

    def _finish_ordered(self, event, sample, outcome) -> None:
        started = time.monotonic()
        with self._state_condition:
            self._state_condition.wait_for(
                lambda: event.sequence == self._next_commit or event.generation != self.cache.generation
                or self.cancel_event.is_set())
            self.metrics.duration("ordered_commit_wait", time.monotonic() - started)
            if event.generation != self.cache.generation or self.cancel_event.is_set():
                self.metrics.count("dag_results_discarded")
                return
            self._next_commit += 1
            batch = sample.metadata.get("media_batch")
            if outcome.status == NodeResult.OK and batch is not None:
                self.metrics.count("groups_matched")
                reason = self.recording.admit(event.main_frame.meta.source_timestamp_ns, batch)
                if reason:
                    self.metrics.sample_finished(NodeResult.SKIP_SAMPLE, reason)
            else:
                for key, detail in sample.metadata.get("missing_inputs", {}).items():
                    self.metrics.count(f"sync_miss/{key}/{detail}")
                reason = outcome.reason or "missing_media_batch"
                if outcome.status == NodeResult.SKIP_SAMPLE and reason == "pose_gap":
                    # A pose gap invalidates this media group and ends only the
                    # current Recording. Keep the input cache, gate and generation
                    # so later complete groups can resume without a full warmup.
                    self.recording.boundary("pose_gap")
                elif reason != "recording_gate_closed":
                    if self.recording.gate_enabled and outcome.status not in {
                        NodeResult.FAIL_SESSION, NodeResult.CANCEL_SESSION,
                    }:
                        # Other ordered failures close the cycle. Clearing the
                        # generation discards later in-flight work, not admitted
                        # saves. Reopen only after drain and fresh input warmup.
                        self.recording.backpressure(reason)
                    else:
                        self.recording.boundary(reason)
            self._state_condition.notify_all()

    def media_saved(self) -> None:
        self.metrics.sample_saved()
        self._check_saved_sample_limit()
        self.status_manager.update_metrics(self.metrics.metrics)

    def _record_storage_timing(self, name: str, elapsed: float) -> None:
        # A detached, cancelled monitor may return from a blocking filesystem call
        # after the session summary has been written. Do not mutate final metrics.
        if not self._storage_stop.is_set():
            self.metrics.duration(name, elapsed)

    def _publish_storage(self, *, force: bool = True) -> None:
        now = time.monotonic()
        with self._storage_status_lock:
            if not force and now - self._storage_status_published_at < STORAGE_STATUS_INTERVAL_SEC:
                return
            self._storage_status_published_at = now
            size_bytes = self.storage_tracker.size_bytes if self.storage_tracker is not None else None
            self.status_manager.update_storage(
                size_bytes, self.app_config.disk_storage_limit_gb, self.app_config.disk_storage_need_gb,
            )

    def _refresh_storage_metadata(self) -> None:
        if self.storage_tracker is not None:
            for name in ("debug.log", "saved_samples.json", "session_summary.json",
                         ".saved_samples.jsonl", ".save_outputs.jsonl"):
                self.storage_tracker.refresh(self.session_root / name)
            self.storage_tracker.refresh(self.app_config.output_root_dir / BACKGROUND_LOG_FILENAME)
        self._publish_storage()

    def _check_storage(self) -> None:
        if self.storage_tracker is None or self._storage_stop.is_set():
            return
        try:
            self.storage_tracker.check()
        except StorageError as exc:
            self._publish_storage(force=True)
            with self._state_condition:
                if not self._active or self.cancel_event.is_set() or self._storage_failure is not None:
                    return
                self._storage_failure = exc
                self._last_error = str(exc)
                self.status_manager.set_last_error(self._last_error)
                self._completion_requested = True
                self._accepting_frames = False
                self._state_condition.notify_all()
                self._finish_storage_stop_locked()
            return
        # Capacity is checked on every completed write, while the relatively
        # expensive status publication is rate-limited independently.
        self._publish_storage(force=False)

    def _finish_storage_stop_locked(self) -> None:
        if self._storage_failure is None or self._inflight_samples or self._storage_completion_sent or self.cancel_event.is_set():
            return
        self._storage_completion_sent = True
        self._command_callback(ControlCommand(
            kind="complete", session_id=self.session_id, reason=self._storage_failure.reason,
            end_status=RecentSessionStatus.FAILED.value,
        ))

    def _storage_monitor_loop(self) -> None:
        next_scan = time.monotonic() + STORAGE_RECONCILE_INTERVAL_SEC
        while not self._storage_stop.is_set():
            self.storage_tracker.refresh(self.session_root / "debug.log")
            if self._storage_stop.is_set():
                break
            self.storage_tracker.refresh(self.app_config.output_root_dir / BACKGROUND_LOG_FILENAME)
            if self._storage_stop.is_set():
                break
            if time.monotonic() >= next_scan:
                if not self.storage_tracker.reconcile(cancel_event=self._storage_stop):
                    break
                next_scan = time.monotonic() + STORAGE_RECONCILE_INTERVAL_SEC
            if self._storage_stop.wait(STORAGE_LOG_INTERVAL_SEC):
                break

    def _stop_storage_monitor(self, deadline: float) -> None:
        self._storage_stop.set()
        thread = self._storage_thread
        if thread is None:
            return
        if thread.is_alive():
            # Reconciliation checks this event between directory entries. Do not
            # let a slow filesystem metadata call hold session shutdown hostage.
            grace = min(STORAGE_MONITOR_STOP_GRACE_SEC, max(0.0, deadline - time.monotonic()))
            thread.join(grace)
            if thread.is_alive():
                self.logger.warning(
                    "storage monitor did not exit within %.3fs after cancellation; detaching monitor thread",
                    grace,
                )
        self._storage_thread = None

    def pause(self) -> None:
        with self._state_condition:
            if not self._active or self.cancel_event.is_set() or self._paused or self._completion_requested:
                return
            self._paused = True
            self._accepting_frames = False
            if self.recording is not None:
                self.recording.boundary("manual_pause")
                self.reset_inputs("manual_pause")
                self._recovery_keys = ()
            if self._run_started_monotonic is not None:
                self._active_elapsed_sec += max(0.0, time.monotonic() - self._run_started_monotonic)
                self._run_started_monotonic = None
            self._state_condition.notify_all()
        self.status_manager.set_paused()
        self.logger.info("session paused session_id=%s", self.session_id)

    def resume(self) -> None:
        with self._state_condition:
            if not self._active or self.cancel_event.is_set() or not self._paused or self._completion_requested:
                return
            self._paused = False
            self._accepting_frames = True
            self._run_started_monotonic = time.monotonic()
            self._bound_at = self._run_started_monotonic
            self._state_condition.notify_all()
        self.status_manager.set_resumed()
        self.logger.info("session resumed session_id=%s", self.session_id)

    def _build_nodes(self) -> None:
        self._node_pool = WorkerPool(self.runtime.node_workers, "dag-node")
        for node_config in self.pipeline.nodes_by_id.values():
            self._raise_if_startup_cancelled()
            node_cls = load_node_type(node_config.node_type)
            node = node_cls(node_config, self)
            self._nodes[node_config.node_id] = node
            node.setup()
            self._raise_if_startup_cancelled()
        self._raise_if_startup_cancelled()
        self._dag = DagExecutor(self.pipeline, self._nodes, self._node_pool)
        if self.pipeline.continuity is not None:
            from data_collect_dag.recording import RecordingRuntime

            sink = next(node for node in self.pipeline.nodes_by_id.values() if node.node_type == "record_group")
            if sink.config.get("pose_source"):
                self._sources.add(sink.config["pose_source"])
            self.recording = RecordingRuntime(self, self.pipeline.continuity, sink)
        self.logger.debug("built DAG nodes=%s", list(self._nodes))

    def _record_sample_warnings(self, sample: SampleContext) -> None:
        warnings = list(sample.metadata.get("node_warnings") or [])
        if not warnings:
            return
        with self._warnings_lock:
            self._warnings.extend(warnings[:max(0, 100 - len(self._warnings))])
        for _warning in warnings:
            self.metrics.warning()

    def _append_sample_record(self, sample: SampleContext) -> None:
        save_result = dict(sample.metadata.get("save_result") or {})
        motion = dict(sample.metadata.get("motion_compensation") or {})
        pointcloud_processing = dict(sample.metadata.get("pointcloud_processing") or {})
        aggregated = dict(sample.metadata.get("aggregated_pointcloud") or {})
        time_offsets = dict(sample.metadata.get("time_offsets_ms") or {})
        top_lidar_offset = time_offsets.get("top_lidar")
        if top_lidar_offset is None:
            top_lidar_offset = next((
                offset for key, offset in time_offsets.items()
                if key in self.app_config.topics
                and self.app_config.topics[key].role == "pointcloud"
                and self.app_config.topics[key].sensor_name == "top_lidar"
            ), None)
        record = {
            "sample_id": sample.sample_id,
            "main_source_timestamp_ns": int(sample.get("main_frame").meta.source_timestamp_ns),
            "top_lidar_time_offset_ms": top_lidar_offset,
            "saved_camera_topics": list(save_result.get("saved_camera_topics") or []),
            "motion_compensation_applied": bool(motion.get("applied", False)),
            "motion_compensation_reference_time_ns": motion.get("reference_time_ns"),
            "pointcloud_in_base": aggregated.get("frame_name") == "base",
            "sensor_radius_crop_applied": any(
                entry.get("stage") == "sensor_radius_crop" and entry.get("applied")
                for entry in pointcloud_processing.values()
            ),
            "base_roi_crop_applied": any(
                entry.get("stage") == "base_roi_crop" and entry.get("applied")
                for entry in pointcloud_processing.values()
            ),
            "xtreme1_paths": {
                "camera_config": save_result.get("camera_config"),
                "images": list(save_result.get("images") or []),
                "pointcloud": save_result.get("pointcloud"),
            },
            "node_timings_ms": dict(sample.metadata.get("node_timings_ms") or {}),
        }
        with self._sample_records_lock:
            with self._sample_records.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _write_sample_records(self) -> None:
        path = self.session_root / "saved_samples.json"
        if not self._sample_records.exists():
            write_json(path, {"items": []})
            return
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as output, \
                self._sample_records.open(encoding="utf-8") as source:
            output.write('{"items": [')
            for index, line in enumerate(source):
                if index:
                    output.write(",\n")
                output.write(line.rstrip("\n"))
            output.write("]}\n")
        temporary.replace(path)
        self._sample_records.unlink()

    def _enqueue_main_frame_event(self, event: MainFrameEvent) -> None:
        sample_id = getattr(getattr(event.main_frame, "meta", None), "source_timestamp_ns", "sentinel")
        try:
            self.main_frame_queue.put_nowait(event)
            self.metrics.main_frame_event()
            self.logger.debug(
                "queued main frame session_id=%s sample_id=%s queue_size=%s ready_delay_ms=%s",
                self.session_id,
                sample_id,
                self.main_frame_queue.qsize(),
                self.runtime.main_frame_delay_ms,
            )
            return
        except queue.Full:
            pass
        try:
            dropped_event = self.main_frame_queue.get_nowait()
        except queue.Empty:
            dropped_event = None
        if dropped_event is not None:
            dropped_sample_id = getattr(getattr(dropped_event.main_frame, "meta", None), "source_timestamp_ns", "sentinel")
            self.metrics.main_frame_event_dropped("main_frame_queue_drop_oldest")
            self.logger.warning(
                "main frame evicted session_id=%s dropped_sample_id=%s new_sample_id=%s queue_size=%s",
                self.session_id,
                dropped_sample_id,
                sample_id,
                self.main_frame_queue.qsize(),
            )
            try:
                self.main_frame_queue.put_nowait(event)
                self.metrics.main_frame_event()
                self.logger.debug(
                    "queued main frame session_id=%s sample_id=%s queue_size=%s ready_delay_ms=%s",
                    self.session_id,
                    sample_id,
                    self.main_frame_queue.qsize(),
                    self.runtime.main_frame_delay_ms,
                )
                return
            except queue.Full:
                pass
        self.logger.warning(
            "main frame eviction retry failed session_id=%s sample_id=%s queue_size=%s",
            self.session_id,
            sample_id,
            self.main_frame_queue.qsize(),
        )

    def _log_risky_runtime_configuration(self) -> None:
        delay_sec = max(0.0, self.runtime.main_frame_delay_ms / 1000.0)
        image_ages = [
            self.app_config.cache_policies[topic_key].max_age_sec
            for topic_key, topic in self.app_config.topics.items()
            if topic.role == "image"
        ]
        if image_ages and delay_sec > min(image_ages):
            self.logger.warning(
                "main_frame_delay_ms=%s exceeds the smallest image cache max_age_sec=%s; delayed samples may miss synced images",
                self.runtime.main_frame_delay_ms,
                min(image_ages),
            )

    def _wait_until_sample_can_run(self) -> bool:
        with self._state_condition:
            while self._paused and not self.cancel_event.is_set() and not self._completion_requested:
                self._state_condition.wait(timeout=0.2)
            return not self.cancel_event.is_set() and not self._completion_requested

    def _current_active_elapsed_sec(self) -> float:
        with self._state_lock:
            return self._current_active_elapsed_sec_locked()

    def _current_active_elapsed_sec_locked(self) -> float:
        elapsed = self._active_elapsed_sec
        if self._run_started_monotonic is not None:
            elapsed += max(0.0, time.monotonic() - self._run_started_monotonic)
        return elapsed

    def _duration_monitor_loop(self) -> None:
        max_duration_sec = self.pipeline.stop_conditions.max_duration_sec if self.pipeline.stop_conditions else None
        if max_duration_sec is None:
            return
        while not self.cancel_event.is_set():
            with self._state_condition:
                if self._completion_requested:
                    return
                if self._paused:
                    self._state_condition.wait(timeout=0.2)
                    continue
                remaining = max_duration_sec - self._current_active_elapsed_sec_locked()
                if remaining <= 0:
                    break
                self._state_condition.wait(timeout=min(remaining, 0.2))
        self._request_completion("max_duration_reached")

    def _check_saved_sample_limit(self) -> None:
        max_saved_samples = self.pipeline.stop_conditions.max_saved_samples if self.pipeline.stop_conditions else None
        if max_saved_samples is None:
            return
        if self.metrics.metrics.samples_saved >= max_saved_samples:
            self._request_completion("max_saved_samples_reached")

    def runtime_failed(self, error: Exception, reason: str) -> None:
        with self._state_lock:
            if self._completion_requested and self._last_error == str(error):
                return
        self._last_error = str(error)
        self.logger.error("%s: %s", reason, error)
        self.metrics.error()
        self.status_manager.set_last_error(self._last_error)
        self._request_completion(reason, RecentSessionStatus.FAILED)

    def _request_completion(self, reason: str, status: RecentSessionStatus = RecentSessionStatus.COMPLETED) -> None:
        with self._state_condition:
            if self._completion_requested or self.cancel_event.is_set():
                return
            self._completion_requested = True
            self._accepting_frames = False
            if self._run_started_monotonic is not None:
                self._active_elapsed_sec += max(0.0, time.monotonic() - self._run_started_monotonic)
                self._run_started_monotonic = None
            self._state_condition.notify_all()
        self._command_callback(
            ControlCommand(
                kind="complete",
                session_id=self.session_id,
                reason=reason,
                end_status=status.value,
            )
        )


class SessionManager:
    def __init__(
        self,
        app_config: AppConfig,
        calibration: Dict[str, Any],
        ros_adapter: RosAdapter,
        status_manager: StatusManager,
        command_callback: Callable[[ControlCommand], None],
    ) -> None:
        self.app_config = app_config
        self.calibration = calibration
        self.ros_adapter = ros_adapter
        self.status_manager = status_manager
        self.command_callback = command_callback
        self.active_session: SessionRuntime = None
        self.starting_session: Optional[SessionRuntime] = None
        self._lock = threading.RLock()
        self._starting = False
        self._startup_cancel_reason: Optional[str] = None
        self.logger = logging.getLogger("data_collect_dag.session_manager")

    def start(self, pipeline_name: str) -> SessionRuntime:
        if pipeline_name not in self.app_config.pipelines:
            raise KeyError(f"unknown pipeline: {pipeline_name}")
        with self._lock:
            if self._startup_cancel_reason is not None:
                raise TopicPrecheckCancelled(self._startup_cancel_reason)
            if self._starting:
                raise RuntimeError("a session startup is already in progress")
            self._starting = True
        session = None
        try:
            if self.active_session is not None:
                self.stop(reason="replaced_by_new_start", status=RecentSessionStatus.STOPPED)
            with self._lock:
                if self._startup_cancel_reason is not None:
                    raise TopicPrecheckCancelled(self._startup_cancel_reason)
            self.logger.info("starting session for pipeline=%s", pipeline_name)
            session = SessionRuntime(
                app_config=self.app_config,
                pipeline=self.app_config.pipelines[pipeline_name],
                calibration=self.calibration,
                ros_adapter=self.ros_adapter,
                status_manager=self.status_manager,
                command_callback=self.command_callback,
            )
            with self._lock:
                self.starting_session = session
                cancel_reason = self._startup_cancel_reason
            if cancel_reason is not None:
                session.cancel_startup(cancel_reason)
            session.start()
            with self._lock:
                self.active_session = session
                if self.starting_session is session:
                    self.starting_session = None
            return session
        finally:
            with self._lock:
                if self.starting_session is session:
                    self.starting_session = None
                self._starting = False

    def cancel_startup(self, reason: str) -> bool:
        with self._lock:
            if self._startup_cancel_reason is None:
                self._startup_cancel_reason = reason
            session = self.starting_session
        if session is not None:
            session.cancel_startup(reason)
            return True
        return self._starting

    def stop(self, *, reason: str = "external_stop", status: RecentSessionStatus = RecentSessionStatus.STOPPED) -> None:
        with self._lock:
            session = self.active_session
            starting = self.starting_session
        if session is None:
            if starting is not None:
                starting.cancel_startup(reason)
            return
        self.logger.info("stopping active session reason=%s status=%s", reason, status.value)
        try:
            session.stop(reason=reason, status=status)
        finally:
            with self._lock:
                if self.active_session is session:
                    self.active_session = None

    def pause(self) -> None:
        with self._lock:
            session = self.active_session
        if session is not None:
            session.pause()

    def resume(self) -> None:
        with self._lock:
            session = self.active_session
        if session is not None:
            session.resume()
