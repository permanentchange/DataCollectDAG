from __future__ import annotations

import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data_collect_dag.models import ControlConfig, StatusSnapshot, ToolState, TopicConfig
from data_collect_dag.ros_adapter import RosAdapter, TopicPrecheckCancelled
from tests.helpers import wait_until


class _FakeRospy:
    def __init__(self) -> None:
        self.core = SimpleNamespace(is_initialized=lambda: True)
        self.init_calls = []
        self.subscribers = []
        self.shutdown_hooks = []
        self.shutdown = False

    def on_shutdown(self, callback):
        self.shutdown_hooks.append(callback)

    def is_shutdown(self):
        return self.shutdown

    def init_node(self, *args, **kwargs) -> None:
        self.init_calls.append((args, kwargs))

    def Subscriber(self, *args, **kwargs):
        self.subscribers.append((args, kwargs))
        return SimpleNamespace(unregister=lambda: None)


class _StringMsg:
    def __init__(self, data: str = "") -> None:
        self.data = data


def _skip_ros_master_wait(monkeypatch, adapter: RosAdapter) -> None:
    monkeypatch.setattr(adapter, "_wait_for_ros_master", lambda: None)


def _message_tracking_adapter():
    return RosAdapter(
        {
            "front_camera": TopicConfig("front_camera", "/front", "sensor_msgs/Image", "image", "front_camera"),
            "top_lidar": TopicConfig("top_lidar", "/lidar", "sensor_msgs/PointCloud2", "pointcloud", "top_lidar"),
        },
        "data_collect_dag",
        ControlConfig(),
    )


def test_topic_precheck_ignores_messages_received_before_wait(monkeypatch):
    adapter = _message_tracking_adapter()
    monkeypatch.setattr("data_collect_dag.ros_adapter.frame_from_ros_message", lambda *_args: object())
    adapter._make_topic_callback("front_camera", adapter._topics["front_camera"])(object())

    missing = adapter.wait_for_topic_messages(["front_camera"], timeout_ms=10)

    assert missing == ["front_camera"]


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
    assert result["missing"] == ["top_lidar"]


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


def test_start_fails_fast_when_any_topic_message_type_is_missing(monkeypatch):
    adapter = RosAdapter(
        {
            "front_wide_camera": TopicConfig("front_wide_camera", "/front", "sensor_msgs/Image", "image", "front_wide_camera"),
            "bdstar_nmea": TopicConfig("bdstar_nmea", "/bdstar/nmea_sentence", "bdstar/string", "nmea", "bdstar"),
            "localization": TopicConfig("localization", "/localization", "igv_msgs/location", "localization", "localization"),
        },
        "data_collect_dag",
        ControlConfig(),
    )
    fake_rospy = _FakeRospy()

    def fake_resolve_message_class(msg_type: str):
        if msg_type == "sensor_msgs/Image":
            return object()
        raise FileNotFoundError(f"message definition not found for {msg_type}")

    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    monkeypatch.setattr("data_collect_dag.ros_adapter.resolve_message_class", fake_resolve_message_class)
    _skip_ros_master_wait(monkeypatch, adapter)

    with pytest.raises(RuntimeError, match="failed to resolve ROS message types before starting subscriptions") as exc_info:
        adapter.start()

    message = str(exc_info.value)
    assert "topic_key=bdstar_nmea ros_topic=/bdstar/nmea_sentence msg_type=bdstar/string" in message
    assert "topic_key=localization ros_topic=/localization msg_type=igv_msgs/location" in message
    assert "source /path/to/catkin_ws/devel/setup.bash" in message
    assert fake_rospy.subscribers == []


def test_control_topic_subscribes_to_single_json_control_topic(monkeypatch):
    adapter = RosAdapter(
        {},
        "data_collect_dag",
        ControlConfig(control_topic="/data_collect/control"),
    )
    fake_rospy = _FakeRospy()
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)
    _skip_ros_master_wait(monkeypatch, adapter)

    adapter.start()

    subscribed_topics = [args[0] for args, _kwargs in fake_rospy.subscribers]
    assert subscribed_topics == ["/data_collect/control"]


