from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data_collect_dag.models import ControlConfig, StatusSnapshot, ToolState, TopicConfig
from data_collect_dag.ros_adapter import RosAdapter, TopicPrecheckCancelled
from tests.helpers import wait_until


def _message_tracking_adapter():
    return RosAdapter(
        {
            "front_camera": TopicConfig("front_camera", "/front", "sensor_msgs/msg/Image", "image", "front_camera"),
            "top_lidar": TopicConfig("top_lidar", "/lidar", "sensor_msgs/msg/PointCloud2", "pointcloud", "top_lidar"),
        },
        "data_collect_dag",
        ControlConfig(),
    )


def test_topic_precheck_ignores_messages_received_before_wait(monkeypatch):
    adapter = _message_tracking_adapter()
    monkeypatch.setattr(adapter, "_precheck_diagnosis", lambda key: "no new message")
    monkeypatch.setattr("data_collect_dag.ros_adapter.frame_from_ros_message", lambda *_args: object())
    adapter._make_topic_callback("front_camera", adapter._topics["front_camera"])(object())

    missing = adapter.wait_for_topic_messages(["front_camera"], timeout_ms=10)

    assert missing == ["front_camera (no new message)"]


def test_topic_precheck_accepts_new_raw_messages_even_when_frame_conversion_fails(monkeypatch):
    adapter = _message_tracking_adapter()
    monkeypatch.setattr(
        "data_collect_dag.ros_adapter.frame_from_ros_message",
        lambda *_args: (_ for _ in ()).throw(ValueError("invalid frame")),
    )
    result = {}

    waiter = threading.Thread(
        target=lambda: result.setdefault(
            "missing", adapter.wait_for_topic_messages(["front_camera", "top_lidar"], timeout_ms=500)
        )
    )
    waiter.start()
    time.sleep(0.02)
    adapter._make_topic_callback("front_camera", adapter._topics["front_camera"])(object())
    adapter._make_topic_callback("top_lidar", adapter._topics["top_lidar"])(object())
    waiter.join(timeout=1.0)

    assert waiter.is_alive() is False
    assert result["missing"] == []


def test_topic_precheck_timeout_returns_only_topics_without_new_messages(monkeypatch):
    adapter = _message_tracking_adapter()
    monkeypatch.setattr(adapter, "_precheck_diagnosis", lambda key: "no new message")
    monkeypatch.setattr("data_collect_dag.ros_adapter.frame_from_ros_message", lambda *_args: object())
    result = {}

    waiter = threading.Thread(
        target=lambda: result.setdefault(
            "missing", adapter.wait_for_topic_messages(["front_camera", "top_lidar"], timeout_ms=80)
        )
    )
    waiter.start()
    time.sleep(0.02)
    adapter._make_topic_callback("front_camera", adapter._topics["front_camera"])(object())
    waiter.join(timeout=1.0)

    assert waiter.is_alive() is False
    assert result["missing"] == ["top_lidar (no new message)"]


