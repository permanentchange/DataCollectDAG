from __future__ import annotations

import json
import logging
import os
import queue
import sys
import threading
import time
from http.client import HTTPConnection
from typing import Any, Callable, Dict, List, Optional, Sequence
from xmlrpc.client import ServerProxy, Transport

from data_collect_dag.instance_guard import resolve_node_name
from data_collect_dag.models import FrameLike, StatusSnapshot, TopicConfig
from data_collect_dag.ros_messages import (
    frame_from_ros_message,
    import_rospy,
    resolve_message_class,
    import_std_msgs_string,
    import_std_srvs_trigger,
)


ROS_MASTER_WAIT_TIMEOUT_SEC = 5.0
ROS_MASTER_PROBE_TIMEOUT_SEC = 0.5
ROS_MASTER_RETRY_INTERVAL_SEC = 0.2
RUNTIME_SUMMARY_INTERVAL_SEC = 1.0
TOPIC_PRECHECK_CANCEL_INTERVAL_SEC = 0.1


class TopicPrecheckCancelled(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"topic precheck cancelled: {reason}")
        self.reason = reason


class _TimeoutTransport(Transport):
    def __init__(self, timeout_sec: float) -> None:
        super().__init__()
        self._timeout_sec = timeout_sec

    def make_connection(self, host: str) -> HTTPConnection:
        return HTTPConnection(host, timeout=self._timeout_sec)