def test_control_topic_dispatches_json_commands(monkeypatch):
    adapter = RosAdapter(
        {},
        "data_collect_dag",
        ControlConfig(control_topic="/data_collect/control"),
    )
    fake_rospy = _FakeRospy()
    calls = []
    adapter.bind_app(
        status_callback=lambda: None,
        start_callback=lambda pipeline_name: calls.append(("start", pipeline_name)),
        stop_callback=lambda: calls.append(("stop", None)),
        pause_callback=lambda: calls.append(("pause", None)),
        resume_callback=lambda: calls.append(("resume", None)),
        shutdown_callback=lambda: calls.append(("shutdown", None)),
    )
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)
    _skip_ros_master_wait(monkeypatch, adapter)
    adapter.start()
    callback = fake_rospy.subscribers[0][0][2]

    callback(_StringMsg('{"command":"start","pipeline":"xtreme1_collect"}'))
    callback(_StringMsg('{"command":"pause"}'))
    callback(_StringMsg('{"command":"resume"}'))
    callback(_StringMsg('{"command":"stop","request_id":"abc"}'))
    callback(_StringMsg('{"command":"shutdown"}'))

    assert calls == [
        ("start", "xtreme1_collect"),
        ("pause", None),
        ("resume", None),
        ("stop", None),
        ("shutdown", None),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        "pause",
        '["pause"]',
        "{}",
        '{"command":"unknown"}',
        '{"command":"recover_inputs"}',
        '{"command":"Start","pipeline":"xtreme1_collect"}',
        '{"command":"Shutdown"}',
        '{"command":"start"}',
        '{"command":"start","pipeline":""}',
    ],
)
def test_control_topic_ignores_invalid_json_commands(monkeypatch, payload):
    adapter = RosAdapter(
        {},
        "data_collect_dag",
        ControlConfig(control_topic="/data_collect/control"),
    )
    fake_rospy = _FakeRospy()
    calls = []
    adapter.bind_app(
        status_callback=lambda: None,
        start_callback=lambda pipeline_name: calls.append(("start", pipeline_name)),
        stop_callback=lambda: calls.append(("stop", None)),
        pause_callback=lambda: calls.append(("pause", None)),
        resume_callback=lambda: calls.append(("resume", None)),
    )
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)
    _skip_ros_master_wait(monkeypatch, adapter)
    adapter.start()
    callback = fake_rospy.subscribers[0][0][2]

    callback(_StringMsg(payload))

    assert calls == []


def test_ros_master_probe_retries_until_available(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    attempts = []

    def probe(_uri, _timeout_sec):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("connection refused")

    monkeypatch.setattr(adapter, "_probe_ros_master", probe)
    monkeypatch.setattr("data_collect_dag.ros_adapter.ROS_MASTER_WAIT_TIMEOUT_SEC", 0.1)
    monkeypatch.setattr("data_collect_dag.ros_adapter.time.sleep", lambda _seconds: None)

    adapter._wait_for_ros_master()

    assert len(attempts) == 2


def test_ros_master_probe_fails_after_timeout(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    monkeypatch.setattr(adapter, "_probe_ros_master", lambda _uri, _timeout_sec: (_ for _ in ()).throw(OSError("connection refused")))
    monkeypatch.setattr("data_collect_dag.ros_adapter.ROS_MASTER_WAIT_TIMEOUT_SEC", 0.0)

    with pytest.raises(RuntimeError, match="ROS master.*roscore") as exc_info:
        adapter._wait_for_ros_master()

    assert "ROS_MASTER_URI" in str(exc_info.value)


def test_start_checks_ros_master_before_importing_rospy(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    imported = []

    def fail_master_check():
        raise RuntimeError("master unavailable")

    monkeypatch.setattr(adapter, "_wait_for_ros_master", fail_master_check)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: imported.append(True))

    with pytest.raises(RuntimeError, match="master unavailable"):
        adapter.start()

    assert imported == []


def test_ros_shutdown_hook_is_registered_before_node_initialization(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    fake_rospy = _FakeRospy()
    fake_rospy.core.is_initialized = lambda: False
    notifications = []
    adapter.bind_app(
        status_callback=lambda: None,
        start_callback=lambda _pipeline: None,
        stop_callback=lambda: None,
        pause_callback=lambda: None,
        resume_callback=lambda: None,
        ros_shutdown_callback=lambda: notifications.append("ros_shutdown"),
    )

    def close_during_init(*_args, **_kwargs):
        assert len(fake_rospy.shutdown_hooks) == 1
        fake_rospy.shutdown_hooks[0]()

    fake_rospy.init_node = close_during_init
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    _skip_ros_master_wait(monkeypatch, adapter)

    adapter.start()

    # on_shutdown runs before rospy's own shutdown flag is raised.
    assert not fake_rospy.is_shutdown()
    assert adapter.is_shutdown()
    assert adapter._status_stop.is_set()
    assert fake_rospy.subscribers == []
    assert notifications == ["ros_shutdown"]


def test_shutdown_during_start_does_not_restart_status_publishing(monkeypatch):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig(status_topic="/status"))
    fake_rospy = _FakeRospy()
    published = []
    fake_rospy.Publisher = lambda *_args, **_kwargs: SimpleNamespace(
        publish=published.append, unregister=lambda: None,
    )

    def resolve_then_close():
        fake_rospy.shutdown_hooks[0]()
        return {}

    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake_rospy)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)
    monkeypatch.setattr(adapter, "_resolve_topic_message_classes", resolve_then_close)
    _skip_ros_master_wait(monkeypatch, adapter)

    try:
        adapter.start()
        adapter._status_thread.join(timeout=1.0)
        assert not adapter._status_thread.is_alive()
        assert adapter._status_stop.is_set()
        assert published == []
    finally:
        adapter.stop()