@pytest.mark.parametrize("trigger", ["cancel", "ros_shutdown"])
def test_topic_precheck_can_cancel_a_ten_minute_wait(monkeypatch, trigger):
    adapter = _message_tracking_adapter()
    waiting = threading.Event()
    results = []
    wait = adapter._topic_message_condition.wait

    def notify_waiting(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(adapter._topic_message_condition, "wait", notify_waiting)

    def target():
        try:
            results.append(adapter.wait_for_topic_messages(["front_camera"], timeout_ms=600000))
        except BaseException as exc:
            results.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    try:
        assert waiting.wait(timeout=1)
        if trigger == "cancel":
            adapter.cancel_topic_waits("signal_2")
        else:
            adapter._ros_shutdown.set()
        thread.join(timeout=1)
        assert not thread.is_alive()
        assert len(results) == 1
        assert isinstance(results[0], TopicPrecheckCancelled)
        assert results[0].reason == ("signal_2" if trigger == "cancel" else "ros_shutdown")
    finally:
        adapter.cancel_topic_waits("test_cleanup")
        thread.join(timeout=1)


def test_missing_message_classes_are_reported_together(monkeypatch):
    adapter = _message_tracking_adapter()
    def fail(msg_type):
        raise ImportError(msg_type)
    monkeypatch.setattr("data_collect_dag.ros_adapter.resolve_message_class", fail)
    with pytest.raises(RuntimeError, match="failed to resolve") as caught:
        adapter._resolve_topic_message_classes()
    assert "topic_key=front_camera" in str(caught.value)
    assert "topic_key=top_lidar" in str(caught.value)


@pytest.mark.parametrize("payload", ["{}", "[]", "not json", '{"command":"start"}'])
def test_invalid_commands_are_ignored(payload):
    adapter = _message_tracking_adapter()
    adapter._start_callback = Mock()
    adapter._on_control_topic(SimpleNamespace(data=payload))
    adapter._start_callback.assert_not_called()


def test_publish_status_keeps_existing_full_payload():
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    snapshot = StatusSnapshot(
        tool_state=ToolState.RUNNING,
        current_session_id="session-1",
        current_pipeline_name="xtreme1_collect",
        received_messages={"front_wide_camera": 4},
        main_frame_events=4,
        samples_saved=2,
        version="server-version", config_path="/remote/cfg.yaml", calibration_path="/remote/cali.json",
        output_root_dir="/data/collect", current_session_root="/data/collect/session-1",
    )
    adapter.bind_app(
        status_callback=lambda: snapshot,
        start_callback=lambda _pipeline: None,
        stop_callback=lambda: None,
        pause_callback=lambda: None,
        resume_callback=lambda: None,
    )

    assert json.loads(adapter.publish_status()) == snapshot.to_dict()


def test_runtime_summary_uses_main_source_count_and_logs_once_per_second(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    adapter.bind_session(SimpleNamespace(pipeline=SimpleNamespace(main_source="front_wide_camera")))
    snapshot = StatusSnapshot(
        tool_state=ToolState.RUNNING,
        current_pipeline_name="xtreme1_collect",
        received_messages={"front_wide_camera": 42, "top_lidar": 20},
        samples_saved=3,
        samples_skipped=7,
        samples_failed=1,
    )
    clock = iter((10.0, 10.5, 11.0))
    monkeypatch.setattr("data_collect_dag.ros_adapter.time.monotonic", lambda: next(clock))
    logger = Mock()
    monkeypatch.setattr(adapter, "_logger", logger)

    adapter._maybe_log_runtime_summary(snapshot)
    adapter._maybe_log_runtime_summary(snapshot)
    adapter._maybe_log_runtime_summary(snapshot)

    messages = [args[0] % args[1:] for args, _ in logger.info.call_args_list]
    assert messages == [
        "runtime state=RUNNING pipeline=xtreme1_collect received=42 saved=3 skipped=7 failed=1",
        "runtime state=RUNNING pipeline=xtreme1_collect received=42 saved=3 skipped=7 failed=1",
    ]


@pytest.mark.parametrize("change", ["generation", "session", "stop"])
def test_callback_drops_conversion_that_outlives_its_subscription_or_session(monkeypatch, change):
    adapter = _message_tracking_adapter()
    session = SimpleNamespace(wants_frame=lambda key: True, accept_frame=Mock())
    replacement = SimpleNamespace(wants_frame=lambda key: True, accept_frame=Mock())
    adapter.bind_session(session)
    entered, release = threading.Event(), threading.Event()
    errors = []

    def convert(*args):
        entered.set()
        if not release.wait(2):
            raise RuntimeError("test conversion release timed out")
        return object()

    def receive():
        try:
            adapter._make_topic_callback("front_camera", adapter._topics["front_camera"])(object())
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr("data_collect_dag.ros_adapter.frame_from_ros_message", convert)
    thread = threading.Thread(target=receive)
    thread.start()
    try:
        assert entered.wait(1)
        if change == "generation":
            with adapter._subscription_lock:
                adapter._callback_generations["front_camera"] = 1
        elif change == "session":
            adapter.bind_session(replacement)
        else:
            adapter.stop()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    session.accept_frame.assert_not_called()
    replacement.accept_frame.assert_not_called()



def test_recovery_keeps_old_subscription_if_creation_fails(monkeypatch):
    adapter = _message_tracking_adapter()
    old, new = object(), object()
    adapter._node = SimpleNamespace(destroy_subscription=Mock())
    adapter._media_subscribers["front_camera"] = old
    subscribe = Mock(side_effect=[RuntimeError("creation failed"), new])
    monkeypatch.setattr(adapter, "_subscribe_media", subscribe)

    with pytest.raises(RuntimeError, match="creation failed"):
        adapter._restart_input("front_camera")
    assert adapter._callback_generations["front_camera"] == 0
    assert adapter._media_subscribers["front_camera"] is old
    adapter._node.destroy_subscription.assert_not_called()

    adapter._restart_input("front_camera")
    assert adapter._callback_generations["front_camera"] == 1
    assert adapter._media_subscribers["front_camera"] is new
    adapter._node.destroy_subscription.assert_called_once_with(old)
