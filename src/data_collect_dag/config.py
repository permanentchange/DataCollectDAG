from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

from data_collect_dag.node_registry import NODE_TYPES
from data_collect_dag.models import (
    AppConfig,
    ContinuityConfig,
    CachePolicy,
    ControlConfig,
    NodeConfig,
    PipelineDefinition,
    RuntimeConfig,
    StopConditions,
    TopicConfig,
    TopicQoS,
)


class ConfigError(ValueError):
    pass


def validate_storage_name(value: Any) -> str:
    """Validate a sensor directory component without restricting channel names."""
    if (not isinstance(value, str) or not value.strip() or value in (".", "..")
            or any(character in value for character in ("/", "\\", "\x00"))):
        raise ValueError(f"invalid sensor name {value!r}: expected a non-empty single directory name")
    return value


def _mapping(value: Any, location: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{location} must be a mapping")
    if any(not isinstance(key, str) or not key.strip() for key in value):
        raise ConfigError(f"{location} keys must be non-empty strings")
    return value


def _sequence(value: Any, location: str) -> List[Any]:
    if not isinstance(value, list):
        raise ConfigError(f"{location} must be a list")
    return value


def _required(mapping: Dict[str, Any], key: str, location: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{location}.{key} is required")
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{location}.{key} must be a non-empty string")
    return value


def _convert(converter: Any, value: Any, location: str) -> Any:
    try:
        return converter(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{location}: {exc}") from exc


def _read_config(path: Path) -> Dict[str, Any]:
    return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), "config root")


def _validate_structure(raw: Dict[str, Any]) -> None:
    for section in ("ros", "cache", "runtime", "pipelines", "calibration"):
        _mapping(raw.get(section), section)
    ros = _mapping(raw.get("ros"), "ros")
    topics = _mapping(ros.get("topics"), "ros.topics")
    for key, value in topics.items():
        topic = _mapping(value, f"ros.topics.{key}")
        for field in ("topic", "msg_type", "role"):
            _required(topic, field, f"ros.topics.{key}")
    _mapping(ros.get("control"), "ros.control")
    cache = _mapping(raw.get("cache"), "cache")
    for field in ("defaults_by_role", "topic_overrides"):
        for key, value in _mapping(cache.get(field), f"cache.{field}").items():
            _mapping(value, f"cache.{field}.{key}")
    for name, value in _mapping(raw.get("pipelines"), "pipelines").items():
        location = f"pipelines.{name}"
        pipeline = _mapping(value, location)
        _required(pipeline, "main_source", location)
        if not isinstance(pipeline.get("description", ""), str):
            raise ConfigError(f"{location}.description must be a string")
        _mapping(pipeline.get("stop_conditions"), f"{location}.stop_conditions")
        for index, value in enumerate(_sequence(pipeline.get("nodes", []), f"{location}.nodes")):
            node_location = f"{location}.nodes[{index}]"
            node = _mapping(value, node_location)
            for field in ("node_id", "type"):
                _required(node, field, node_location)
            for field in ("inputs", "outputs", "config"):
                _mapping(node.get(field), f"{node_location}.{field}")
        for index, edge in enumerate(_sequence(pipeline.get("edges", []), f"{location}.edges")):
            if not isinstance(edge, list) or len(edge) != 2 or not all(isinstance(item, str) for item in edge):
                raise ConfigError(f"{location}.edges[{index}] must contain two node IDs")


def parse_output_config(raw: Any) -> Tuple[Path, Optional[float], Optional[float]]:
    output = {} if raw is None else raw
    if not isinstance(output, dict):
        raise ConfigError("output must be a mapping")
    values: List[Optional[float]] = []
    for key in ("disk_storage_limit_GB", "disk_storage_need_GB"):
        value = output.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"output.{key} must be a finite non-negative number")
            try:
                value = float(value)
            except OverflowError:
                raise ConfigError(f"output.{key} must be a finite non-negative number")
            if not math.isfinite(value) or value < 0:
                raise ConfigError(f"output.{key} must be a finite non-negative number")
        values.append(value or None)
    root = _convert(Path, output.get("root_dir", "output"), "output.root_dir")
    return root.expanduser().resolve(), values[0], values[1]


