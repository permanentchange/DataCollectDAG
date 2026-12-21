from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional
from uuid import uuid4

from data_collect_dag.ros_env import control_qos, ros_node, status_qos


DEFAULT_CONTROL_TOPIC = "/data_collect/control"
DEFAULT_STATUS_TOPIC = "/data_collect/status"
DEFAULT_TIMEOUT_SEC = 5.0


def format_status(snapshot: Dict[str, Any]) -> str:
    free = snapshot.get("disk_free_gb")
    rows = [
        ("State", snapshot["tool_state"]),
        ("Pipeline", snapshot.get("current_pipeline_name")),
        ("Session", snapshot.get("current_session_id")),
        ("Saved", snapshot.get("samples_saved", 0)),
        ("Skipped", snapshot.get("samples_skipped", 0)),
        ("Failed", snapshot.get("samples_failed", 0)),
        ("Disk Free", f"{free:g} GB" if free is not None else None),
        ("Last Error", snapshot.get("last_error")),
    ]
    return "\n".join(f"{label + ':':<13}{value}" for label, value in rows)


def run_control_command(
    command: str,
    pipeline_name: Optional[str] = None,
    *,
    control_topic: str = DEFAULT_CONTROL_TOPIC,
    status_topic: str = DEFAULT_STATUS_TOPIC,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> None:
    """Send one command or print one existing status snapshot; no runtime import."""
    from data_collect_dag.ros_env import select_ros_version, validate_runtime
    if select_ros_version() == 1:
        validate_runtime(1)
        from data_collect_dag.ros1_control_client import run_control_command as send
        return send(command, pipeline_name, control_topic=control_topic, status_topic=status_topic, timeout=timeout)
    deadline = time.monotonic() + timeout
    with ros_node(f"data_collect_dag_cli_{uuid4().hex}") as node:
        from rclpy.duration import Duration
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.qos import DurabilityPolicy, ReliabilityPolicy
        from std_msgs.msg import String

        if command == "status":
            result = []
            errors = []

            def receive(message: Any) -> None:
                try:
                    payload = json.loads(message.data)
                    if not isinstance(payload, dict) or payload.get("tool_state") not in ("IDLE", "RUNNING", "PAUSED"):
                        raise ValueError("expected a StatusSnapshot JSON object")
                    result.append(format_status(payload))
                except (ValueError, TypeError) as exc:
                    errors.append(str(exc))

            node.create_subscription(String, status_topic, receive, status_qos())
            executor = SingleThreadedExecutor(context=node.context)
            executor.add_node(node)
            try:
                while not result and node.context.ok() and time.monotonic() < deadline:
                    executor.spin_once(timeout_sec=max(0.0, deadline - time.monotonic()))
            finally:
                executor.shutdown(timeout_sec=1.0)
            if result:
                print(result[0])
                return
            if errors:
                raise RuntimeError(f"invalid status from {status_topic}: {errors[-1]}")
            raise RuntimeError(f"no running collection program publishing {status_topic} within {timeout:g} seconds")

        qos = control_qos()
        endpoint = node.create_publisher(String, control_topic, qos)
        resolved_topic = node.resolve_topic_name(control_topic)
        while node.context.ok() and time.monotonic() < deadline:
            if endpoint.get_subscription_count() and any(
                info.topic_type == "std_msgs/msg/String"
                and info.qos_profile.reliability == ReliabilityPolicy.RELIABLE
                and info.qos_profile.durability != DurabilityPolicy.TRANSIENT_LOCAL
                for info in node.get_subscriptions_info_by_topic(resolved_topic)
            ):
                break
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        else:
            raise RuntimeError(f"no collection control subscriber on {control_topic} within {timeout:g} seconds")
        payload = {"command": command}
        if command == "start":
            payload["pipeline"] = pipeline_name
        endpoint.publish(String(data=json.dumps(payload, separators=(",", ":"))))
        remaining = max(0.0, deadline - time.monotonic())
        if not endpoint.wait_for_all_acked(Duration(seconds=remaining)):
            raise RuntimeError(f"control delivery acknowledgement timed out on {control_topic}")
        print(f"command sent: {command}; execution is asynchronous, check status for the result")
