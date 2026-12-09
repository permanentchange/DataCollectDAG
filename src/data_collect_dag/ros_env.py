from __future__ import annotations

from contextlib import contextmanager
import importlib
import os
import re
from typing import Any, Iterator, TYPE_CHECKING

if TYPE_CHECKING:
    from data_collect_dag.models import TopicConfig


def import_ros_module(name: str):
    try:
        if os.environ.get("ROS_DISTRO") != "humble":
            raise ImportError("ROS_DISTRO is not humble")
        return importlib.import_module(name)
    except (ImportError, OSError) as exc:
        raise RuntimeError(
            f"cannot load {name}: {exc}. Source /opt/ros/humble/setup.bash and any "
            "message workspace, then use the system Python 3.10 environment."
        ) from exc


def resolve_domain_id() -> int:
    value = os.environ.get("ROS_DOMAIN_ID", "").strip() or "0"
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError("ROS_DOMAIN_ID must be a non-negative integer")
    return int(value)


def create_context(domain_id: int):
    rclpy = import_ros_module("rclpy")
    from rclpy.context import Context
    from rclpy.signals import SignalHandlerOptions

    context = Context()
    rclpy.init(args=[], context=context, domain_id=domain_id, signal_handler_options=SignalHandlerOptions.NO)
    return context


@contextmanager
def ros_node(name: str) -> Iterator:
    rclpy = import_ros_module("rclpy")
    context = create_context(resolve_domain_id())
    try:
        node = rclpy.create_node(name, context=context, use_global_arguments=False)
        try:
            yield node
        finally:
            node.destroy_node()
    finally:
        context.try_shutdown()


def qos_profile(depth: int, reliability: str, durability: str):
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, LivelinessPolicy, QoSProfile, ReliabilityPolicy

    return QoSProfile(
        history=HistoryPolicy.KEEP_LAST,
        depth=depth,
        reliability=ReliabilityPolicy[reliability.upper()],
        durability=DurabilityPolicy[durability.upper()],
        liveliness=LivelinessPolicy.AUTOMATIC,
    )


def control_qos():
    return qos_profile(10, "reliable", "volatile")


def status_qos():
    return qos_profile(1, "reliable", "transient_local")


def missing_topic_reason(node: Any, topic: TopicConfig) -> str:
    from rclpy.qos import QoSCompatibility, qos_check_compatible

    endpoints = node.get_publishers_info_by_topic(node.resolve_topic_name(topic.topic))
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