def load_output_config(path: Path) -> Tuple[Path, Optional[float], Optional[float]]:
    raw = _read_config(path)
    return parse_output_config(raw.get("output"))


def load_app_config(path: Path) -> AppConfig:
    raw = _read_config(path)
    _validate_structure(raw)
    if any("raw_recording" in pipeline for pipeline in (raw.get("pipelines") or {}).values()):
        raise ConfigError("unknown field raw_recording; use init to export the current raw DAG template")
    output_root, storage_limit, storage_need = parse_output_config(raw.get("output"))
    ros = raw.get("ros") or {}
    cache = raw.get("cache") or {}
    runtime = raw.get("runtime") or {}
    pipelines = raw.get("pipelines") or {}
    calibration = raw.get("calibration") or {}
    raw_topics = ros.get("topics") or {}
    versions = {2 if "/msg/" in str(topic.get("msg_type", "")) else 1 for topic in raw_topics.values()}
    version = ros.get("version", next(iter(versions), 2))
    if type(version) is not int or version not in (1, 2) or versions - {version}:
        raise ConfigError("ros.version must be 1 or 2 and all message types must match it")
    topics = _parse_topics(raw_topics, version)
    cache_policies = _parse_cache_policies(cache, topics)
    runtime_config = _parse_runtime(runtime)
    compiled_pipelines = _parse_pipelines(pipelines, topics, runtime_config)
    return AppConfig(
        config_path=path.resolve(),
        ros_version=version,
        output_root_dir=output_root,
        disk_storage_limit_gb=storage_limit,
        disk_storage_need_gb=storage_need,
        ros_node_name=str(ros.get("node_name", "data_collect_dag")),
        control=_parse_control_config(ros.get("control") or {}),
        topics=topics,
        cache_policies=cache_policies,
        runtime=runtime_config,
        pipelines=compiled_pipelines,
        calibration_path=_convert(Path, calibration["path"], "calibration.path").expanduser().resolve() if calibration.get("path") else None,
    )


def _parse_runtime(values: Dict[str, Any], defaults: Optional[RuntimeConfig] = None) -> RuntimeConfig:
    defaults = defaults or RuntimeConfig()
    config = RuntimeConfig(**{
        field: _convert(type(default), values.get(field, default), f"runtime.{field}")
        for field, default in vars(defaults).items()
    })
    _validate_runtime_config(config)
    return config


def _validate_runtime_config(runtime: RuntimeConfig) -> None:
    if runtime.sample_workers < 1:
        raise ConfigError("runtime.sample_workers must be >= 1")
    if runtime.node_workers < 1:
        raise ConfigError("runtime.node_workers must be >= 1")
    if runtime.main_frame_queue_size < 1:
        raise ConfigError("runtime.main_frame_queue_size must be >= 1")
    if not math.isfinite(runtime.stop_timeout_sec) or runtime.stop_timeout_sec <= 0:
        raise ConfigError("runtime.stop_timeout_sec must be > 0")


def _parse_control_config(raw_control: Dict[str, Any]) -> ControlConfig:
    if not isinstance(raw_control, dict):
        raise ConfigError("ros.control must be a mapping")
    legacy_keys = {"start_topic", "stop_topic", "pause_topic", "resume_topic"} & set(raw_control)
    if legacy_keys:
        legacy = ", ".join(sorted(legacy_keys))
        raise ConfigError(
            f"unsupported legacy ros.control keys: {legacy}; use control_topic: /data_collect/control"
        )
    allowed_keys = {"control_topic", "status_topic", "start_service", "stop_service", "status_service"}
    unknown_keys = set(raw_control) - allowed_keys
    if unknown_keys:
        unknown = ", ".join(sorted(unknown_keys))
        raise ConfigError(f"unknown ros.control keys: {unknown}")
    return ControlConfig(**raw_control)