@pytest.mark.parametrize("closing", [False, True])
def test_status_publish_failure_only_logs_unexpected_errors(monkeypatch, caplog, closing):
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig(status_topic="/status"))
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)

    def publish(_message):
        if closing:
            adapter._on_ros_shutdown()
        raise RuntimeError("transport closed")

    adapter._publishers["status_topic"] = SimpleNamespace(publish=publish)
    adapter._status_loop()

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == (0 if closing else 1)
    if errors:
        assert errors[0].getMessage() == "failed to publish ROS status"
        assert errors[0].exc_info[1].args == ("transport closed",)


def test_publish_status_keeps_existing_full_payload():
    adapter = RosAdapter({}, "data_collect_dag", ControlConfig())
    snapshot = StatusSnapshot(
        tool_state=ToolState.RUNNING,
        current_session_id="session-1",
        current_pipeline_name="xtreme1_collect",
        received_messages={"front_wide_camera": 4},
        main_frame_events=4,
        samples_saved=2,
    )
    adapter.bind_app(
        status_callback=lambda: snapshot,
        start_callback=lambda _pipeline: None,
        stop_callback=lambda: None,
        pause_callback=lambda: None,
        resume_callback=lambda: None,
    )

    assert json.loads(adapter.publish_status()) == snapshot.to_dict()


def test_runtime_summary_uses_main_source_count_and_logs_once_per_second(monkeypatch, caplog):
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
    caplog.set_level(logging.INFO, logger="data_collect_dag.ros")

    adapter._maybe_log_runtime_summary(snapshot)
    adapter._maybe_log_runtime_summary(snapshot)
    adapter._maybe_log_runtime_summary(snapshot)

    messages = [record.getMessage() for record in caplog.records if record.name == "data_collect_dag.ros"]
    assert messages == [
        "runtime state=RUNNING pipeline=xtreme1_collect received=42 saved=3 skipped=7 failed=1",
        "runtime state=RUNNING pipeline=xtreme1_collect received=42 saved=3 skipped=7 failed=1",
    ]


@pytest.mark.parametrize("change", ["generation", "session", "stop"])
def test_callback_drops_conversion_that_outlives_its_subscription_or_session(monkeypatch, change):
    adapter = _message_tracking_adapter()
    session = SimpleNamespace(accept_frame=Mock())
    replacement = SimpleNamespace(accept_frame=Mock())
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


def recovery_adapter(monkeypatch):
    topics = {key: TopicConfig(key, "/shared", "sensor_msgs/Image", "image", key,
                              subscriber_queue_size=1, subscriber_buff_size_bytes=64*1024*1024)
              for key in ("camera", "alias")}
    adapter = RosAdapter(topics, "data_collect_dag", ControlConfig())
    fake = _FakeRospy()
    handles = []

    def subscribe(*args, **kwargs):
        fake.subscribers.append((args, kwargs))
        handle = SimpleNamespace(unregister=Mock())
        handles.append(handle)
        return handle

    fake.Subscriber = subscribe
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_rospy", lambda: fake)
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_std_msgs_string", lambda: _StringMsg)
    monkeypatch.setattr("data_collect_dag.ros_adapter.resolve_message_class", lambda _: object())
    _skip_ros_master_wait(monkeypatch, adapter)
    adapter.start()
    recorder = SimpleNamespace(input_recovery_ready=Mock(return_value=True),
                               inputs_reconnecting=Mock(), inputs_recovered=Mock())
    session = SimpleNamespace(_raw_recorder=recorder, _paused=False, _completion_requested=False)
    adapter.bind_session(session)
    return adapter, fake, handles, session