class RosAdapter:
    def __init__(self, topics: Dict[str, TopicConfig], ros_node_name: str, control: Any) -> None:
        self._topics = dict(topics)
        self._ros_node_name = ros_node_name
        self._control = control
        self._session = None
        self._status_callback: Optional[Callable[[], StatusSnapshot]] = None
        self._start_callback: Optional[Callable[[str], None]] = None
        self._stop_callback: Optional[Callable[[], None]] = None
        self._pause_callback: Optional[Callable[[], None]] = None
        self._resume_callback: Optional[Callable[[], None]] = None
        self._shutdown_callback: Optional[Callable[[], None]] = None
        self._ros_shutdown_callback: Optional[Callable[[], None]] = None
        self._ros_shutdown = threading.Event()
        self._shutdown_hook_registered = False
        self._status_thread: Optional[threading.Thread] = None
        self._status_stop = threading.Event()
        self._subscribers = []
        self._media_subscribers = {}
        self._message_classes = {}
        self._subscription_lock = threading.RLock()
        self._subscription_stop = threading.Event()
        self._callback_generations = {}
        self._reconnect_queue = queue.Queue(maxsize=1)
        self._reconnect_thread = None
        self._reconnect_busy = False
        self._publishers = {}
        self._services = []
        self._rospy = None
        self._last_runtime_summary_log_monotonic: Optional[float] = None
        self._topic_message_condition = threading.Condition()
        self._topic_message_counts: Dict[str, int] = {topic_key: 0 for topic_key in topics}
        self._topic_wait_cancel_reason: Optional[str] = None
        self._logger = logging.getLogger("data_collect_dag.ros")

    def bind_app(
        self,
        *,
        status_callback: Callable[[], StatusSnapshot],
        start_callback: Callable[[str], None],
        stop_callback: Callable[[], None],
        pause_callback: Callable[[], None],
        resume_callback: Callable[[], None],
        shutdown_callback: Optional[Callable[[], None]] = None,
        ros_shutdown_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        self._status_callback = status_callback
        self._start_callback = start_callback
        self._stop_callback = stop_callback
        self._pause_callback = pause_callback
        self._resume_callback = resume_callback
        self._shutdown_callback = shutdown_callback
        self._ros_shutdown_callback = ros_shutdown_callback

    def bind_session(self, session: Any) -> None:
        self._session = session

    def unbind_session(self, session: Any) -> None:
        if self._session is session:
            self._session = None

    def cancel_topic_waits(self, reason: str) -> None:
        # Called from the signal path as well as ROS callbacks. Do not acquire
        # transport/session locks here; the waiter checks this flag periodically.
        if self._topic_wait_cancel_reason is None:
            self._topic_wait_cancel_reason = reason

    def wait_for_topic_messages(self, topic_keys: Sequence[str], timeout_ms: int) -> List[str]:
        deadline = time.monotonic() + timeout_ms / 1000.0
        with self._topic_message_condition:
            initial_counts = {topic_key: self._topic_message_counts.get(topic_key, 0) for topic_key in topic_keys}
            while True:
                if self._topic_wait_cancel_reason is not None or self.is_shutdown():
                    raise TopicPrecheckCancelled(self._topic_wait_cancel_reason or "ros_shutdown")
                missing = [
                    topic_key
                    for topic_key in topic_keys
                    if self._topic_message_counts.get(topic_key, 0) <= initial_counts[topic_key]
                ]
                if not missing:
                    return []
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return missing
                self._topic_message_condition.wait(timeout=min(remaining, TOPIC_PRECHECK_CANCEL_INTERVAL_SEC))

    def start(self) -> None:
        rospy = sys.modules.get("rospy")
        if rospy is None:
            self._wait_for_ros_master()
            rospy = import_rospy()
        self._rospy = rospy
        self._status_stop.clear()
        self._subscription_stop.clear()
        if not self._shutdown_hook_registered:
            # Register before init_node: ROS can close while it is registering.
            rospy.on_shutdown(self._on_ros_shutdown)
            self._shutdown_hook_registered = True
        if self.is_shutdown():
            self._on_ros_shutdown()
            return
        if not rospy.core.is_initialized():
            self._wait_for_ros_master()
            node_name = resolve_node_name(self._ros_node_name)
            # rospy requires a base name here; __name supplies the full name
            # used by the instance lock, including an explicit YAML namespace.
            rospy.init_node(node_name.rsplit("/", 1)[-1], argv=[sys.argv[0], "__name:=" + node_name],
                            anonymous=False, disable_signals=True)
        if self.is_shutdown():
            return
        self._logger.info("starting ROS adapter node=%s subscribed_topics=%s", self._ros_node_name, sorted(self._topics))
        resolved_message_classes = self._resolve_topic_message_classes()
        self._message_classes = resolved_message_classes
        self._subscribers = []
        for topic_key, topic_config in self._topics.items():
            subscriber = self._subscribe_media(topic_key)
            self._media_subscribers[topic_key] = subscriber
            self._subscribers.append(subscriber)
        StringMsg = import_std_msgs_string()
        if self._control.control_topic:
            self._subscribers.append(rospy.Subscriber(self._control.control_topic, StringMsg, self._on_control_topic, queue_size=10))
        if self._control.status_topic:
            self._publishers["status_topic"] = rospy.Publisher(self._control.status_topic, StringMsg, queue_size=10, latch=True)
            self._status_thread = threading.Thread(target=self._status_loop, name="ros-status-publisher", daemon=True)
            self._status_thread.start()
        if self._control.status_service:
            Trigger, TriggerResponse = import_std_srvs_trigger()
            self._services.append(rospy.Service(self._control.status_service, Trigger, self._handle_status_service))
        if self._control.stop_service:
            Trigger, TriggerResponse = import_std_srvs_trigger()
            self._services.append(rospy.Service(self._control.stop_service, Trigger, self._handle_stop_service))
        if self._control.start_service:
            Trigger, TriggerResponse = import_std_srvs_trigger()
            self._services.append(rospy.Service(self._control.start_service, Trigger, self._handle_start_service))

    def is_shutdown(self) -> bool:
        return self._ros_shutdown.is_set() or (self._rospy is not None and self._rospy.is_shutdown())

    def _on_ros_shutdown(self) -> None:
        self._ros_shutdown.set()
        self._status_stop.set()
        # ROS invokes this hook before tearing down transports. Keep it short;
        # the app's control thread owns session cleanup and thread joins.
        if self._ros_shutdown_callback is not None:
            self._ros_shutdown_callback()

    def stop(self) -> None:
        self._logger.info("stopping ROS adapter")
        self._status_stop.set()
        self._subscription_stop.set()
        with self._subscription_lock:
            for key in self._topics:
                self._callback_generations[key] = self._callback_generations.get(key, 0) + 1
            subscribers, self._subscribers = self._subscribers, []
            self._media_subscribers.clear()
        if self._status_thread is not None:
            self._status_thread.join(timeout=1.0)
            self._status_thread = None
        for subscriber in subscribers:
            try:
                subscriber.unregister()
            except Exception:
                pass
        if self._reconnect_thread is not None:
            self._reconnect_thread.join(timeout=1.0)
            if self._reconnect_thread.is_alive():
                self._logger.warning("ROS subscription manager still exiting; late subscriptions will be discarded")
        while True:
            try:
                self._reconnect_queue.get_nowait()
            except queue.Empty:
                break
        for service in self._services:
            try:
                service.shutdown()
            except Exception:
                pass
        self._services = []
        for publisher in self._publishers.values():
            try:
                publisher.unregister()
            except Exception:
                pass
        self._publishers = {}

    def publish_status(self) -> str:
        snapshot = self._get_status_snapshot()
        if snapshot is None:
            return "{}"
        return json.dumps(snapshot.to_dict(), ensure_ascii=False)

    def _wait_for_ros_master(self) -> None:
        master_uri = os.environ.get("ROS_MASTER_URI") or "http://localhost:11311"
        deadline = time.monotonic() + ROS_MASTER_WAIT_TIMEOUT_SEC
        last_error: Optional[Exception] = None
        self._logger.info(
            "waiting for ROS master ROS_MASTER_URI=%s timeout_sec=%s",
            master_uri,
            ROS_MASTER_WAIT_TIMEOUT_SEC,
        )
        while True:
            remaining = deadline - time.monotonic()
            probe_timeout_sec = max(0.001, min(ROS_MASTER_PROBE_TIMEOUT_SEC, remaining))
            try:
                self._probe_ros_master(master_uri, probe_timeout_sec)
                self._logger.info("ROS master is available ROS_MASTER_URI=%s", master_uri)
                return
            except Exception as exc:
                last_error = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(ROS_MASTER_RETRY_INTERVAL_SEC, remaining))
        raise RuntimeError(
            "unable to contact ROS master within "
            f"{ROS_MASTER_WAIT_TIMEOUT_SEC:g} seconds (ROS_MASTER_URI={master_uri}); "
            "start it with 'roscore' and retry. "
            f"Last error: {last_error}"
        )

    def _probe_ros_master(self, master_uri: str, timeout_sec: float) -> None:
        proxy = ServerProxy(master_uri, transport=_TimeoutTransport(timeout_sec), allow_none=True)
        code, message, _pid = proxy.getPid(self._ros_node_name)
        if code != 1:
            raise RuntimeError(f"master getPid failed: {message}")

    def _get_status_snapshot(self) -> Optional[StatusSnapshot]:
        if self._status_callback is None:
            return None
        return self._status_callback()

    def _maybe_log_runtime_summary(self, snapshot: StatusSnapshot) -> None:
        now = time.monotonic()
        previous = self._last_runtime_summary_log_monotonic
        if previous is not None and now - previous < RUNTIME_SUMMARY_INTERVAL_SEC:
            return
        self._last_runtime_summary_log_monotonic = now
        session = self._session
        pipeline = getattr(session, "pipeline", None)
        main_source = getattr(pipeline, "main_source", None)
        received = snapshot.received_messages.get(main_source, 0) if main_source else 0
        self._logger.info(
            "runtime state=%s pipeline=%s received=%s saved=%s skipped=%s failed=%s",
            snapshot.tool_state.value,
            snapshot.current_pipeline_name,
            received,
            snapshot.samples_saved,
            snapshot.samples_skipped,
            snapshot.samples_failed,
        )

    def _resolve_topic_message_classes(self) -> Dict[str, Any]:
        resolved: Dict[str, Any] = {}
        failures = []
        for topic_key, topic_config in self._topics.items():
            try:
                resolved[topic_key] = resolve_message_class(topic_config.msg_type)
            except Exception as exc:
                failures.append(
                    f"- topic_key={topic_key} ros_topic={topic_config.topic} msg_type={topic_config.msg_type}: {exc}"
                )
        if failures:
            raise RuntimeError(
                "failed to resolve ROS message types before starting subscriptions:\n"
                + "\n".join(failures)
                + "\nEnsure required ROS packages are installed/built and source your workspace before running, for example:\n"
                + "  source /path/to/catkin_ws/devel/setup.bash\n"
                + "  source /path/to/catkin_ws/install/setup.bash"
            )
        return resolved

    def ingest_frame(self, topic_key: str, frame: FrameLike) -> None:
        session = self._session
        if session is None:
            return
        session.accept_frame(topic_key, frame)

    def _subscribe_media(self, key: str) -> Any:
        topic = self._topics[key]
        generation = self._callback_generations.get(key, 0)
        return self._rospy.Subscriber(topic.topic, self._message_classes[key],
            self._make_topic_callback(key, topic, generation),
            queue_size=topic.subscriber_queue_size, buff_size=topic.subscriber_buff_size_bytes)

    def request_input_recovery(self, session: Any, request_id: str, topic_keys: Sequence[str]) -> bool:
        """Queue one bounded asynchronous operation; never wait for ROS from control/ingress."""
        with self._subscription_lock:
            if self._subscription_stop.is_set() or self._reconnect_busy or self._session is not session:
                return False
            topics = {self._topics[key].topic for key in topic_keys}
            keys = [key for key, config in self._topics.items() if config.topic in topics]
            self._reconnect_busy = True
            try:
                if self._reconnect_thread is None or not self._reconnect_thread.is_alive():
                    self._reconnect_thread = threading.Thread(target=self._manage_subscriptions,
                        name="ros-subscription-manager", daemon=True)
                    self._reconnect_thread.start()
                self._reconnect_queue.put_nowait((session, request_id, keys))
            except Exception:
                self._reconnect_busy = False
                raise
        return True

    def _manage_subscriptions(self) -> None:
        while not self._subscription_stop.is_set():
            try:
                session, request_id, keys = self._reconnect_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            error = None
            try:
                recorder = session._raw_recorder
                if (self._session is session and not session._paused and not session._completion_requested
                        and recorder.input_recovery_ready(request_id)):
                    self._restart_inputs(session, request_id, keys)
            except Exception as exc:
                error = str(exc)
                self._logger.warning("input subscription recovery failed: %s", exc)
            finally:
                with self._subscription_lock:
                    self._reconnect_busy = False
                session._raw_recorder.inputs_recovered(request_id, error)

    def _restart_inputs(self, session: Any, request_id: str, keys: Sequence[str]) -> None:
        with self._subscription_lock:
            if self._subscription_stop.is_set():
                return
            old = []
            for key in keys:
                self._callback_generations[key] = self._callback_generations.get(key, 0) + 1
                subscriber = self._media_subscribers.get(key)
                if subscriber is not None:
                    old.append((key, subscriber))
        # rospy can wait for transports/registration; hold no recorder/session lock here.
        for _, subscriber in old:
            subscriber.unregister()
        with self._subscription_lock:
            for key, subscriber in old:
                if self._media_subscribers.get(key) is subscriber:
                    self._media_subscribers.pop(key)
                    self._subscribers.remove(subscriber)
        session._raw_recorder.inputs_reconnecting(request_id, list(keys))
        for key in keys:
            if self._subscription_stop.is_set():
                return
            subscriber = self._subscribe_media(key)
            with self._subscription_lock:
                keep = not self._subscription_stop.is_set()
                if keep:
                    self._media_subscribers[key] = subscriber
                    self._subscribers.append(subscriber)
            if not keep:
                subscriber.unregister()

    def _make_topic_callback(self, topic_key: str, topic_config: TopicConfig, generation: Optional[int] = None):
        if generation is None:
            generation = self._callback_generations.get(topic_key, 0)

        def callback(msg: Any) -> None:
            if self._subscription_stop.is_set() or generation != self._callback_generations.get(topic_key, 0):
                return
            with self._topic_message_condition:
                self._topic_message_counts[topic_key] = self._topic_message_counts.get(topic_key, 0) + 1
                self._topic_message_condition.notify_all()
            session = self._session
            if session is None:
                return
            try:
                frame = frame_from_ros_message(topic_key, topic_config.topic, topic_config.role, topic_config.sensor_name, msg)
                # Serialize the final check/admission with generation changes.
                # No ROS transport operation runs while holding this lock.
                with self._subscription_lock:
                    if (self._session is session and not self._subscription_stop.is_set()
                            and generation == self._callback_generations.get(topic_key, 0)):
                        session.accept_frame(topic_key, frame)
            except Exception as exc:
                self._logger.exception("failed to ingest ROS message topic_key=%s ros_topic=%s", topic_key, topic_config.topic)
                if self._session is session and generation == self._callback_generations.get(topic_key, 0):
                    if getattr(session, "_raw_recorder", None) is not None:
                        session._raw_recording_failed(exc)
                    else:
                        session.metrics.error()
                    session.status_manager.update_metrics(session.metrics.metrics)

        return callback

    def _status_loop(self) -> None:
        if "status_topic" not in self._publishers:
            return
        StringMsg = import_std_msgs_string()
        publisher = self._publishers["status_topic"]
        while not self._status_stop.is_set() and not self.is_shutdown():
            msg = StringMsg()
            snapshot = self._get_status_snapshot()
            msg.data = "{}" if snapshot is None else json.dumps(snapshot.to_dict(), ensure_ascii=False)
            try:
                publisher.publish(msg)
            except Exception:
                if not self._status_stop.is_set() and not self.is_shutdown():
                    self._logger.exception("failed to publish ROS status")
                return
            if snapshot is not None:
                self._maybe_log_runtime_summary(snapshot)
            self._status_stop.wait(0.5)

    def _on_control_topic(self, msg: Any) -> None:
        payload = getattr(msg, "data", "")
        try:
            command = json.loads(str(payload))
        except (TypeError, json.JSONDecodeError):
            self._logger.warning("ignoring invalid ROS control payload: expected JSON object")
            return
        if not isinstance(command, dict):
            self._logger.warning("ignoring invalid ROS control payload: expected JSON object")
            return
        command_name = command.get("command")
        if command_name not in {"start", "stop", "pause", "resume", "shutdown"}:
            self._logger.warning("ignoring invalid ROS control command=%r", command_name)
            return
        if command_name == "start":
            if self._start_callback is None:
                return
            pipeline_name = command.get("pipeline")
            if not isinstance(pipeline_name, str) or not pipeline_name.strip():
                self._logger.warning("ignoring start control command without non-empty pipeline")
                return
            self._start_callback(pipeline_name.strip())
            return
        if command_name == "stop":
            if self._stop_callback is not None:
                self._stop_callback()
            return
        if command_name == "pause":
            if self._pause_callback is not None:
                self._pause_callback()
            return
        if command_name == "resume":
            if self._resume_callback is not None:
                self._resume_callback()
            return
        if command_name == "shutdown":
            if self._shutdown_callback is not None:
                self._shutdown_callback()

    def _handle_status_service(self, _request: Any):
        _Trigger, TriggerResponse = import_std_srvs_trigger()
        return TriggerResponse(success=True, message=self.publish_status())

    def _handle_stop_service(self, _request: Any):
        _Trigger, TriggerResponse = import_std_srvs_trigger()
        if self._stop_callback is not None:
            self._stop_callback()
        return TriggerResponse(success=True, message="stopping")

    def _handle_start_service(self, _request: Any):
        _Trigger, TriggerResponse = import_std_srvs_trigger()
        if self._start_callback is not None:
            self._start_callback("")
        return TriggerResponse(success=True, message="starting")
