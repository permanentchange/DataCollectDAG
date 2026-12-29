from __future__ import annotations

import json
import logging
import queue
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from data_collect_dag.instance_guard import resolve_node_name
from data_collect_dag.media_cdr import STANDARD_MEDIA, read_standard_media
from data_collect_dag.models import FrameLike, StatusSnapshot, TopicConfig
from data_collect_dag.ros_env import control_qos, create_context, import_ros_module, qos_profile, resolve_domain_id, status_qos
from data_collect_dag.ros_messages import deserialize_message, frame_from_ros_message, resolve_message_class


RUNTIME_SUMMARY_INTERVAL_SEC = 1.0
POSE_ROLES = frozenset({"localization", "odometry"})


class StartupCancelled(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"startup cancelled: {reason}")
        self.reason = reason


class RosAdapter:
    def __new__(cls, topics, ros_node_name, control):
        if cls is RosAdapter and topics and all("/msg/" not in topic.msg_type for topic in topics.values()):
            from data_collect_dag.ros1_adapter import RosAdapter as Ros1Adapter
            return Ros1Adapter(topics, ros_node_name, control)
        return super().__new__(cls)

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
        self._pose_node = None
        self._pose_executor = None
        self._pose_executor_thread: Optional[threading.Thread] = None
        self._pose_executor_actions: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._suspended_pose_sources = set()
        self._status_publisher = None
        self._last_runtime_summary_log_monotonic: Optional[float] = None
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
        with self._subscription_lock:
            self._session = session

    def unbind_session(self, session: Any) -> None:
        with self._subscription_lock:
            if self._session is session:
                self._session = None
        for key in tuple(self._suspended_pose_sources):
            self._set_pose_subscription(key, enabled=True)

    def _set_pose_subscription(self, key: str, *, enabled: bool) -> None:
        if self._subscription_stop.is_set():
            return
        done = threading.Event()
        cancelled = threading.Event()
        errors = []

        def change() -> None:
            try:
                if cancelled.is_set():
                    return
                if enabled:
                    self._media_subscribers[key] = self._subscribe_media(key)
                    self._suspended_pose_sources.discard(key)
                else:
                    with self._subscription_lock:
                        self._callback_generations[key] = self._callback_generations.get(key, 0) + 1
                    old = self._media_subscribers.pop(key, None)
                    self._suspended_pose_sources.add(key)
                    if old is not None:
                        self._input_node(key).destroy_subscription(old)
            except Exception as exc:
                errors.append(exc)
            finally:
                done.set()

        self._enqueue_executor_action(change, pose=True)
        if not done.wait(5.0):
            cancelled.set()
            raise TimeoutError("pose subscription change timed out")
        if errors:
            raise errors[0]

    def create_localization_writer(self, session: Any, root: Path, capacity: int, key: str) -> Any:
        # Offline frame injection and ROS1 retain the in-process writer.
        if self._context is None:
            return None
        from data_collect_dag.pose_process import PoseProcessWriter

        consumers = [node for node in session.pipeline.nodes_by_id.values() if node.node_type != "record_group"]
        needs_cache = any(
            key in {node.config.get(field) for field in ("source", "pose_source", "localization_source")}
            or key in (node.config.get("sources") or [])
            or (node.node_type == "pointcloud_motion_compensation"
                and "localization_source" not in node.config and key == "localization")
            for node in consumers
        )
        if not needs_cache:
            self._set_pose_subscription(key, enabled=False)
        node_name = resolve_node_name(self._ros_node_name)
        spec = self._topics[key]
        topic_name = spec.topic
        if topic_name.startswith("~/"):
            topic_name = node_name + topic_name[1:]
        elif not topic_name.startswith("/"):
            topic_name = node_name.rpartition("/")[0] + "/" + topic_name
        writer = PoseProcessWriter(session, root, capacity, replace(spec, topic=topic_name),
                                   node_name + "_pose_recording", resolve_domain_id())
        writer.needs_cache = needs_cache
        return writer

    def start(self) -> None:
        try:
            self._start_runtime()
        except BaseException:
            try:
                self.stop()
            except Exception:
                self._logger.exception("failed to clean up ROS adapter startup")
            raise

    def _start_runtime(self) -> None:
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
        if any(topic.role in POSE_ROLES for topic in self._topics.values()):
            self._pose_node = rclpy.create_node(
                name + "_pose", namespace=namespace or "/", context=self._context, use_global_arguments=False,
            )
            self._pose_executor = SingleThreadedExecutor(context=self._context)
            self._pose_executor.add_node(self._pose_node)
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
        if self._pose_executor is not None:
            self._pose_executor_thread = threading.Thread(
                target=self._spin, args=(True,), name="ros-pose-executor", daemon=True,
            )
            self._pose_executor_thread.start()

    def _enqueue_executor_action(self, action: Callable[[], None], pose: bool = False) -> None:
        actions = self._pose_executor_actions if pose else self._executor_actions
        executor = self._pose_executor if pose else self._executor
        actions.put(action)
        executor.wake()

    def _spin(self, pose: bool = False) -> None:
        executor = self._pose_executor if pose else self._executor
        actions = self._pose_executor_actions if pose else self._executor_actions
        try:
            while not self._subscription_stop.is_set() and self._context.ok():
                while not self._subscription_stop.is_set():
                    try:
                        action = actions.get_nowait()
                    except queue.Empty:
                        break
                    action()
                if not self._subscription_stop.is_set():
                    executor.spin_once(timeout_sec=0.1)
        except Exception:
            if not self._subscription_stop.is_set() and self._context.ok():
                self._logger.exception("ROS %sexecutor failed", "pose " if pose else "")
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
        errors = []
        prefixes = ("", "pose_")
        for prefix in prefixes:
            executor = getattr(self, f"_{prefix}executor")
            if executor is not None:
                try:
                    executor.wake()
                except Exception as exc:
                    errors.append(f"{prefix}executor wake: {exc}")
        deadline = time.monotonic() + 5.0
        for prefix in prefixes:
            thread = getattr(self, f"_{prefix}executor_thread")
            if thread is not None and thread.ident is not None:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
                if thread.is_alive():
                    errors.append(f"ROS {prefix}executor did not stop within 5 seconds")
                    continue
            setattr(self, f"_{prefix}executor_thread", None)
            executor = getattr(self, f"_{prefix}executor")
            if executor is not None:
                try:
                    if not executor.shutdown(timeout_sec=1.0):
                        errors.append(f"ROS {prefix}executor shutdown timed out")
                        continue
                    setattr(self, f"_{prefix}executor", None)
                except Exception as exc:
                    errors.append(f"{prefix}executor shutdown: {exc}")
                    continue
            node = getattr(self, f"_{prefix}node")
            if node is not None:
                try:
                    node.destroy_node()
                    setattr(self, f"_{prefix}node", None)
                except Exception as exc:
                    errors.append(f"{prefix}node destruction: {exc}")
        if self._context is not None:
            try:
                self._context.try_shutdown()
                if self._executor is None and self._pose_executor is None:
                    self._context = None
            except Exception as exc:
                errors.append(f"ROS context shutdown: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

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

    def _input_node(self, key: str) -> Any:
        return self._pose_node if self._topics[key].role in POSE_ROLES else self._node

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
        node = self._input_node(key)
        try:
            return node.create_subscription(*args, raw=raw,
                                            event_callbacks=events.SubscriptionEventCallbacks(message_lost=lost))
        except events.UnsupportedEventTypeError:
            self._logger.debug("middleware does not expose message-lost events topic=%s", topic.topic)
            return node.create_subscription(*args, raw=raw)

    def request_input_recovery(self, session: Any, topic_keys: Sequence[str]) -> bool:
        """Recover each subscription on its owning executor, then report once."""
        with self._subscription_lock:
            if self._subscription_stop.is_set() or self._reconnect_busy or self._session is not session:
                return False
            topics = {self._topics[key].topic for key in topic_keys}
            keys = [key for key, config in self._topics.items() if config.topic in topics]
            self._reconnect_busy = True
        groups = {pose: [key for key in keys if (self._topics[key].role in POSE_ROLES) == pose]
                  for pose in (False, True)}
        groups = {pose: keys for pose, keys in groups.items() if keys}
        pending = max(1, len(groups))
        errors = []

        def complete(failures: List[str]) -> None:
            nonlocal pending
            with self._subscription_lock:
                errors.extend(failures)
                pending -= 1
                if pending:
                    return
                self._reconnect_busy = False
            error = ", ".join(errors) or None
            if error:
                self._logger.warning("input subscription recovery failed: %s", error)
            session.inputs_recovered(error)

        if not groups:
            complete([])
        for pose, keys in groups.items():
            self._enqueue_executor_action(
                lambda keys=keys: self._recover_inputs(session, keys, complete), pose=pose,
            )
        return True

    def _recover_inputs(self, session: Any, keys: Sequence[str], complete: Callable[[List[str]], None]) -> None:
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
            complete(errors)

    def _restart_input(self, key: str) -> None:
        if key in self._suspended_pose_sources:
            return
        with self._subscription_lock:
            generation = self._callback_generations.get(key, 0)
            self._callback_generations[key] = generation + 1
        try:
            replacement = self._subscribe_media(key)
        except Exception:
            with self._subscription_lock:
                self._callback_generations[key] = generation
            raise
        old = self._media_subscribers.get(key)
        self._media_subscribers[key] = replacement
        if old is not None:
            self._input_node(key).destroy_subscription(old)

    def _make_topic_callback(self, topic_key: str, topic_config: TopicConfig, generation: Optional[int] = None):
        if generation is None:
            generation = self._callback_generations.get(topic_key, 0)

        def callback(msg: Any) -> None:
            if self._subscription_stop.is_set() or generation != self._callback_generations.get(topic_key, 0):
                return
            session = self._session
            if session is None or not session.wants_frame(topic_key):
                return
            recording = getattr(session, "recording", None)
            delegated = (recording is not None and topic_key == recording.pose_source
                         and getattr(recording.localization, "external", False))
            metric_key = f"dag_pose/{topic_key}" if delegated else topic_key
            started = time.monotonic()
            dispatch_wait = None
            try:
                if isinstance(msg, bytes) and STANDARD_MEDIA.get(topic_config.role) == topic_config.msg_type:
                    msg = read_standard_media(topic_config.role, msg) or deserialize_message(topic_config.msg_type, msg)
                frame = frame_from_ros_message(
                    topic_key, topic_config.topic, topic_config.role, topic_config.sensor_name, msg,
                    topic_config.speed_field, topic_config.speed_unit,
                )
                # Serialize the final check/admission with generation changes.
                # No ROS transport operation runs while holding this lock.
                waiting = time.monotonic()
                with self._subscription_lock:
                    dispatch_wait = time.monotonic() - waiting
                    if (self._session is session and not self._subscription_stop.is_set()
                            and generation == self._callback_generations.get(topic_key, 0)):
                        session.accept_frame(topic_key, frame)
            except Exception as exc:
                self._logger.exception("failed to ingest ROS message topic_key=%s ros_topic=%s", topic_key, topic_config.topic)
                if self._session is session and generation == self._callback_generations.get(topic_key, 0):
                    session.metrics.error()
                    session.metrics.count(f"invalid_input/{metric_key}")
                    session.status_manager.update_metrics(session.metrics.metrics)
            finally:
                session.metrics.duration(f"ros_callback/{metric_key}", time.monotonic() - started)
                if dispatch_wait is not None:
                    session.metrics.duration(f"ros_dispatch_lock_wait/{metric_key}", dispatch_wait)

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
