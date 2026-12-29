from __future__ import annotations

import json
import queue
import sys
import threading
import time
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import Mock

import pytest

from data_collect_dag.models import ControlConfig, StatusSnapshot, ToolState, TopicConfig
from data_collect_dag.metrics import MetricsRecorder
from data_collect_dag.ros_adapter import RosAdapter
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
    session = SimpleNamespace(wants_frame=lambda key: True, accept_frame=Mock(), metrics=Mock())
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


@pytest.fixture
def threaded_ros(monkeypatch):
    """Run the adapter's real spin loops with deterministic in-memory ROS queues."""
    nodes, executors = [], []
    context = SimpleNamespace(ok=lambda: True, on_shutdown=Mock(), try_shutdown=Mock())

    class Executor:
        def __init__(self, **kwargs):
            self.tasks = queue.Queue()
            self.shutdown = Mock(return_value=True)
            executors.append(self)

        def add_node(self, node):
            node.executor = self

        def wake(self):
            self.tasks.put(lambda: None)

        def spin_once(self, timeout_sec):
            try:
                task = self.tasks.get(timeout=0.01)
            except queue.Empty:
                return
            task()

    class Node:
        def __init__(self, name, **kwargs):
            self.name, self.options = name, kwargs
            self.subscriptions = {}
            self.removed_on = []
            self.destroy_node = Mock()
            self.destroy_subscription = Mock(side_effect=self.remove)
            nodes.append(self)

        def create_subscription(self, message_class, topic, callback, qos, **kwargs):
            subscription = SimpleNamespace(callback=callback, topic=topic)
            self.subscriptions[topic] = subscription
            return subscription

        def remove(self, subscription):
            self.removed_on.append(threading.current_thread().name)
            if self.subscriptions.get(subscription.topic) is subscription:
                del self.subscriptions[subscription.topic]

        def receive(self, topic, message):
            self.executor.tasks.put(lambda: self.subscriptions[topic].callback(message))

    rclpy = SimpleNamespace(create_node=Node)
    events = SimpleNamespace(SubscriptionEventCallbacks=lambda **kwargs: kwargs,
                             UnsupportedEventTypeError=type("UnsupportedEventTypeError", (Exception,), {}))
    monkeypatch.setitem(sys.modules, "rclpy", rclpy)
    monkeypatch.setitem(sys.modules, "rclpy.clock", SimpleNamespace(Clock=Mock(), ClockType=Mock()))
    monkeypatch.setitem(sys.modules, "rclpy.executors", SimpleNamespace(SingleThreadedExecutor=Executor))
    monkeypatch.setitem(sys.modules, "std_msgs.msg", SimpleNamespace(String=object))
    monkeypatch.setitem(sys.modules, "std_srvs.srv", SimpleNamespace(Trigger=object))
    monkeypatch.setattr("data_collect_dag.ros_adapter.import_ros_module",
                        lambda name: rclpy if name == "rclpy" else events)
    monkeypatch.setattr("data_collect_dag.ros_adapter.create_context", lambda domain: context)
    monkeypatch.setattr("data_collect_dag.ros_adapter.resolve_message_class", lambda name: object)
    monkeypatch.setattr("data_collect_dag.ros_adapter.qos_profile", lambda *args: object())
    return SimpleNamespace(nodes=nodes, executors=executors, context=context)


def _pose_adapter():
    return RosAdapter({
        "camera": TopicConfig("camera", "/camera", "sensor_msgs/msg/Image", "image", "camera"),
        "pose": TopicConfig("pose", "/pose", "nav_msgs/msg/Odometry", "odometry", "pose"),
        "localization": TopicConfig("localization", "/localization", "igv_msgs/msg/Location",
                                    "localization", "localization"),
    }, "/vehicle/collector", ControlConfig())