def _parse_topics(raw_topics: Dict[str, Any], version: int = 2) -> Dict[str, TopicConfig]:
    if not raw_topics:
        raise ConfigError("ros.topics must not be empty")
    topics: Dict[str, TopicConfig] = {}
    for topic_key, payload in raw_topics.items():
        if topic_key in topics:
            raise ConfigError(f"duplicate topic_key: {topic_key}")
        sensor_name = payload.get("sensor_name", topic_key)
        if not isinstance(sensor_name, str) or not sensor_name.strip():
            raise ConfigError(f"ros.topics.{topic_key}.sensor_name must be a non-empty string")
        location = f"ros.topics.{topic_key}"
        obsolete = {"subscriber_queue_size", "subscriber_buff_size_bytes"} & payload.keys()
        if obsolete and version == 2:
            raise ConfigError(f"{location}: replace {', '.join(sorted(obsolete))} with qos settings")
        msg_type = payload["msg_type"]
        pattern = r"[a-z][a-z0-9_]*/msg/[A-Z][A-Za-z0-9]*" if version == 2 else r"[a-z][a-z0-9_]*/[A-Za-z][A-Za-z0-9_]*"
        if not re.fullmatch(pattern, msg_type):
            raise ConfigError(f"{location}.msg_type must use ROS2 package/msg/Type format" if version == 2 else f"{location}.msg_type must use ROS1 package/Type format")
        role = payload["role"]
        if role not in ("image", "pointcloud", "imu", "odometry", "localization", "vehicle_status", "nmea"):
            raise ConfigError(f"{location}.role is unsupported: {role}")
        if version == 1 and "qos" in payload:
            raise ConfigError(f"{location}: qos requires ROS2")
        for field in ("subscriber_queue_size", "subscriber_buff_size_bytes"):
            if field in payload and (type(payload[field]) is not int or payload[field] < 1):
                raise ConfigError(f"{location}.{field} must be a positive integer")
        qos = _mapping(payload.get("qos"), f"{location}.qos")
        unknown = qos.keys() - {"depth", "reliability", "durability"}
        if unknown:
            raise ConfigError(f"{location}.qos: unknown keys {', '.join(sorted(unknown))}")
        depth = qos.get("depth", 50)
        reliability = qos.get("reliability", "best_effort")
        durability = qos.get("durability", "volatile")
        if type(depth) is not int or depth < 1:
            raise ConfigError(f"{location}.qos.depth must be a positive integer")
        if reliability not in ("best_effort", "reliable"):
            raise ConfigError(f"{location}.qos.reliability must be best_effort or reliable")
        if durability not in ("volatile", "transient_local"):
            raise ConfigError(f"{location}.qos.durability must be volatile or transient_local")
        speed_field = payload.get("speed_field")
        speed_unit = payload.get("speed_unit")
        if version == 1 and msg_type == "vcu_msgs/ICCPStatus" and speed_field is None:
            speed_field, speed_unit = "Current_Speed", "m/s"
        if role == "vehicle_status":
            if not isinstance(speed_field, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", speed_field, re.ASCII):
                raise ConfigError(f"{location}.speed_field must be a dotted field path")
            if speed_unit not in ("m/s", "km/h"):
                raise ConfigError(f"{location}.speed_unit must be m/s or km/h")
        elif "speed_field" in payload or "speed_unit" in payload:
            raise ConfigError(f"{location}: speed_field and speed_unit require the vehicle_status role")
        topics[topic_key] = TopicConfig(
            topic_key=topic_key, topic=payload["topic"], msg_type=msg_type, role=role,
            sensor_name=sensor_name, qos=TopicQoS(depth, reliability, durability),
            subscriber_queue_size=payload.get("subscriber_queue_size", 50),
            subscriber_buff_size_bytes=payload.get("subscriber_buff_size_bytes", 16 * 1024 * 1024),
            speed_field=speed_field, speed_unit=speed_unit,
        )
    return topics


def _parse_cache_policies(raw_cache: Dict[str, Any], topics: Dict[str, TopicConfig]) -> Dict[str, CachePolicy]:
    defaults = raw_cache.get("defaults_by_role") or {}
    overrides = raw_cache.get("topic_overrides") or {}
    result: Dict[str, CachePolicy] = {}
    for topic_key, topic in topics.items():
        payload = dict(defaults.get(topic.role) or {})
        payload.update(overrides.get(topic_key) or {})
        if "max_frames" not in payload or "max_age_sec" not in payload:
            raise ConfigError(f"missing cache policy for topic_key={topic_key}")
        result[topic_key] = CachePolicy(
            max_frames=_convert(int, payload["max_frames"], f"cache.{topic_key}.max_frames"),
            max_age_sec=_convert(float, payload["max_age_sec"], f"cache.{topic_key}.max_age_sec"),
        )
    return result


def _parse_pipelines(raw_pipelines: Dict[str, Any], topics: Dict[str, TopicConfig], runtime: RuntimeConfig) -> Dict[str, PipelineDefinition]:
    if not raw_pipelines:
        raise ConfigError("pipelines must not be empty")
    pipelines: Dict[str, PipelineDefinition] = {}
    allowed = {"main_source", "description", "topics", "time_delay_ms", "runtime", "continuity",
               "nodes", "edges", "stop_conditions"}
    for name, payload in raw_pipelines.items():
        unknown = set(payload) - allowed
        if unknown:
            raise ConfigError(f"pipeline {name}: unknown fields {sorted(unknown)}")
        main_source = str(payload["main_source"])
        if main_source not in topics:
            raise ConfigError(f"pipeline {name} main_source not found in ros.topics: {main_source}")
        nodes_by_id: Dict[str, NodeConfig] = {}
        for node_payload in payload.get("nodes") or []:
            node_id = str(node_payload["node_id"])
            if node_id in nodes_by_id:
                raise ConfigError(f"pipeline {name} duplicate node_id: {node_id}")
            node_config = NodeConfig(
                node_id=node_id,
                node_type=str(node_payload["type"]),
                inputs=dict(node_payload.get("inputs") or {}),
                outputs=dict(node_payload.get("outputs") or {}),
                config=dict(node_payload.get("config") or {}),
            )
            if node_config.node_type not in NODE_TYPES:
                raise ConfigError(f"pipeline {name} node {node_id} unknown node type: {node_config.node_type}")
            try:
                _validate_node_config(name, node_config, topics)
            except ConfigError:
                raise
            except (TypeError, ValueError, OverflowError) as exc:
                raise ConfigError(f"pipeline {name} node {node_id}: {exc}") from exc
            nodes_by_id[node_id] = node_config
        predecessors: Dict[str, List[str]] = defaultdict(list)
        successors: Dict[str, List[str]] = defaultdict(list)
        for src, dst in payload.get("edges") or []:
            if src not in nodes_by_id or dst not in nodes_by_id:
                raise ConfigError(f"pipeline {name} edge references unknown node: {src}->{dst}")
            predecessors[dst].append(src)
            successors[src].append(dst)
        start_nodes = [node_id for node_id, node in nodes_by_id.items() if node.node_type == "start"]
        end_nodes = [node_id for node_id, node in nodes_by_id.items() if node.node_type == "end"]
        if len(start_nodes) != 1:
            raise ConfigError(f"pipeline {name} must contain exactly one start node")
        if len(end_nodes) != 1:
            raise ConfigError(f"pipeline {name} must contain exactly one end node")
        _validate_pipeline_graph(name, nodes_by_id, predecessors, successors, start_nodes[0], end_nodes[0])
        precheck_topics, time_delay_ms = _parse_pipeline_topic_precheck(name, payload, topics)
        continuity = _parse_continuity(name, payload.get("continuity"))
        sinks = [node for node in nodes_by_id.values() if node.node_type == "record_group"]
        if (continuity is not None and len(sinks) != 1) or (sinks and continuity is None):
            raise ConfigError(f"pipeline {name}: continuity requires exactly one record_group node")
        if sinks and set(sinks[0].config["sources"]) - {main_source, *precheck_topics}:
            raise ConfigError(f"pipeline {name}: list all record_group sources in topics")
        gates = [node for node in nodes_by_id.values() if node.node_type == "recording_gate"]
        if gates:
            if len(gates) != 1 or continuity is None or len(sinks) != 1:
                raise ConfigError(f"pipeline {name}: recording_gate requires continuity and one record_group")
            gate = gates[0].node_id
            if successors[start_nodes[0]] != [gate] or predecessors[gate] != [start_nodes[0]]:
                raise ConfigError(f"pipeline {name}: recording_gate must be the only successor of start")
            required = {main_source, *sinks[0].config["sources"]}
            if sinks[0].config.get("pose_source"):
                required.add(sinks[0].config["pose_source"])
            if required - set(precheck_topics):
                raise ConfigError(f"pipeline {name}: list all recording_gate inputs in topics")
        pipelines[name] = PipelineDefinition(
            name=name,
            description=payload.get("description", ""),
            main_source=main_source,
            nodes_by_id=nodes_by_id,
            predecessors={key: list(value) for key, value in predecessors.items()},
            successors={key: list(value) for key, value in successors.items()},
            start_node_id=start_nodes[0],
            end_node_id=end_nodes[0],
            stop_conditions=_parse_stop_conditions(name, payload.get("stop_conditions") or {}),
            topics=precheck_topics,
            time_delay_ms=time_delay_ms,
            continuity=continuity,
            runtime=_parse_runtime(_mapping(payload["runtime"], f"pipeline {name}.runtime"), runtime)
            if "runtime" in payload else None,
        )
    return pipelines


def _parse_continuity(name: str, value: Any) -> Optional[ContinuityConfig]:
    if value is None:
        return None
    location = f"pipeline {name}.continuity"
    values = _mapping(value, location)
    defaults = vars(ContinuityConfig())
    if set(values) - defaults.keys():
        raise ConfigError(f"{location}: unknown fields {sorted(set(values) - defaults.keys())}")
    for key, item in values.items():
        if type(item) not in (int, float) or not math.isfinite(item) or item < 0:
            raise ConfigError(f"{location}.{key} must be finite and positive")
        if key != "recover_after_sec" and item == 0:
            raise ConfigError(f"{location}.{key} must be positive")
        if type(defaults[key]) is int and type(item) is not int:
            raise ConfigError(f"{location}.{key} must be an integer")
    return ContinuityConfig(**values)


def _parse_pipeline_topic_precheck(
    pipeline_name: str, payload: Dict[str, Any], configured_topics: Dict[str, TopicConfig]
) -> Tuple[List[str], Optional[int]]:
    has_topics = "topics" in payload
    has_time_delay = "time_delay_ms" in payload
    if not has_topics and not has_time_delay:
        return [], None
    if not has_topics:
        raise ConfigError(f"pipeline {pipeline_name} time_delay_ms requires topics")

    raw_topics = payload["topics"]
    if not isinstance(raw_topics, list) or not raw_topics:
        raise ConfigError(f"pipeline {pipeline_name} topics must be a non-empty list")
    topic_keys = []
    for raw_topic in raw_topics:
        if not isinstance(raw_topic, str) or not raw_topic.strip():
            raise ConfigError(f"pipeline {pipeline_name} topics must contain non-empty topic keys")
        topic_key = raw_topic.strip()
        if topic_key not in configured_topics:
            raise ConfigError(f"pipeline {pipeline_name} topics references unknown topic_key: {topic_key}")
        topic_keys.append(topic_key)
    if len(set(topic_keys)) != len(topic_keys):
        raise ConfigError(f"pipeline {pipeline_name} topics must not contain duplicates")

    if not has_time_delay:
        raise ConfigError(f"pipeline {pipeline_name} topics requires time_delay_ms")
    time_delay_ms = payload["time_delay_ms"]
    if isinstance(time_delay_ms, bool) or not isinstance(time_delay_ms, int) or time_delay_ms <= 0:
        raise ConfigError(f"pipeline {pipeline_name} time_delay_ms must be a positive integer")
    return topic_keys, time_delay_ms


def _parse_stop_conditions(pipeline_name: str, payload: Dict[str, Any]) -> StopConditions:
    stop_conditions = StopConditions()
    if "max_duration_sec" in payload:
        stop_conditions.max_duration_sec = _convert(float, payload["max_duration_sec"], f"pipeline {pipeline_name} stop_conditions.max_duration_sec")
        if stop_conditions.max_duration_sec <= 0:
            raise ConfigError(f"pipeline {pipeline_name} max_duration_sec must be > 0")
    if "max_saved_samples" in payload:
        stop_conditions.max_saved_samples = _convert(int, payload["max_saved_samples"], f"pipeline {pipeline_name} stop_conditions.max_saved_samples")
        if stop_conditions.max_saved_samples <= 0:
            raise ConfigError(f"pipeline {pipeline_name} max_saved_samples must be > 0")
    return stop_conditions


def _validate_pipeline_graph(
    pipeline_name: str,
    nodes_by_id: Dict[str, NodeConfig],
    predecessors: Dict[str, List[str]],
    successors: Dict[str, List[str]],
    start_node_id: str,
    end_node_id: str,
) -> None:
    in_degree = {node_id: len(predecessors.get(node_id, [])) for node_id in nodes_by_id}
    queue = deque(node_id for node_id, degree in in_degree.items() if degree == 0)
    visited: List[str] = []
    while queue:
        node_id = queue.popleft()
        visited.append(node_id)
        for successor in successors.get(node_id, []):
            in_degree[successor] -= 1
            if in_degree[successor] == 0:
                queue.append(successor)
    if len(visited) != len(nodes_by_id):
        raise ConfigError(f"pipeline {pipeline_name} contains a cycle")
    reachable = _dfs(start_node_id, successors)
    if reachable != set(nodes_by_id):
        missing = sorted(set(nodes_by_id) - reachable)
        raise ConfigError(f"pipeline {pipeline_name} nodes unreachable from start: {missing}")
    reverse_successors = {key: list(value) for key, value in predecessors.items()}
    can_reach_end = _dfs(end_node_id, reverse_successors)
    if can_reach_end != set(nodes_by_id):
        missing = sorted(set(nodes_by_id) - can_reach_end)
        raise ConfigError(f"pipeline {pipeline_name} nodes cannot reach end: {missing}")


def _validate_node_config(pipeline_name: str, node_config: NodeConfig, topics: Dict[str, TopicConfig]) -> None:
    location = f"pipeline {pipeline_name} node {node_config.node_id}"
    if node_config.node_type == "recording_gate":
        if node_config.inputs or node_config.outputs or set(node_config.config) - {"warmup_ms"}:
            raise ConfigError(f"{location}: recording_gate accepts only config.warmup_ms")
        value = node_config.config.get("warmup_ms", 500)
        if (type(value) not in (int, float) or not math.isfinite(value)
                or value < 0.000001 or not math.isfinite(value * 1e6)):
            raise ConfigError(f"{location}: warmup_ms must represent at least one finite nanosecond")
    elif node_config.node_type == "record_group":
        sources = _sequence(node_config.config.get("sources"), f"{location}.sources")
        if (not sources or any(not isinstance(key, str) for key in sources)
                or len(set(sources)) != len(sources) or set(sources) != set(node_config.inputs)):
            raise ConfigError(f"{location}: sources must be unique and correspond to inputs")
        names = set()
        for key in sources:
            if key not in topics or topics[key].role not in {"image", "pointcloud"}:
                raise ConfigError(f"{location}: invalid media source {key}")
            topic = topics[key]
            validate_storage_name(topic.sensor_name)
            if (topic.role, topic.sensor_name) in names:
                raise ConfigError(f"{location}: invalid or repeated sensor_name {topic.sensor_name}")
            names.add((topic.role, topic.sensor_name))
        pose = node_config.config.get("pose_source")
        if pose is not None and (pose not in topics or topics[pose].role not in {"localization", "odometry"}):
            raise ConfigError(f"{location}: invalid pose_source")
        for key, default in (("pose_padding_ms", 80), ("pose_max_gap_ms", 30), ("wait_timeout_ms", 400)):
            item = node_config.config.get(key, default)
            if type(item) not in (int, float) or not math.isfinite(item) or item < 0 or (key != "pose_padding_ms" and item == 0):
                raise ConfigError(f"{location}: invalid {key}")
    elif node_config.node_type == "time_sync":
        source = str(node_config.config.get("source", ""))
        if source not in topics:
            raise ConfigError(f"{location} references unknown source topic_key: {source}")
        config = node_config.config
        if "min_offset_ms" in config or "max_offset_ms" in config:
            bounds = [config.get(key) for key in ("min_offset_ms", "max_offset_ms")]
            if (any(type(x) not in (int, float) or not math.isfinite(x) for x in bounds)
                    or bounds[0] > bounds[1] or config.get("strategy", "nearest") != "nearest"):
                raise ConfigError(f"{location}: invalid offset bounds")
    elif node_config.node_type == "speed_gate":
        location = f"pipeline {pipeline_name} node {node_config.node_id}"
        source = _required(node_config.config, "source", location)
        if source not in topics:
            raise ConfigError(f"{location} references unknown source topic_key: {source}")
        if topics[source].role != "vehicle_status":
            raise ConfigError(f"{location} source must have role vehicle_status")
        _required(node_config.inputs, "reference_frame", f"{location}.inputs")
        for key, default in (("min_abs_speed_mps", 0.01), ("max_age_ms", 500.0), ("wait_timeout_ms", 0.0)):
            value = node_config.config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"{location} {key} must be a finite number")
            value = float(value)
            if not math.isfinite(value) or value < 0 or (key == "max_age_ms" and value == 0):
                raise ConfigError(f"{location} {key} must be finite and {'> 0' if key == 'max_age_ms' else '>= 0'}")
            if key == "min_abs_speed_mps" and value > 3.4028234663852886e38:
                raise ConfigError(f"{location} {key} exceeds float32 range")
    elif node_config.node_type == "fps_guard":
        _validate_non_empty_gate_id(pipeline_name, node_config)
        if "max_fps" not in node_config.config:
            raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing max_fps")
        try:
            max_fps = float(node_config.config["max_fps"])
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} max_fps must be > 0") from exc
        if not math.isfinite(max_fps) or max_fps <= 0.0:
            raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} max_fps must be > 0")
    elif node_config.node_type == "fps_marker":
        _validate_non_empty_gate_id(pipeline_name, node_config)
    elif node_config.node_type == "multi_time_sync":
        for source in list(node_config.config.get("sources") or []):
            if source not in topics:
                raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} references unknown source topic_key: {source}")
    elif node_config.node_type == "pointcloud_motion_compensation":
        localization_source = str(node_config.config.get("localization_source", ""))
        if localization_source and localization_source not in topics:
            raise ConfigError(
                f"pipeline {pipeline_name} node {node_config.node_id} references unknown localization_source topic_key: {localization_source}"
            )
    elif node_config.node_type == "yolo_gate":
        _validate_yolo_gate_config(pipeline_name, node_config)
    elif node_config.node_type == "image_undistort":
        _validate_image_undistort_config(pipeline_name, node_config, topics)
    elif node_config.node_type == "xtreme1_structured_save":
        if not isinstance(node_config.config.get("include_distortion_params", False), bool):
            raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} include_distortion_params must be a boolean")


