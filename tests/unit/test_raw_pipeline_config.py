from pathlib import Path

import pytest
import yaml

from data_collect_dag.config import ConfigError, load_app_config
from data_collect_dag.config_templates import export_config_templates


@pytest.mark.parametrize("ros_version", [1, 2])
def test_lidar_only_template_has_only_five_lidar_inputs(tmp_path, ros_version):
    root = export_config_templates(tmp_path, car_id="SA15", ros_version=ros_version)
    config = load_app_config(root / "cfg.yaml")
    pipeline = config.pipelines["x2_v2_lidar_only"]
    lidars = {key for key, topic in config.topics.items() if topic.role == "pointcloud" and key in pipeline.topics}
    assert config.ros_version == ros_version
    assert pipeline.main_source == "top_lidar_scope"
    assert len(lidars) == 5 and set(pipeline.topics) == lidars
    assert pipeline.successors["start"] == ["recording_gate"]
    assert pipeline.nodes_by_id["recording_gate"].config["warmup_ms"] == 500
    syncs = [node for node in pipeline.nodes_by_id.values() if node.node_type == "time_sync"]
    assert {node.config["source"] for node in syncs} == lidars - {"top_lidar_scope"}
    for node in syncs:
        assert node.inputs["reference_frame"] == "main_frame"
        assert (node.config["min_offset_ms"], node.config["max_offset_ms"]) == (-20, 20)
        assert node.config["required"] is True
    sink = pipeline.nodes_by_id["save"]
    assert sink.node_type == "record_group"
    assert set(sink.config["sources"]) == set(sink.inputs) == lidars
    assert sink.inputs["top_lidar_scope"] == "main_frame"
    assert "pose_source" not in sink.config
    assert {node.node_type for node in pipeline.nodes_by_id.values()} == {
        "start", "recording_gate", "time_sync", "record_group", "end",
    }


