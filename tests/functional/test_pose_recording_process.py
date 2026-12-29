import csv
import json
import time

import pytest

from data_collect_dag.app import load_calibration
from data_collect_dag.config import load_app_config
from data_collect_dag.config_templates import export_config_templates
from data_collect_dag.pose_process import PoseProcessWriter
from data_collect_dag.models import FrameMeta, ImageFrame
from data_collect_dag.ros_adapter import RosAdapter
from data_collect_dag.session import SessionRuntime
from data_collect_dag.status import StatusManager
from tests.helpers import wait_until
from tests.unit.test_pose_process import _crashed_transport, _transport


def _session(tmp_path, monkeypatch, transport=_transport):
    config = load_app_config(export_config_templates(tmp_path / "config", car_id="sa9") / "cfg.yaml")
    config.output_root_dir = tmp_path / "data"
    config.disk_storage_limit_gb = config.disk_storage_need_gb = None
    adapter = RosAdapter(config.topics, config.ros_node_name, config.control)

    def create(session, root, capacity, key):
        return PoseProcessWriter(session, root, capacity, config.topics[key], "/collector_pose_recording", 0,
                                 transport_factory=transport)

    monkeypatch.setattr(adapter, "create_localization_writer", create)
    status = StatusManager()
    session = SessionRuntime(config, config.pipelines["x2"], load_calibration(config.calibration_path),
                             adapter, status, lambda command: None)
    return session


def test_session_keeps_pose_process_through_pause_and_media_backpressure(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch)
    session.start()
    root = session.session_root / "raw_recordings"

    def rows():
        with (root / "odom.csv").open() as stream:
            return len(list(csv.DictReader(stream)))

    try:
        wait_until(lambda: rows() >= 2)
        pid = session.recording.localization.process.pid
        session.pause()
        before = rows()
        wait_until(lambda: rows() >= before + 3)
        session.resume()
        with session._state_condition:
            session.recording._groups = 1  # Model an admitted media job still being saved.
            session.recording.backpressure("save_queue_full")
        try:
            assert session.recording.draining
            before = rows()
            wait_until(lambda: rows() >= before + 3)
            assert session.recording.localization.process.pid == pid
        finally:
            with session._state_condition:
                session.recording._groups = 0
                session.recording._resume_if_empty()
    finally:
        session.stop()
    summary = json.loads((session.session_root / "session_summary.json").read_text())
    assert summary["end_status"] == "STOPPED"
    assert rows() == summary["metrics"]["received_messages"]["localization"]
    assert rows() == summary["metrics"]["performance"]["counts"]["poses_written"]
    assert not session.recording.localization.process.is_alive()


def test_pose_process_crash_keeps_media_admission_and_marks_final_session_failed(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch, _crashed_transport)
    session.start()
    try:
        wait_until(lambda: bool(session.status_manager.snapshot().last_error))
        assert session._active and session._accepting_frames
        key = session.pipeline.main_source
        topic = session.app_config.topics[key]
        meta = FrameMeta(key, topic.topic, topic.sensor_name, "image", 10**9, time.time_ns())
        session.accept_frame(key, ImageFrame(meta, None, "bgr8", 1, 1))
        assert session.metrics.metrics.main_frame_events == 1
    finally:
        with pytest.raises(RuntimeError):
            session.stop()
    summary = json.loads((session.session_root / "session_summary.json").read_text())
    assert summary["end_status"] == "FAILED" and summary["last_error"]
    assert not session.recording.localization.process.is_alive()