def _validate_non_empty_gate_id(pipeline_name: str, node_config: NodeConfig) -> None:
    raw_gate_id = node_config.config.get("gate_id")
    gate_id = str(raw_gate_id).strip() if raw_gate_id is not None else ""
    if not gate_id:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing gate_id")


def _validate_yolo_gate_config(pipeline_name: str, node_config: NodeConfig) -> None:
    deprecated_keys = {"class_name", "confidence_threshold", "min_area_ratio"} & set(node_config.config)
    if deprecated_keys:
        deprecated = ", ".join(sorted(deprecated_keys))
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} unsupported yolo_gate config keys: {deprecated}")
    model_path = str(node_config.config.get("model_path", "")).strip()
    if not model_path:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing model_path")
    if "image" not in node_config.inputs:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing image input")

    class_names = _validate_non_empty_string_list(pipeline_name, node_config, "class_names")
    confidence_thresholds = _validate_ratio_list(pipeline_name, node_config, "confidence_thresholds")
    min_area_ratios = _validate_ratio_list(pipeline_name, node_config, "min_area_ratios")
    if len(set(class_names)) != len(class_names):
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} class_names must not contain duplicates")
    if len(confidence_thresholds) != len(class_names):
        raise ConfigError(
            f"pipeline {pipeline_name} node {node_config.node_id} confidence_thresholds length must match class_names"
        )
    if len(min_area_ratios) != len(class_names):
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} min_area_ratios length must match class_names")

    predict_conf = _validate_ratio_value(pipeline_name, node_config, "predict_conf", node_config.config.get("predict_conf"))
    if predict_conf > min(confidence_thresholds):
        raise ConfigError(
            f"pipeline {pipeline_name} node {node_config.node_id} predict_conf must be <= min(confidence_thresholds)"
        )
    failure_policy = str(node_config.config.get("failure_policy", "skip_sample"))
    if failure_policy != "skip_sample":
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} unsupported failure_policy: {failure_policy}")


