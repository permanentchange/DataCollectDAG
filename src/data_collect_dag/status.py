from __future__ import annotations

from pathlib import Path
import shutil
import threading
from typing import Optional

from data_collect_dag import __version__
from data_collect_dag.models import RecentSessionStatus, SessionMetrics, StatusSnapshot, ToolState


class StatusManager:
    def __init__(self, disk_usage_path: Optional[Path] = None, *,
                 config_path: Optional[Path] = None, calibration_path: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._snapshot = StatusSnapshot(
            version=__version__,
            config_path=str(config_path.expanduser().resolve()) if config_path is not None else None,
            calibration_path=str(calibration_path.expanduser().resolve()) if calibration_path is not None else None,
            output_root_dir=str(disk_usage_path.expanduser().resolve()) if disk_usage_path is not None else None,
        )
        self._disk_usage_path = disk_usage_path

    def set_running(self, session_id: str, pipeline_name: str, start_time: str,
                    session_root: Optional[Path] = None) -> None:
        root = str(session_root.expanduser().resolve()) if session_root is not None else None
        with self._lock:
            self._snapshot.tool_state = ToolState.RUNNING
            self._snapshot.current_session_id = session_id
            self._snapshot.current_pipeline_name = pipeline_name
            self._snapshot.start_time = start_time
            self._snapshot.current_session_root = root
            self._snapshot.last_error = None
            self._snapshot.warnings = 0
            self._snapshot.received_messages = {}
            self._snapshot.main_frame_events = 0
            self._snapshot.samples_saved = 0
            self._snapshot.samples_skipped = 0
            self._snapshot.samples_failed = 0
            self._snapshot.samples_canceled = 0
            self._snapshot.drop_reasons = {}
            self._snapshot.skip_reasons = {}
            self._snapshot.fail_reasons = {}

    def set_paused(self) -> None:
        with self._lock:
            self._snapshot.tool_state = ToolState.PAUSED

    def set_resumed(self) -> None:
        with self._lock:
            self._snapshot.tool_state = ToolState.RUNNING

    def set_idle(self, recent_status: RecentSessionStatus, *, session_id: Optional[str] = None,
                 pipeline_name: Optional[str] = None, session_root: Optional[Path] = None) -> None:
        root = str(session_root.expanduser().resolve()) if session_root is not None else None
        with self._lock:
            self._snapshot.recent_session_id = session_id if session_id is not None else self._snapshot.current_session_id
            self._snapshot.recent_pipeline_name = pipeline_name if session_id is not None else self._snapshot.current_pipeline_name
            self._snapshot.recent_session_root = root if session_id is not None else self._snapshot.current_session_root
            self._snapshot.tool_state = ToolState.IDLE
            self._snapshot.recent_session_status = recent_status
            self._snapshot.current_session_id = None
            self._snapshot.current_pipeline_name = None
            self._snapshot.start_time = None
            self._snapshot.current_session_root = None

    def update_metrics(self, metrics: SessionMetrics) -> None:
        with self._lock:
            self._snapshot.received_messages = dict(metrics.received_messages)
            self._snapshot.main_frame_events = metrics.main_frame_events
            self._snapshot.samples_saved = metrics.samples_saved
            self._snapshot.samples_skipped = metrics.samples_skipped
            self._snapshot.samples_failed = metrics.samples_failed
            self._snapshot.samples_canceled = metrics.samples_canceled
            self._snapshot.drop_reasons = dict(metrics.drop_reasons)
            self._snapshot.skip_reasons = dict(metrics.skip_reasons)
            self._snapshot.fail_reasons = dict(metrics.fail_reasons)
            self._snapshot.warnings = metrics.warnings

    def set_last_error(self, message: Optional[str]) -> None:
        with self._lock:
            self._snapshot.last_error = message

    def clear_last_error_if(self, message: str) -> None:
        with self._lock:
            if self._snapshot.last_error == message:
                self._snapshot.last_error = None

    def update_storage(self, size_bytes: Optional[int], limit_gb: Optional[float], need_gb: Optional[float]) -> None:
        with self._lock:
            self._snapshot.output_size_gb = round(size_bytes / 1_000_000_000, 2) if size_bytes is not None else None
            self._snapshot.disk_storage_limit_gb = limit_gb
            self._snapshot.disk_storage_need_gb = need_gb

    def snapshot(self) -> StatusSnapshot:
        with self._lock:
            cloned = StatusSnapshot()
            cloned.__dict__.update(self._snapshot.__dict__)
        cloned.disk_free_gb = self._get_disk_free_gb()
        return cloned

    def _get_disk_free_gb(self) -> Optional[float]:
        if self._disk_usage_path is None:
            return None
        try:
            usage_path = self._nearest_existing_path(self._disk_usage_path)
            usage = shutil.disk_usage(usage_path)
        except OSError:
            return None
        return round(usage.free / 1_000_000_000, 2)

    def _nearest_existing_path(self, path: Path) -> Path:
        candidate = path
        while not candidate.exists():
            parent = candidate.parent
            if parent == candidate:
                return candidate
            candidate = parent
        return candidate
