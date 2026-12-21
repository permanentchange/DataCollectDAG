"""Lazy Noetic message loading, including sourced custom .msg definitions."""
from __future__ import annotations

import re
import threading
from typing import Any, Dict, List, Set

from data_collect_dag.ros_env import ensure_ros_python_path, resolve_message_definition_path


BUILTIN_TYPES = {
    "bool",
    "byte",
    "char",
    "int8",
    "uint8",
    "int16",
    "uint16",
    "int32",
    "uint32",
    "int64",
    "uint64",
    "float32",
    "float64",
    "string",
    "time",
    "duration",
}

_MESSAGE_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()


def import_rospy():
    ensure_ros_python_path()
    import rospy  # type: ignore

    return rospy


def import_std_msgs_string():
    ensure_ros_python_path()
    from std_msgs.msg import String  # type: ignore

    return String


def import_std_srvs_trigger():
    ensure_ros_python_path()
    from std_srvs.srv import Trigger, TriggerResponse  # type: ignore

    return Trigger, TriggerResponse


def resolve_message_class(msg_type: str):
    with _CACHE_LOCK:
        if msg_type in _MESSAGE_CACHE:
            return _MESSAGE_CACHE[msg_type]
    ensure_ros_python_path()
    try:
        import roslib.message  # type: ignore

        msg_cls = roslib.message.get_message_class(msg_type)
    except Exception:
        msg_cls = None
    if msg_cls is None:
        msg_cls = _generate_dynamic_message_class(msg_type)
    with _CACHE_LOCK:
        _MESSAGE_CACHE[msg_type] = msg_cls
    return msg_cls


def deserialize_message(msg_type: str, serialized: bytes):
    message_class = resolve_message_class(msg_type)
    msg = message_class()
    msg.deserialize(serialized)
    return msg


def _generate_dynamic_message_class(msg_type: str):
    ensure_ros_python_path()
    import genpy.dynamic  # type: ignore

    msg_cat = _build_message_cat(msg_type)
    generated = genpy.dynamic.generate_dynamic(msg_type, msg_cat)
    return generated[msg_type]


def _build_message_cat(msg_type: str) -> str:
    seen: Set[str] = set()
    ordered: List[str] = []

    def visit(current_type: str) -> None:
        if current_type in seen:
            return
        seen.add(current_type)
        for dependency in _direct_dependencies(current_type):
            visit(dependency)
        ordered.append(current_type)

    visit(msg_type)
    core_text = _read_msg_text(msg_type)
    dep_sections = []
    for dep in ordered:
        if dep == msg_type:
            continue
        dep_sections.append("=" * 80)
        dep_sections.append(f"MSG: {dep}")
        dep_sections.append(_read_msg_text(dep).rstrip())
    if not dep_sections:
        return core_text
    return core_text.rstrip() + "\n" + "\n".join(dep_sections) + "\n"


def _direct_dependencies(msg_type: str) -> List[str]:
    dependencies: List[str] = []
    package, _name = msg_type.split("/", 1)
    text = _read_msg_text(msg_type)
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or "=" in line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        field_type = _normalize_field_type(parts[0], package)
        if field_type is None:
            continue
        dependencies.append(field_type)
    return dependencies


def _normalize_field_type(field_type: str, current_package: str) -> Optional[str]:
    base = re.sub(r"\[[^\]]*\]$", "", field_type)
    if base in BUILTIN_TYPES:
        return None
    if "/" not in base:
        if base == "Header":
            return "std_msgs/Header"
        return f"{current_package}/{base}"
    return base


def _read_msg_text(msg_type: str) -> str:
    path = resolve_message_definition_path(msg_type)
    return path.read_text(encoding="utf-8")