def _validate_image_undistort_config(
    pipeline_name: str, node_config: NodeConfig, topics: Dict[str, TopicConfig]
) -> None:
    source = str(node_config.config.get("source", "")).strip()
    if not source:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing source")
    topic = topics.get(source)
    if topic is None:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} references unknown source topic_key: {source}")
    if topic.role != "image":
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} source must have image role: {source}")
    if "image" not in node_config.inputs:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing image input")
    if "image" not in node_config.outputs:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing image output")


def _validate_non_empty_string_list(pipeline_name: str, node_config: NodeConfig, key: str) -> List[str]:
    values = node_config.config.get(key)
    if not isinstance(values, list) or not values:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} {key} must be a non-empty list")
    result = []
    for value in values:
        item = str(value).strip()
        if not item:
            raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} {key} must not contain empty values")
        result.append(item)
    return result


def _validate_ratio_list(pipeline_name: str, node_config: NodeConfig, key: str) -> List[float]:
    values = node_config.config.get(key)
    if not isinstance(values, list) or not values:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} {key} must be a non-empty list")
    return [_validate_ratio_value(pipeline_name, node_config, key, value) for value in values]


def _validate_ratio_value(pipeline_name: str, node_config: NodeConfig, key: str, value: Any) -> float:
    if value is None:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} missing {key}")
    try:
        ratio = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} {key} must be between 0 and 1") from exc
    if not math.isfinite(ratio) or ratio < 0.0 or ratio > 1.0:
        raise ConfigError(f"pipeline {pipeline_name} node {node_config.node_id} {key} must be between 0 and 1")
    return ratio


def _dfs(root: str, adjacency: Dict[str, List[str]]) -> Set[str]:
    visited: Set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node in visited:
            continue
        visited.add(node)
        stack.extend(adjacency.get(node, []))
    return visited
