from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from data_collect_dag.instance_guard import resolve_node_name
from data_collect_dag.media_cdr import STANDARD_MEDIA, read_standard_media
from data_collect_dag.models import FrameLike, StatusSnapshot, TopicConfig
from data_collect_dag.ros_env import control_qos, create_context, import_ros_module, qos_profile, resolve_domain_id, status_qos
from data_collect_dag.ros_messages import deserialize_message, frame_from_ros_message, resolve_message_class


RUNTIME_SUMMARY_INTERVAL_SEC = 1.0
TOPIC_PRECHECK_CANCEL_INTERVAL_SEC = 0.1


class TopicPrecheckCancelled(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"topic precheck cancelled: {reason}")
        self.reason = reason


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
        self._media_subscribers: Dict[str, Any] = {}
        self._message_classes: Dict[str, Any] = {}
        self._subscription_lock = threading.RLock()
        self._subscription_stop = threading.Event()
        self._callback_generations: Dict[str, int] = {}
        self._reconnect_busy = False
        self._context = None
        self._node = None
        self._executor = None
        self._executor_thread: Optional[threading.Thread] = None
        self._executor_actions: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._status_publisher = None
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
        retained = {key for key in topic_keys if self._topics[key].qos.durability == "transient_local"}
        fresh = set()
        probes = []
        probe_errors = []

        def mark_fresh(key: str, _message: Any) -> None:
            if self._media_subscribers[key].get_publisher_count() == 0:
                return
            with self._topic_message_condition:
                fresh.add(key)
                self._topic_message_condition.notify_all()

        def start_probes() -> None:
            try:
                for key in retained:
                    topic = self._topics[key]
                    probes.append(self._node.create_subscription(
                        self._message_classes[key], topic.topic,
                        lambda message, key=key: mark_fresh(key, message),
                        qos_profile(topic.qos.depth, topic.qos.reliability, "volatile"),
                    ))
            except Exception as exc:
                with self._topic_message_condition:
                    probe_errors.append(exc)
                    self._topic_message_condition.notify_all()

        def stop_probes() -> None:
            for probe in probes:
                self._node.destroy_subscription(probe)

        with self._topic_message_condition:
            initial_counts = {key: self._topic_message_counts[key] for key in topic_keys}
        if retained:
            self._enqueue_executor_action(start_probes)
        try:
            with self._topic_message_condition:
                while True:
                    if self._topic_wait_cancel_reason is not None or self.is_shutdown():
                        raise TopicPrecheckCancelled(self._topic_wait_cancel_reason or "ros_shutdown")
                    if probe_errors:
                        raise RuntimeError(f"could not create volatile precheck subscription: {probe_errors[0]}")
                    missing = [
                        key for key in topic_keys if
                        (key not in fresh if key in retained else self._topic_message_counts[key] <= initial_counts[key])
                    ]
                    if not missing:
                        return []
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._topic_message_condition.wait(timeout=min(remaining, TOPIC_PRECHECK_CANCEL_INTERVAL_SEC))
            return [f"{key} ({self._precheck_diagnosis(key)})" for key in missing]
        finally:
            if retained:
                self._enqueue_executor_action(stop_probes)

    def _precheck_diagnosis(self, key: str) -> str:
        from rclpy.qos import QoSCompatibility, qos_check_compatible

        topic = self._topics[key]
        endpoints = self._node.get_publishers_info_by_topic(self._node.resolve_topic_name(topic.topic))
        if not endpoints:
            return "no publisher discovered"
        matching = [ep for ep in endpoints if ep.topic_type == topic.msg_type]
        if not matching:
            offered = ", ".join(sorted({ep.topic_type for ep in endpoints}))
            return f"message type mismatch: expected {topic.msg_type}, discovered {offered}"
        requested = qos_profile(topic.qos.depth, topic.qos.reliability, topic.qos.durability)
        results = [qos_check_compatible(ep.qos_profile, requested) for ep in matching]
        if all(level == QoSCompatibility.ERROR for level, _ in results):
            return "incompatible QoS: " + ", ".join(sorted({reason for _, reason in results}))
        return "no new message"

    def start(self) -> None:
        rclpy = import_ros_module("rclpy")
        from rclpy.clock import Clock, ClockType
        from rclpy.executors import SingleThreadedExecutor
        from std_msgs.msg import String
        from std_srvs.srv import Trigger

        self._context = create_context(resolve_domain_id())
        namespace, name = resolve_node_name(self._ros_node_name).rsplit("/", 1)
        self._node = rclpy.create_node(
            name, namespace=namespace or "/", context=self._context, use_global_arguments=False,
        )
        self._context.on_shutdown(self._on_ros_shutdown)
        self._executor = SingleThreadedExecutor(context=self._context)
        self._executor.add_node(self._node)
        self._message_classes = self._resolve_topic_message_classes()
        for key in self._topics:
            self._media_subscribers[key] = self._subscribe_media(key)
        if self._control.control_topic:
            self._node.create_subscription(String, self._control.control_topic, self._on_control_topic, control_qos())
        if self._control.status_topic:
            self._status_publisher = self._node.create_publisher(String, self._control.status_topic, status_qos())
            self._publish_status_message()
            self._node.create_timer(0.5, self._publish_status_message, clock=Clock(clock_type=ClockType.STEADY_TIME))
        for name, callback in (
            (self._control.status_service, self._handle_status_service),
            (self._control.stop_service, self._handle_stop_service),
            (self._control.start_service, self._handle_start_service),
        ):
            if name:
                self._node.create_service(Trigger, name, callback)
        self._executor_thread = threading.Thread(target=self._spin, name="ros-executor", daemon=True)
        self._executor_thread.start()

    def _enqueue_executor_action(self, action: Callable[[], None]) -> None:
        self._executor_actions.put(action)
        self._executor.wake()

    def _spin(self) -> None:
        try:
            while not self._subscription_stop.is_set() and self._context.ok():
                while not self._subscription_stop.is_set():
                    try:
                        action = self._executor_actions.get_nowait()
                    except queue.Empty:
                        break
                    action()
                if not self._subscription_stop.is_set():
                    self._executor.spin_once(timeout_sec=0.1)
        except Exception:
            if not self._subscription_stop.is_set() and self._context.ok():
                self._logger.exception("ROS executor failed")
                self._on_ros_shutdown()

    def is_shutdown(self) -> bool:
        return self._ros_shutdown.is_set() or (self._context is not None and not self._context.ok())

    def _on_ros_shutdown(self) -> None:
        if not self._ros_shutdown.is_set() and not self._subscription_stop.is_set():
            self._ros_shutdown.set()
            if self._ros_shutdown_callback is not None:
                self._ros_shutdown_callback()

    def stop(self) -> None:
        self._subscription_stop.set()
        if self._executor_thread is not None and self._executor_thread.ident is not None:
            self._executor.wake()
            self._executor_thread.join(timeout=5.0)
            if self._executor_thread.is_alive():
                raise RuntimeError("ROS executor did not stop within 5 seconds")
            self._executor_thread = None
        if self._executor is not None:
            self._executor.shutdown(timeout_sec=1.0)
            self._executor = None
        try:
            if self._node is not None:
                self._node.destroy_node()
                self._node = None
        finally:
            if self._context is not None:
                self._context.try_shutdown()
                self._context = None

    def publish_status(self) -> str:
        snapshot = self._get_status_snapshot()
        if snapshot is None:
            return "{}"
        return json.dumps(snapshot.to_dict(), ensure_ascii=False)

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
                + "  source /path/to/ros2_ws/install/setup.bash\n"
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
        qos = topic.qos
        events = import_ros_module("rclpy.qos_event")

        def lost(event) -> None:
            session = self._session
            if session is not None and session.wants_frame(key):
                session.metrics.count(f"dds_message_lost/{key}", event.total_count_change)

        args = (self._message_classes[key], topic.topic, self._make_topic_callback(key, topic, generation),
                qos_profile(qos.depth, qos.reliability, qos.durability))
        raw = STANDARD_MEDIA.get(topic.role) == topic.msg_type
        try:
            return self._node.create_subscription(*args, raw=raw,
                                                  event_callbacks=events.SubscriptionEventCallbacks(message_lost=lost))
        except events.UnsupportedEventTypeError:
            self._logger.debug("middleware does not expose message-lost events topic=%s", topic.topic)
            return self._node.create_subscription(*args, raw=raw)

    def request_input_recovery(self, session: Any, topic_keys: Sequence[str]) -> bool:
        """Queue one asynchronous recovery on the executor thread."""
        with self._subscription_lock:
            if self._subscription_stop.is_set() or self._reconnect_busy or self._session is not session:
                return False
            topics = {self._topics[key].topic for key in topic_keys}
            keys = [key for key, config in self._topics.items() if config.topic in topics]
            self._reconnect_busy = True
        self._enqueue_executor_action(lambda: self._recover_inputs(session, keys))
        return True

    def _recover_inputs(self, session: Any, keys: Sequence[str]) -> None:
        errors = []
        try:
            if self._session is session and session.recovery_ready():
                for key in keys:
                    if self._subscription_stop.is_set() or self._session is not session:
                        break
                    try:
                        self._restart_input(key)
                    except Exception as exc:
                        errors.append(f"{key}: {exc}")
        except Exception as exc:
            errors.append(str(exc))
        finally:
            with self._subscription_lock:
                self._reconnect_busy = False
            error = ", ".join(errors) or None
            if error:
                self._logger.warning("input subscription recovery failed: %s", error)
            session.inputs_recovered(error)

    def _restart_input(self, key: str) -> None:
        generation = self._callback_generations.get(key, 0)
        self._callback_generations[key] = generation + 1
        try:
            replacement = self._subscribe_media(key)
        except Exception:
            self._callback_generations[key] = generation
            raise
        old = self._media_subscribers.get(key)
        self._media_subscribers[key] = replacement
        if old is not None:
            self._node.destroy_subscription(old)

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
            if session is None or not session.wants_frame(topic_key):
                return
            try:
                if isinstance(msg, bytes) and STANDARD_MEDIA.get(topic_config.role) == topic_config.msg_type:
                    msg = read_standard_media(topic_config.role, msg) or deserialize_message(topic_config.msg_type, msg)
                frame = frame_from_ros_message(
                    topic_key, topic_config.topic, topic_config.role, topic_config.sensor_name, msg,
                    topic_config.speed_field, topic_config.speed_unit,
                )
                # Serialize the final check/admission with generation changes.
                # No ROS transport operation runs while holding this lock.
                with self._subscription_lock:
                    if (self._session is session and not self._subscription_stop.is_set()
                            and generation == self._callback_generations.get(topic_key, 0)):
                        session.accept_frame(topic_key, frame)
            except Exception as exc:
                self._logger.exception("failed to ingest ROS message topic_key=%s ros_topic=%s", topic_key, topic_config.topic)
                if self._session is session and generation == self._callback_generations.get(topic_key, 0):
                    session.metrics.error()
                    session.metrics.count(f"invalid_input/{topic_key}")
                    session.status_manager.update_metrics(session.metrics.metrics)

        return callback

    def _publish_status_message(self) -> None:
        from std_msgs.msg import String

        session = self._session
        if session is not None:
            session.status_manager.update_metrics(session.metrics.metrics)
        snapshot = self._get_status_snapshot()
        payload = {} if snapshot is None else snapshot.to_dict()
        self._status_publisher.publish(String(data=json.dumps(payload, ensure_ascii=False)))
        if snapshot is not None:
            self._maybe_log_runtime_summary(snapshot)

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

    def _handle_status_service(self, _request: Any, response: Any) -> Any:
        response.success = True
        response.message = self.publish_status()
        return response

    def _handle_stop_service(self, _request: Any, response: Any) -> Any:
        if self._stop_callback is not None:
            self._stop_callback()
        response.success = True
        response.message = "stopping"
        return response

    def _handle_start_service(self, _request: Any, response: Any) -> Any:
        if self._start_callback is not None:
            self._start_callback("")
        response.success = True
        response.message = "starting"
        return response
