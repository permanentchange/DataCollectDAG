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


from pathlib import Path
import sys

ROS_PYTHON_PATH = Path("/opt/ros/noetic/lib/python3/dist-packages")
STANDARD_MSG_ROOT = Path("/opt/ros/noetic/share")


class MessageDefinitionNotFoundError(FileNotFoundError):
    pass


def ensure_ros_python_path() -> None:
    ros_python = str(ROS_PYTHON_PATH)
    if ros_python not in sys.path and ROS_PYTHON_PATH.exists():
        sys.path.append(ros_python)


def resolve_message_definition_path(msg_type: str) -> Path:
    package, name = msg_type.split("/", 1)
    default_path = STANDARD_MSG_ROOT / package / "msg" / f"{name}.msg"
    if default_path.exists():
        return default_path
    package_root = _resolve_ros_package_path(package, msg_type)
    msg_path = package_root / "msg" / f"{name}.msg"
    if msg_path.exists():
        return msg_path
    raise MessageDefinitionNotFoundError(
        f"message definition not found for {msg_type}: ROS package '{package}' was found at {package_root}, "
        f"but message file was missing: {msg_path}. Rebuild/install the package and source its setup.bash before running data_collect_dag."
    )


def _resolve_ros_package_path(package: str, msg_type: str) -> Path:
    try:
        import rospkg
    except Exception as exc:
        raise MessageDefinitionNotFoundError(
            f"message definition not found for {msg_type}: rospkg is unavailable ({exc}). "
            "Install runtime dependencies and source the ROS environment before running data_collect_dag."
        ) from exc
    try:
        return Path(rospkg.RosPack().get_path(package))
    except rospkg.ResourceNotFound as exc:
        raise MessageDefinitionNotFoundError(
            f"message definition not found for {msg_type}: ROS package '{package}' was not found. "
            "Install/build the package and source its setup.bash before running data_collect_dag."
        ) from exc


def select_ros_version(version=None) -> int:
    """Offline selection; never import either middleware."""
    value = version if version is not None else os.environ.get("ROS_VERSION")
    if value is None:
        value = {"noetic": 1, "humble": 2}.get(os.environ.get("ROS_DISTRO"))
    if value is None:
        value = 1 if sys.version_info[:2] == (3, 8) else 2
    if isinstance(value, bool) or str(value) not in ("1", "2"):
        raise ValueError("ROS version must be 1 or 2")
    return int(value)


def validate_runtime(version=None) -> int:
    version = select_ros_version(version)
    distro, python = {1: ("noetic", (3, 8)), 2: ("humble", (3, 10))}[version]
    if (os.environ.get("ROS_VERSION") != str(version)
            or os.environ.get("ROS_DISTRO") != distro or sys.version_info[:2] != python):
        raise RuntimeError(f"ROS{version} requires Python {python[0]}.{python[1]}; source /opt/ros/{distro}/setup.bash and activate its Python environment")
    return version
