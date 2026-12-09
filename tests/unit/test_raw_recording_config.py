from pathlib import Path

import pytest
import yaml

from data_collect_dag.config import ConfigError, load_app_config


@pytest.mark.parametrize("field,value", [
    ("cameras", []), ("cameras", [["nested"]]), ("lidars", ["top_lidar", "top_lidar"]),
    ("pose_source", "front_camera"), ("speed_source", "localization"),
    ("queue_size", 0), ("queue_size", True),
    ("min_abs_speed_mps", -0.01), ("min_abs_speed_mps", True),
    ("min_abs_speed_mps", float("nan")), ("min_abs_speed_mps", 1e40),
    ("speed_max_age_ms", 0), ("speed_max_age_ms", float("inf")),
    ("speed_max_age_ms", "500"), ("overflow_policy", "discard_oldest"),
    ("overflow_policy", []),
])
def test_raw_recording_configuration_errors(tmp_path, field, value):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"][field] = value
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="raw_recording"):
        load_app_config(path)


def test_raw_recording_rejects_ignored_dag_processing(tmp_path):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    pipeline = payload["pipelines"]["custom_nuscenes_raw"]
    pipeline["nodes"].append({"node_id": "sync", "type": "time_sync", "config": {"source": "top_lidar"}})
    pipeline["edges"] = [["start", "sync"], ["sync", "end"]]
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="placeholder"):
        load_app_config(path)


def test_omitted_raw_options_use_group_defaults(tmp_path):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    raw = payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"]
    for key in ("min_abs_speed_mps", "speed_max_age_ms", "queue_size", "overflow_policy", "input_recovery"):
        raw.pop(key)
    path = tmp_path / "old.yaml"
    path.write_text(yaml.safe_dump(payload))
    config = load_app_config(path).pipelines["custom_nuscenes_raw"].raw_recording
    assert config["min_abs_speed_mps"] == 0.01
    assert config["speed_max_age_ms"] == 500
    assert config["queue_size"] == 32
    assert config["max_fps"] is None
    assert config["overflow_policy"] == "stop"
    assert config["input_recovery"] == {"enabled": True, "confirm_ms": 500, "retry_interval_ms": 2000}


@pytest.mark.parametrize("field,value", [("enabled", 1), ("confirm_ms", 0), ("confirm_ms", True),
    ("retry_interval_ms", -1), ("retry_interval_ms", float("inf"))])
def test_input_recovery_configuration_errors(tmp_path, field, value):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"]["input_recovery"][field] = value
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="input_recovery"):
        load_app_config(path)


@pytest.mark.parametrize("field", ["subscriber_queue_size", "subscriber_buff_size_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "50"])
def test_subscriber_sizes_require_positive_integers(tmp_path, field, value):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    payload["ros"]["topics"]["front_camera"][field] = value
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match=field):
        load_app_config(path)


def test_subscriber_defaults_and_custom_media_settings():
    config = load_app_config(Path("demo/custom_nuscenes.yaml"))
    assert config.topics["front_camera"].subscriber_queue_size == 1
    assert config.topics["front_camera"].subscriber_buff_size_bytes == 64*1024*1024
    assert config.topics["localization"].subscriber_queue_size == 50
    assert config.topics["localization"].subscriber_buff_size_bytes == 16*1024*1024


@pytest.mark.parametrize("value", ["", " ", ".", "..", "../camera", "/camera", "a/b", "a\\b", None, 2])
def test_raw_storage_names_must_be_single_directory_names(tmp_path, value):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    payload["ros"]["topics"]["front_camera"]["sensor_name"] = value
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="sensor.name"):
        load_app_config(path)


@pytest.mark.parametrize("keys", [("front_camera", "rear_camera"), ("top_lidar", "front_left_lidar")])
def test_raw_storage_names_must_be_unique_per_modality(tmp_path, keys):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    for key in keys:
        payload["ros"]["topics"][key]["sensor_name"] = "DUPLICATE"
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="sensor_name values must be unique"):
        load_app_config(path)


def test_sensor_name_defaults_to_key_and_legacy_channels_are_ignored(tmp_path):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    for topic in payload["ros"]["topics"].values():
        topic.pop("sensor_name", None)
    raw = payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"]
    raw["channels"] = {"unused_legacy_key": "IGNORED"}
    path = tmp_path / "old.yaml"
    path.write_text(yaml.safe_dump(payload))
    config = load_app_config(path)
    assert all(topic.sensor_name == key for key, topic in config.topics.items())
    assert "channels" not in config.pipelines["custom_nuscenes_raw"].raw_recording


