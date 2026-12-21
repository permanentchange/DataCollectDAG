"""Collect only timing metadata from live ROS or a recorded CDR stream."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
import signal
import struct
import time
from typing import Any, Dict, Iterator, List, NamedTuple, Optional
from uuid import uuid4

from data_collect_dag.models import AppConfig, PipelineDefinition, TopicConfig


class Observation(NamedTuple):
    source_ns: Optional[int]
    interval_clock_ns: int
    receive_ns: int


@dataclass
class Stream:
    topic: TopicConfig
    observations: List[Observation] = field(default_factory=list)
    timestamp_errors: Dict[str, int] = field(default_factory=dict)
    status: str = "no_messages"


@dataclass
class Capture:
    streams: Dict[str, Stream]
    mode: str
    elapsed_sec: Optional[float] = None
    interrupted_by: Optional[int] = None


def load_tool_config(path: Path) -> AppConfig:
    from data_collect_dag.config import load_app_config
    from data_collect_dag.instance_guard import resolve_node_name

    config = load_app_config(path)
    collector = resolve_node_name(config.ros_node_name)
    namespace = collector.rpartition("/")[0]
    topics = {}
    for key, spec in config.topics.items():
        name = spec.topic
        if not isinstance(name, str) or not name:
            raise ValueError(f"topic {key}: expected a ROS topic name")
        if name.startswith("~/"):
            name = collector + name[1:]
        elif not name.startswith("/"):
            name = f"{namespace}/{name}"
        if not re.fullmatch(r"(?:/[A-Za-z_][A-Za-z0-9_]*)+", name):
            raise ValueError(f"topic {key}: invalid or unsupported ROS topic name {spec.topic!r}")
        topics[key] = replace(spec, topic=name)
    return replace(config, topics=topics)


def topic_key(config: AppConfig, selector: str) -> str:
    if selector in config.topics:
        return selector
    matches = [key for key, spec in config.topics.items() if spec.topic == selector]
    if not matches:
        raise ValueError(f"unknown topic: {selector}")
    if len(matches) > 1:
        raise ValueError(f"ambiguous ROS topic {selector}; specify a topic key ({', '.join(matches)})")
    return matches[0]


def select_topics(config: AppConfig, pipeline: Optional[PipelineDefinition], selectors: Optional[List[str]]) -> List[str]:
    if selectors:
        return list(dict.fromkeys(topic_key(config, name) for name in selectors))
    if pipeline is None:
        return list(config.topics)
    keys = dict.fromkeys([pipeline.main_source, *pipeline.topics])
    for node in pipeline.nodes_by_id.values():
        for field_name in ("source", "pose_source", "localization_source"):
            value = node.config.get(field_name)
            if isinstance(value, str) and value in config.topics:
                keys[value] = None
        if node.node_type == "pointcloud_motion_compensation" and "localization_source" not in node.config:
            if "localization" in config.topics:  # Same default as the node.
                keys["localization"] = None
        if node.node_type in {"multi_time_sync", "record_group"}:
            keys.update(dict.fromkeys(node.config.get("sources") or []))
    return list(keys)


@contextmanager
def interruption() -> Iterator[List[int]]:
    requested: List[int] = []

    def mark(signum: int, _frame: Any) -> None:
        if not requested:
            requested.append(signum)

    old = {sig: signal.signal(sig, mark) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield requested
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def append_observation(stream: Stream, message: Any, clock_ns: int, receive_ns: int) -> None:
    from data_collect_dag.media_cdr import STANDARD_MEDIA, read_standard_media
    from data_collect_dag.ros_messages import deserialize_message, source_timestamp_ns

    spec = stream.topic
    try:
        if isinstance(message, bytes):
            media = read_standard_media(spec.role, message) if STANDARD_MEDIA.get(spec.role) == spec.msg_type else None
            message = media if media is not None else deserialize_message(spec.msg_type, message)
        stamp = source_timestamp_ns(message, spec.role)
    except (AttributeError, ValueError, TypeError, OverflowError, RuntimeError, struct.error, IndexError) as exc:
        reason = str(exc)
        if reason not in stream.timestamp_errors and len(stream.timestamp_errors) >= 8:
            reason = "other timestamp errors"
        stream.timestamp_errors[reason] = stream.timestamp_errors.get(reason, 0) + 1
        stamp = None
    stream.observations.append(Observation(stamp, clock_ns, receive_ns))
    stream.status = "received"


def read_live(topics: List[TopicConfig], duration: float, requested: List[int]) -> Capture:
    if topics and all("/msg/" not in spec.msg_type for spec in topics):
        from data_collect_dag.ros1_observe import read_live as observe
        return observe(topics, duration, requested)
    from data_collect_dag.ros_env import validate_runtime
    validate_runtime(2)
    from data_collect_dag.media_cdr import STANDARD_MEDIA
    from data_collect_dag.ros_env import missing_topic_reason, qos_profile, ros_node
    from data_collect_dag.ros_messages import resolve_message_class

    capture = Capture({spec.topic_key: Stream(spec) for spec in topics}, "live")
    with ros_node(f"dcd_timing_{uuid4().hex}") as node:
        from rclpy.executors import SingleThreadedExecutor

        def callback_for(stream: Stream):
            def receive(message: Any) -> None:
                append_observation(stream, message, time.monotonic_ns(), time.time_ns())
            return receive

        for stream in capture.streams.values():
            spec = stream.topic
            try:
                message_class = resolve_message_class(spec.msg_type)
            except (ImportError, OSError, RuntimeError, ValueError, AttributeError) as exc:
                raise RuntimeError(f"cannot load {spec.topic} ({spec.msg_type}); source its ROS message workspace: {exc}") from exc
            qos = spec.qos
            node.create_subscription(
                message_class, spec.topic, callback_for(stream),
                qos_profile(qos.depth, qos.reliability, qos.durability),
                raw=STANDARD_MEDIA.get(spec.role) == spec.msg_type,
            )
        executor = SingleThreadedExecutor(context=node.context)
        executor.add_node(node)
        started = time.monotonic()
        try:
            while not requested and node.context.ok():
                remaining = started + duration - time.monotonic()
                if remaining <= 0:
                    break
                executor.spin_once(timeout_sec=min(0.1, remaining))
            capture.elapsed_sec = time.monotonic() - started
            for stream in capture.streams.values():
                if not stream.observations:
                    stream.status = missing_topic_reason(node, stream.topic)
            if not node.context.ok() and not requested:
                raise RuntimeError("ROS context shut down during diagnostics")
        finally:
            executor.shutdown(timeout_sec=1.0)
    capture.interrupted_by = requested[0] if requested else None
    return capture


def read_bag(path: Path, topics: List[TopicConfig], requested: List[int]) -> Capture:
    if topics and all("/msg/" not in spec.msg_type for spec in topics):
        from data_collect_dag.ros1_observe import read_bag as read
        return read(path, topics, requested)
    from data_collect_dag.ros_env import import_ros_module
    from data_collect_dag.ros_messages import resolve_message_class

    if not (path / "metadata.yaml").is_file():
        raise ValueError(f"expected a rosbag2 directory with metadata.yaml: {path}")
    rosbag = import_ros_module("rosbag2_py")
    reader = rosbag.SequentialReader()
    reader.open(rosbag.StorageOptions(uri=str(path), storage_id=""), rosbag.ConverterOptions("", ""))
    metadata = {item.name: item for item in reader.get_all_topics_and_types()}
    capture = Capture({spec.topic_key: Stream(spec) for spec in topics}, "bag")
    by_name: Dict[str, List[Stream]] = {}
    for stream in capture.streams.values():
        spec = stream.topic
        entry = metadata.get(spec.topic)
        if entry is None:
            stream.status = "topic absent from bag"
            continue
        if entry.type != spec.msg_type or entry.serialization_format != "cdr":
            raise ValueError(f"bag topic {spec.topic}: expected CDR {spec.msg_type}, "
                             f"found {entry.serialization_format} {entry.type}")
        try:
            resolve_message_class(spec.msg_type)
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError) as exc:
            raise RuntimeError(f"cannot load {spec.topic} ({spec.msg_type}); source its ROS message workspace: {exc}") from exc
        by_name.setdefault(spec.topic, []).append(stream)
    if by_name:
        reader.set_filter(rosbag.StorageFilter(topics=list(by_name)))
        while not requested and reader.has_next():
            name, serialized, record_ns = reader.read_next()
            for stream in by_name.get(name, ()):
                append_observation(stream, serialized, record_ns, record_ns)
    capture.interrupted_by = requested[0] if requested else None
    return capture