@pytest.mark.parametrize("extra_consumer", [False, True])
def test_continuous_pose_process_replaces_only_recording_subscription(threaded_ros, monkeypatch, tmp_path,
                                                                      extra_consumer):
    adapter = _pose_adapter()
    nodes = {"save": SimpleNamespace(node_type="record_group", config={"pose_source": "pose"})}
    if extra_consumer:
        nodes["sync"] = SimpleNamespace(node_type="time_sync", config={"source": "pose"})
    session = SimpleNamespace(pipeline=SimpleNamespace(nodes_by_id=nodes))
    factory = Mock(return_value=SimpleNamespace(external=True))
    monkeypatch.setattr("data_collect_dag.pose_process.PoseProcessWriter", factory)
    try:
        adapter.start()
        previous = adapter._media_subscribers["pose"]
        writer = adapter.create_localization_writer(session, tmp_path, 32, "pose")
        assert writer.needs_cache is extra_consumer
        assert ("pose" in adapter._media_subscribers) is extra_consumer
        factory.assert_called_once_with(session, tmp_path, 32, adapter._topics["pose"],
                                        "/vehicle/collector_pose_recording", 0)
        adapter.bind_session(session)
        adapter.unbind_session(session)
        assert "pose" in adapter._media_subscribers
        if not extra_consumer:
            assert threaded_ros.nodes[1].removed_on == ["ros-pose-executor"]
            assert adapter._media_subscribers["pose"] is not previous
    finally:
        adapter.stop()


def test_pose_process_start_failure_restores_parent_subscription(threaded_ros, monkeypatch, tmp_path):
    adapter = _pose_adapter()
    session = SimpleNamespace(pipeline=SimpleNamespace(nodes_by_id={}))
    monkeypatch.setattr("data_collect_dag.pose_process.PoseProcessWriter", Mock(side_effect=RuntimeError("spawn failed")))
    try:
        adapter.start()
        with pytest.raises(RuntimeError, match="spawn failed"):
            adapter.create_localization_writer(session, tmp_path, 32, "pose")
        adapter.unbind_session(session)  # Also called when setup failed before session binding.
        assert "pose" in adapter._media_subscribers
        assert not adapter._suspended_pose_sources
    finally:
        adapter.stop()


@pytest.mark.parametrize("topic, expected", [("pose", "/vehicle/pose"),
                                              ("~/pose", "/vehicle/collector/pose")])
def test_pose_process_resolves_topic_against_collector_name(threaded_ros, monkeypatch, tmp_path, topic, expected):
    adapter = _pose_adapter()
    adapter._topics["pose"] = replace(adapter._topics["pose"], topic=topic)
    session = SimpleNamespace(pipeline=SimpleNamespace(nodes_by_id={}))
    factory = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr("data_collect_dag.pose_process.PoseProcessWriter", factory)
    try:
        adapter.start()
        adapter.create_localization_writer(session, tmp_path, 32, "pose")
        assert factory.call_args.args[3].topic == expected
        adapter.unbind_session(session)
    finally:
        adapter.stop()


def test_media_only_adapter_uses_one_executor(threaded_ros):
    adapter = _message_tracking_adapter()
    try:
        adapter.start()
        assert len(threaded_ros.nodes) == len(threaded_ros.executors) == 1
        assert adapter._pose_node is None and adapter._pose_executor_thread is None
    finally:
        adapter.stop()


def test_pose_executor_keeps_receiving_while_media_conversion_blocks(threaded_ros, monkeypatch):
    adapter = _pose_adapter()
    session = SimpleNamespace(wants_frame=lambda key: True, accept_frame=Mock(), metrics=MetricsRecorder())
    entered, release = threading.Event(), threading.Event()

    def convert(key, *args):
        if key == "camera":
            entered.set()
            if not release.wait(2):
                raise RuntimeError("media callback release timed out")
        return key

    monkeypatch.setattr("data_collect_dag.ros_adapter.frame_from_ros_message", convert)
    adapter.bind_session(session)
    try:
        adapter.start()
        media, pose = threaded_ros.nodes
        assert media.name == "collector" and pose.name == "collector_pose"
        assert media.options == pose.options
        assert media.options["namespace"] == "/vehicle"
        assert media.options["context"] is threaded_ros.context
        assert set(media.subscriptions) == {"/camera"}
        assert set(pose.subscriptions) == {"/pose", "/localization"}
        media.receive("/camera", object())
        assert entered.wait(1)
        pose.receive("/pose", object())
        pose.receive("/localization", object())
        wait_until(lambda: session.accept_frame.call_count == 2, timeout=1)
        assert [call.args[0] for call in session.accept_frame.call_args_list] == ["pose", "localization"]
        assert not release.is_set()
        release.set()
        wait_until(lambda: session.accept_frame.call_count == 3)
    finally:
        release.set()
        adapter.stop()
    session.accept_frame.assert_any_call("camera", "camera")
    timings = session.metrics.report()["performance"]["timings"]
    assert timings["ros_callback/localization"]["count"] == 1
    assert timings["ros_dispatch_lock_wait/localization"]["count"] == 1
    for node, executor in zip(threaded_ros.nodes, threaded_ros.executors):
        node.destroy_node.assert_called_once_with()
        executor.shutdown.assert_called_once_with(timeout_sec=1.0)
    threaded_ros.context.try_shutdown.assert_called_once_with()
    adapter.stop()