def test_async_recovery_rebuilds_all_aliases_and_invalidates_old_callbacks(monkeypatch):
    adapter, fake, handles, session = recovery_adapter(monkeypatch)
    old_callbacks = [args[2] for args, _ in fake.subscribers]
    try:
        assert all(kwargs == {"queue_size": 1, "buff_size": 64*1024*1024}
                   for _, kwargs in fake.subscribers)
        assert adapter.request_input_recovery(session, "request", ["camera"])
        wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 1)
        session._raw_recorder.inputs_reconnecting.assert_called_once_with("request", ["camera", "alias"])
        session._raw_recorder.inputs_recovered.assert_called_once_with("request", None)
        assert len(handles) == 4
        assert all(handle.unregister.call_count == 1 for handle in handles[:2])
        for callback in old_callbacks:
            callback(object())
        assert adapter._topic_message_counts == {"camera": 0, "alias": 0}
        assert all(adapter._callback_generations[key] == 1 for key in adapter._topics)
    finally:
        adapter.stop()
    assert not adapter._reconnect_thread.is_alive()


def test_unregister_failure_remains_retryable_without_leaking_handles(monkeypatch):
    adapter, _, handles, session = recovery_adapter(monkeypatch)
    handles[0].unregister.side_effect = [RuntimeError("transport error"), None]
    try:
        assert adapter.request_input_recovery(session, "first", ["camera"])
        wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 1)
        assert session._raw_recorder.inputs_recovered.call_args.args == ("first", "transport error")
        assert adapter._media_subscribers["camera"] is handles[0]
        assert adapter.request_input_recovery(session, "retry", ["camera"])
        wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 2)
        assert session._raw_recorder.inputs_recovered.call_args.args == ("retry", None)
        assert handles[0].unregister.call_count == 2
        assert len(adapter._subscribers) == 2
    finally:
        # Exhausted mock side effects must not obscure cleanup.
        handles[0].unregister.side_effect = None
        adapter.stop()


def test_subscription_factory_failure_is_reported_and_can_retry(monkeypatch):
    adapter, fake, handles, session = recovery_adapter(monkeypatch)
    original = fake.Subscriber
    fake.Subscriber = Mock(side_effect=RuntimeError("registration failed"))
    try:
        assert adapter.request_input_recovery(session, "first", ["camera"])
        wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 1)
        assert session._raw_recorder.inputs_recovered.call_args.args == ("first", "registration failed")
        fake.Subscriber = original
        assert adapter.request_input_recovery(session, "retry", ["camera"])
        wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 2)
        assert len(handles) == 4 and len(adapter._subscribers) == 2
    finally:
        adapter.stop()


def test_recovery_is_bounded_and_adapter_stop_discards_late_subscriptions(monkeypatch):
    adapter, fake, handles, session = recovery_adapter(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = fake.Subscriber

    def subscribe(*args, **kwargs):
        entered.set()
        if not release.wait(3):
            raise RuntimeError("test subscription release timed out")
        return original(*args, **kwargs)

    fake.Subscriber = subscribe
    try:
        assert adapter.request_input_recovery(session, "request", ["camera"])
        assert entered.wait(1)
        assert adapter.request_input_recovery(session, "duplicate", ["camera"]) is False
        adapter.stop()
    finally:
        release.set()
        adapter._reconnect_thread.join(2)
    assert not adapter._reconnect_thread.is_alive()
    assert adapter._subscribers == [] and adapter._media_subscribers == {}
    assert all(handle.unregister.call_count == 1 for handle in handles)


@pytest.mark.parametrize('invalid', ['paused', 'session', 'request'])
def test_manager_ignores_recovery_invalidated_before_execution(monkeypatch, invalid):
    adapter, _, handles, session = recovery_adapter(monkeypatch)
    if invalid == 'paused':
        session._paused = True
    elif invalid == 'session':
        adapter.unbind_session(session)
    else:
        session._raw_recorder.input_recovery_ready.return_value = False
    try:
        if invalid == 'session':
            assert adapter.request_input_recovery(session, 'request', ['camera']) is False
        else:
            assert adapter.request_input_recovery(session, 'request', ['camera'])
            wait_until(lambda: session._raw_recorder.inputs_recovered.call_count == 1)
        assert len(handles) == 2
        assert all(handle.unregister.call_count == 0 for handle in handles)
        session._raw_recorder.inputs_reconnecting.assert_not_called()
    finally:
        adapter.stop()
