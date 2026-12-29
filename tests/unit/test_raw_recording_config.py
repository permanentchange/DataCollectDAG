from pathlib import Path
from types import SimpleNamespace

import numpy as np

import pytest
import yaml

from data_collect_dag.config import ConfigError, load_app_config


def test_raw_pipeline_uses_real_nodes_and_existing_sync_precision():
    config = load_app_config(Path("demo/cfg.yaml"))
    pipeline = config.pipelines["x2"]
    assert pipeline.runtime.sample_workers > 1
    assert pipeline.continuity.target_sec == 10
    assert pipeline.continuity.save_queue_size >= 101
    assert pipeline.nodes_by_id["recording_gate"].node_type == "recording_gate"
    assert pipeline.successors["start"] == ["recording_gate"]
    assert pipeline.successors["recording_gate"] == ["speed_gate"]
    assert pipeline.predecessors["sync_front_left_lidar"] == ["sync_top_lidar"]
    assert pipeline.predecessors["end"] == ["save"]
    assert pipeline.nodes_by_id["save"].node_type == "record_group"
    assert len(pipeline.nodes_by_id["save"].inputs) == 10
    top = pipeline.nodes_by_id["sync_top_lidar"].config
    corner = pipeline.nodes_by_id["sync_front_left_lidar"].config
    assert (top["min_offset_ms"], top["max_offset_ms"]) == (-50, 50)
    assert (corner["min_offset_ms"], corner["max_offset_ms"]) == (-20, 20)


@pytest.mark.parametrize("change, message", [
    (lambda p: p.update(raw_recording={}), "unknown field"),
    (lambda p: p.update(continuity={"save_queue_size": 0}), "save_queue_size"),
    (lambda p: p.update(continuity={"pose_queue_size": 1.5}), "pose_queue_size"),
    (lambda p: p.update(continuity={"other": 1}), "unknown fields"),
    (lambda p: p.pop("continuity"), "record_group"),
    (lambda p: p["runtime"].update(sample_workers=0), "sample_workers"),
    (lambda p: p["nodes"][-2]["inputs"].pop("top_lidar"), "sources"),
    (lambda p: p["nodes"][-2]["config"].update(pose_source="top_lidar"), "pose_source"),
    (lambda p: next(n for n in p["nodes"] if n["type"] == "time_sync")["config"].update(min_offset_ms=100), "offset bounds"),
    (lambda p: next(n for n in p["nodes"] if n["type"] == "recording_gate").setdefault("config", {}).update(warmup_ms=0), "warmup_ms"),
    (lambda p: next(n for n in p["nodes"] if n["type"] == "recording_gate").setdefault("config", {}).update(warmup_ms=1e-7), "warmup_ms"),
    (lambda p: p["edges"].append(["start", "speed_gate"]), "only successor"),
    (lambda p: p["topics"].remove("localization"), "recording_gate inputs"),
])
def test_continuity_static_validation(tmp_path, change, message):
    payload = yaml.safe_load(Path("demo/cfg.yaml").read_text())
    change(payload["pipelines"]["x2"])
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ConfigError, match=message):
        load_app_config(path)


@pytest.mark.parametrize("pipeline_name", ["x2", "x2_v2", "x2_v2_lidar_only"])
@pytest.mark.parametrize("problem", ["missing", "shape", "nonfinite", "last_row"])
def test_record_group_rejects_invalid_lidar_calibration(tmp_path, pipeline_name, problem):
    from data_collect_dag.app import load_calibration
    from data_collect_dag.nodes.recording import RecordGroupNode

    from data_collect_dag.config_templates import export_config_templates
    car = "sa9" if pipeline_name == "x2" else "sa15"
    config = load_app_config(export_config_templates(tmp_path, car_id=car) / "cfg.yaml")
    calibration = load_calibration(config.calibration_path)
    sink = next(node for node in config.pipelines[pipeline_name].nodes_by_id.values()
                if node.node_type == "record_group")
    session = SimpleNamespace(app_config=config, calibration=calibration)
    if pipeline_name == "x2_v2":
        calibration["images"] = load_calibration(Path("demo/calibration/sa9/cali.json"))["images"]
    node = RecordGroupNode(sink, session)
    node.setup()
    key = "top_lidar" if pipeline_name == "x2" else "top_lidar_scope"
    topic = config.topics[key].topic
    clouds = calibration["pointclouds"]
    if problem == "missing":
        del clouds[topic]
        clouds["/different_lidar"] = np.eye(4).tolist()
    elif problem == "shape":
        clouds[topic] = np.eye(3).tolist()
    elif problem == "nonfinite":
        clouds[topic][0][0] = float("nan")
    else:
        clouds[topic][3][3] = 0
    with pytest.raises(ValueError, match=f"pointcloud extrinsics for {key}"):
        node.setup()


def test_record_group_rejects_wrong_hardware_profile(tmp_path):
    from data_collect_dag.app import load_calibration
    from data_collect_dag.config_templates import export_config_templates
    from data_collect_dag.nodes.recording import RecordGroupNode

    config = load_app_config(export_config_templates(tmp_path, car_id="sa15") / "cfg.yaml")
    session = SimpleNamespace(app_config=config, calibration=load_calibration(config.calibration_path))
    with pytest.raises(ValueError, match="missing pointcloud extrinsics for top_lidar"):
        RecordGroupNode(config.pipelines["x2"].nodes_by_id["save"], session).setup()
    RecordGroupNode(config.pipelines["x2_v2_lidar_only"].nodes_by_id["save"], session).setup()
