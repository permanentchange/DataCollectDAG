from __future__ import annotations

from contextlib import contextmanager
import importlib
import os
import re
from typing import Iterator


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