def test_x2_v2_only_changes_top_lidar_key_and_topic():
    payload = yaml.safe_load(Path("demo/cfg.yaml").read_text())
    first = payload["pipelines"]["x2"]
    second = payload["pipelines"]["x2_v2"]
    def replace_key(value):
        if isinstance(value, dict):
            return {replace_key(key): replace_key(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace_key(item) for item in value]
        return "top_lidar_scope" if value == "top_lidar" else value
    assert replace_key(first) == second
    topics = payload["ros"]["topics"]
    assert topics["top_lidar"]["topic"] == "/rslidar_points"
    assert topics["top_lidar_scope"]["topic"] == "/tanway/scope"
    assert topics["top_lidar"]["sensor_name"] == topics["top_lidar_scope"]["sensor_name"] == "top_lidar"
    assert dict(topics["top_lidar"], topic="/tanway/scope") == topics["top_lidar_scope"]


def test_fps_undist_preserves_fps_processing_and_saves_original_images():
    config = load_app_config(Path("tests/fixtures/legacy_processing.yaml"))
    reference = config.pipelines["fps"]
    raw = config.pipelines["fps_undist"]
    assert raw.main_source == reference.main_source
    assert raw.topics == reference.topics and raw.time_delay_ms == reference.time_delay_ms
    assert raw.stop_conditions == reference.stop_conditions
    removed = {key for key, node in reference.nodes_by_id.items() if node.node_type == "image_undistort"}
    assert len(removed) == 5
    assert set(raw.nodes_by_id) == set(reference.nodes_by_id) - removed
    assert not any(node.node_type in {"image_undistort", "yolo_gate"} for node in raw.nodes_by_id.values())
    for key, node in raw.nodes_by_id.items():
        if key != "save_xtreme1":
            assert node == reference.nodes_by_id[key]
    save = raw.nodes_by_id["save_xtreme1"]
    assert save.inputs == {
        "pointcloud": "aggregated_pointcloud", "camera_0": "main_frame", "camera_1": "front_camera",
        "camera_2": "rear_camera", "camera_3": "left_camera", "camera_4": "right_camera",
    }
    assert save.config == dict(reference.nodes_by_id["save_xtreme1"].config, include_distortion_params=True)
    assert set(raw.predecessors["save_xtreme1"]) == {"aggregate_pointclouds", "sync_images"}
    assert raw.successors["save_xtreme1"] == ["fps_marker"]
    assert raw.successors["fps_marker"] == ["end"]
    for key in raw.nodes_by_id:
        expected = [item for item in reference.successors.get(key, []) if item not in removed]
        if key == "sync_images":
            expected.append("save_xtreme1")
        assert raw.successors.get(key, []) == expected


def test_fps_undist_nomotion_uses_static_lidar_transforms_and_sensor_prechecks():
    config = load_app_config(Path("tests/fixtures/legacy_processing.yaml"))
    reference = config.pipelines["fps_undist"]
    pipeline = config.pipelines["fps_undist_nomotion"]
    assert pipeline.main_source == reference.main_source
    assert pipeline.stop_conditions == reference.stop_conditions
    assert pipeline.time_delay_ms == reference.time_delay_ms == 600000
    sensors = {key for key, topic in config.topics.items() if topic.role in {"image", "pointcloud"}}
    assert len(sensors) == 10
    assert len(pipeline.topics) == 11
    assert set(pipeline.topics) == sensors | {"iccp_status"}
    forbidden = {"image_undistort", "pointcloud_motion_compensation", "yolo_gate"}
    assert not any(node.node_type in forbidden for node in pipeline.nodes_by_id.values())
    transforms = [node for node in pipeline.nodes_by_id.values() if node.node_type == "pointcloud_transform"]
    lidar_keys = {key for key, topic in config.topics.items() if topic.role == "pointcloud"}
    assert len(transforms) == len(lidar_keys) == 5
    assert {node.config["sensor_topic"] for node in transforms} == {config.topics[key].topic for key in lidar_keys}
    expected_inputs = {"top_lidar_synced", "front_left_lidar", "front_right_lidar", "rear_left_lidar", "rear_right_lidar"}
    assert {node.inputs["pointcloud"] for node in transforms} == expected_inputs
    for node in transforms:
        assert node.config["required"] is True
        assert "localization_source" not in node.config
        source = "sync_top_lidar" if node.inputs["pointcloud"] == "top_lidar_synced" else "sync_corner_lidars"
        assert pipeline.predecessors[node.node_id] == [source]
        assert pipeline.successors[node.node_id] == ["aggregate_pointclouds"]
    aggregate = pipeline.nodes_by_id["aggregate_pointclouds"]
    assert set(aggregate.config["required_inputs"]) == {node.outputs["pointcloud"] for node in transforms}
    assert set(pipeline.predecessors["aggregate_pointclouds"]) == {node.node_id for node in transforms}
    assert aggregate.outputs == reference.nodes_by_id["aggregate_pointclouds"].outputs
    for name in ("start", "speed_gate", "fps_guard", "sync_top_lidar", "sync_corner_lidars", "sync_images",
                 "save_xtreme1", "fps_marker", "end"):
        assert pipeline.nodes_by_id[name] == reference.nodes_by_id[name]
    assert set(pipeline.predecessors["save_xtreme1"]) == {"aggregate_pointclouds", "sync_images"}
    assert pipeline.successors["save_xtreme1"] == ["fps_marker"]
    assert pipeline.successors["fps_marker"] == ["end"]


@pytest.mark.parametrize("value", ["true", 1, None, []])
def test_include_distortion_params_requires_boolean(tmp_path, value):
    payload = yaml.safe_load(Path("tests/fixtures/legacy_processing.yaml").read_text())
    save = next(node for node in payload["pipelines"]["fps_undist"]["nodes"] if node["node_id"] == "save_xtreme1")
    save["config"]["include_distortion_params"] = value
    path = tmp_path / "invalid.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="include_distortion_params must be a boolean"):
        load_app_config(path)