def test_mixed_recovery_runs_on_owning_executors_and_reports_once(threaded_ros):
    adapter = _pose_adapter()
    session = SimpleNamespace(recovery_ready=lambda: True, inputs_recovered=Mock())
    adapter.bind_session(session)
    try:
        adapter.start()
        media, pose = threaded_ros.nodes
        old_media = media.subscriptions["/camera"]
        old_pose = pose.subscriptions["/pose"]
        old_callback = old_pose.callback
        assert adapter.request_input_recovery(session, ["camera", "pose"])
        wait_until(lambda: session.inputs_recovered.called)
        session.inputs_recovered.assert_called_once_with(None)
        media.destroy_subscription.assert_called_once_with(old_media)
        pose.destroy_subscription.assert_called_once_with(old_pose)
        assert media.removed_on == ["ros-executor"]
        assert pose.removed_on == ["ros-pose-executor"]
        assert media.subscriptions["/camera"] is not old_media
        assert pose.subscriptions["/pose"] is not old_pose
        old_callback(object())  # Obsolete generation must be rejected before conversion.
        assert not adapter._reconnect_busy
    finally:
        adapter.stop()


@pytest.mark.parametrize("failure", ["pose_node", "subscription", "pose_thread"])
def test_start_failure_releases_both_executor_resources(threaded_ros, monkeypatch, failure):
    adapter = _pose_adapter()
    if failure == "pose_node":
        create = sys.modules["rclpy"].create_node

        def create_node(name, **kwargs):
            if name.endswith("_pose"):
                raise RuntimeError("injected startup failure")
            return create(name, **kwargs)

        monkeypatch.setattr(sys.modules["rclpy"], "create_node", create_node)
    elif failure == "subscription":
        subscribe = adapter._subscribe_media

        def create_subscription(key):
            if key == "pose":
                raise RuntimeError("injected startup failure")
            return subscribe(key)

        monkeypatch.setattr(adapter, "_subscribe_media", create_subscription)
    else:
        start = threading.Thread.start

        def start_thread(thread):
            if thread.name == "ros-pose-executor":
                raise RuntimeError("injected startup failure")
            start(thread)

        monkeypatch.setattr(threading.Thread, "start", start_thread)
    with pytest.raises(RuntimeError, match="injected startup failure"):
        adapter.start()
    assert adapter._executor_thread is None and adapter._pose_executor_thread is None
    assert adapter._node is None and adapter._pose_node is None and adapter._context is None
    for node in threaded_ros.nodes:
        node.destroy_node.assert_called_once_with()
    for executor in threaded_ros.executors:
        executor.shutdown.assert_called_once_with(timeout_sec=1.0)


def test_stop_timeout_still_cleans_other_executor_and_context():
    adapter = _pose_adapter()
    stuck = SimpleNamespace(ident=1, join=Mock(), is_alive=lambda: True)
    adapter._executor_thread = stuck
    adapter._executor, adapter._pose_executor = Mock(), Mock()
    adapter._node, adapter._pose_node = Mock(), Mock()
    adapter._context = Mock()
    pose_executor, pose_node, context = adapter._pose_executor, adapter._pose_node, adapter._context
    with pytest.raises(RuntimeError, match="did not stop within 5 seconds"):
        adapter.stop()
    assert 0 <= stuck.join.call_args.kwargs["timeout"] <= 5
    adapter._executor.shutdown.assert_not_called()
    adapter._node.destroy_node.assert_not_called()
    pose_executor.shutdown.assert_called_once_with(timeout_sec=1.0)
    pose_node.destroy_node.assert_called_once_with()
    context.try_shutdown.assert_called_once_with()