@pytest.mark.parametrize("change", [
    "missing_sync", "root_conflict", "missing_rule", "extra_rule", "self_reference", "cycle",
    "unknown_reference", "pose_reference", "root_rule", "reversed", "nan", "boolean",
    "missing_bound", "string_bound", "zero_wait", "negative_gap", "invalid_fps", "zero_fps",
])
def test_explicit_sync_configuration_errors(tmp_path, change):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    raw = payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"]
    sync = raw["sync"]
    rules = sync["rules"]
    rule = rules["front_camera"]
    if change == "missing_sync": raw.pop("sync")
    elif change == "root_conflict": sync["reference_key"] = "top_lidar"
    elif change == "missing_rule": rules.pop("front_camera")
    elif change == "extra_rule": rules["unknown"] = dict(rule)
    elif change == "root_rule": rules[sync["reference_key"]] = dict(rule)
    elif change == "self_reference": rule["reference_key"] = "front_camera"
    elif change == "cycle":
        rule["reference_key"] = "rear_camera"
        rules["rear_camera"]["reference_key"] = "front_camera"
    elif change == "unknown_reference": rule["reference_key"] = "missing"
    elif change == "pose_reference": rule["reference_key"] = "localization"
    elif change == "reversed": rule.update(min_offset_ms=10, max_offset_ms=-10)
    elif change == "nan": rule["min_offset_ms"] = float("nan")
    elif change == "boolean": rule["max_offset_ms"] = True
    elif change == "missing_bound": rule.pop("min_offset_ms")
    elif change == "string_bound": rule["min_offset_ms"] = "-20"
    elif change == "zero_wait": sync["wait_timeout_ms"] = 0
    elif change == "negative_gap": sync["max_main_gap_ms"] = -1
    elif change == "invalid_fps": raw["max_fps"] = float("inf")
    elif change == "zero_fps": raw["max_fps"] = 0
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match="raw_recording"):
        load_app_config(path)


def test_rules_are_normalized_in_reference_order(tmp_path):
    payload = yaml.safe_load(Path("demo/custom_nuscenes.yaml").read_text())
    sync = payload["pipelines"]["custom_nuscenes_raw"]["raw_recording"]["sync"]
    sync["rules"] = dict(reversed(list(sync["rules"].items())))
    sync["rules"]["front_camera"].update(min_offset_ms=-30, max_offset_ms=10)
    sync["rules"]["rear_camera"].update(min_offset_ms=10, max_offset_ms=30)
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(payload, sort_keys=False))
    actual = load_app_config(path).pipelines["custom_nuscenes_raw"].raw_recording["sync"]
    seen = {actual["reference_key"]}
    for key, rule in actual["rules"].items():
        assert rule["reference_key"] in seen
        seen.add(key)


def test_replay_template_has_only_required_topics_and_disables_speed():
    from data_collect_dag.config_summary import format_config
    config = load_app_config(Path('demo/custom_nuscenes_test.yaml'))
    original = load_app_config(Path('demo/custom_nuscenes.yaml'))
    pipeline = config.pipelines['custom_nuscenes_raw']
    assert len(config.topics) == 11
    assert 'iccp_status' not in config.topics
    assert set(pipeline.topics) == set(config.topics)
    assert pipeline.raw_recording['speed_source'] is None
    assert original.pipelines['custom_nuscenes_raw'].raw_recording['speed_source'] == 'iccp_status'
    assert pipeline.raw_recording['sync'] == original.pipelines['custom_nuscenes_raw'].raw_recording['sync']
    assert pipeline.time_delay_ms == 5000
    assert 'Raw speed gate: disabled' in format_config(config, pipeline.name)


def test_omitted_speed_source_is_still_a_configuration_error(tmp_path):
    payload = yaml.safe_load(Path('demo/custom_nuscenes_test.yaml').read_text())
    del payload['pipelines']['custom_nuscenes_raw']['raw_recording']['speed_source']
    path = tmp_path/'invalid.yaml'
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match='speed_source'):
        load_app_config(path)
