from pathlib import Path
import json
import sys

import pytest
import yaml

from data_collect_dag.app import load_calibration
from data_collect_dag import __version__
from data_collect_dag.cli import main
from data_collect_dag.config import load_app_config
from data_collect_dag.config_templates import available_car_ids, export_config_templates, read_templates


def assert_calibration_matches_source(path: Path, payload: bytes) -> None:
    source = json.loads(payload)
    loaded = load_calibration(path)
    assert loaded["images"] == source["images"]
    assert loaded["pointclouds"] == {
        topic: entry["sensor2base"] for topic, entry in source["pointclouds"].items()
    }
    assert loaded["pointclouds"]


def test_export_rewrites_paths_and_loads_config_and_calibrations(tmp_path, monkeypatch):
    destination = tmp_path / "demo with spaces '引号'"
    templates = read_templates()
    assert export_config_templates(destination) == destination
    assert (destination / "models").is_dir()
    assert not list((destination / "models").iterdir())
    assert (destination / "calibration/sa4/cali.json").is_file()
    assert not (destination / "calibration/sa4/cali.json").is_symlink()
    assert not list((destination / "calibration").glob("*.json"))
    exported = yaml.safe_load((destination / "cfg.yaml").read_text())
    original = yaml.safe_load(templates["cfg.yaml"])
    assert exported["output"] == original["output"]
    assert exported["calibration"]["path"] == str(destination / "calibration/sa4/cali.json")
    for name, pipeline in exported["pipelines"].items():
        for node in pipeline["nodes"]:
            if "model_path" in node.get("config", {}):
                assert node["config"]["model_path"] == str(destination / "models/yolo26m.pt")
                node["config"]["model_path"] = "demo/models/yolo26m.pt"
        assert pipeline == original["pipelines"][name]
    monkeypatch.chdir(tmp_path)
    config = load_app_config(destination / "cfg.yaml")
    assert set(config.pipelines) == {"init", "x2", "x2_v2", "x2_v2_lidar_only"}
    assert config.topics["iccp_status"].msg_type == "vcu_msgs/msg/ICCPStatus"
    assert config.topics["iccp_status"].role == "vehicle_status"
    for name, pipeline in config.pipelines.items():
        assert ("iccp_status" in pipeline.topics) == (name != "x2_v2_lidar_only")
        assert ("speed_gate" in pipeline.nodes_by_id) == (name not in {"init", "x2_v2_lidar_only"})
    assert config.pipelines["x2"] == load_app_config(
        Path(__file__).resolve().parents[2] / "demo/cfg.yaml"
    ).pipelines["x2"]
    images = load_calibration(config.calibration_path)["images"]
    assert len(images) == 5
    assert set(images) == {
        config.topics[key].topic for key in config.pipelines["x2"].topics
        if config.topics[key].role == "image"
    }
    for name, payload in templates.items():
        if name.endswith(".json"):
            assert (destination / name).read_bytes() == payload
            assert_calibration_matches_source(destination / name, payload)


def test_conflict_is_preflighted_before_any_writes(tmp_path):
    destination = tmp_path / "demo"
    conflict = destination / "calibration/sa27/cali.json"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("user calibration")
    with pytest.raises(ValueError, match="--force"):
        export_config_templates(destination)
    assert conflict.read_text() == "user calibration"
    assert not (destination / "cfg.yaml").exists()
    assert not (destination / "models").exists()
    assert list(conflict.parent.iterdir()) == [conflict]


def test_force_only_overwrites_templates(tmp_path):
    destination = export_config_templates(tmp_path / "demo")
    (destination / "cfg.yaml").write_text("user config")
    weight = destination / "models/yolo26m.pt"
    weight.write_bytes(b"user model")
    extra = destination / "calibration/custom.json"
    extra.write_text("user calibration")
    export_config_templates(destination, force=True)
    assert "pipelines" in yaml.safe_load((destination / "cfg.yaml").read_text())
    assert weight.read_bytes() == b"user model"
    assert extra.read_text() == "user calibration"


@pytest.mark.parametrize("dangling", [False, True])
def test_file_symlinks_are_not_followed(tmp_path, dangling):
    destination = tmp_path / "demo"
    destination.mkdir()
    external = tmp_path / "external.yaml"
    if not dangling:
        external.write_text("outside data")
    (destination / "cfg.yaml").symlink_to(external)
    with pytest.raises(ValueError, match="--force"):
        export_config_templates(destination)
    export_config_templates(destination, force=True)
    assert not (destination / "cfg.yaml").is_symlink()
    if dangling:
        assert not external.exists()
    else:
        assert external.read_text() == "outside data"


@pytest.mark.parametrize("name", ["calibration", "models"])
def test_external_directory_symlinks_are_rejected_before_writes(tmp_path, name):
    destination = tmp_path / "demo"
    destination.mkdir()
    external = tmp_path / "outside"
    external.mkdir()
    (destination / name).symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink escapes"):
        export_config_templates(destination, force=True)
    assert not (destination / "cfg.yaml").exists()
    assert not list(external.iterdir())


def test_internal_directory_symlink_and_destination_alias_are_allowed(tmp_path):
    destination = tmp_path / "demo"
    (destination / "actual-calibration").mkdir(parents=True)
    (destination / "calibration").symlink_to("actual-calibration", target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(destination, target_is_directory=True)
    assert export_config_templates(alias) == destination
    assert (destination / "actual-calibration/sa4/cali.json").is_file()


@pytest.mark.parametrize("name", ["cfg.yaml", "calibration", "models"])
def test_nonreplaceable_directory_or_parent_file_is_preflighted(tmp_path, name):
    destination = tmp_path / "demo"
    destination.mkdir()
    target = destination / name
    if name == "cfg.yaml":
        target.mkdir()
    else:
        target.write_text("not a directory")
    with pytest.raises(ValueError, match="directory"):
        export_config_templates(destination, force=True)
    assert not (destination / "calibration/sa4/cali.json").exists()


def test_editable_install_uses_live_demo_files(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    demo = root / "demo"
    demo.mkdir(parents=True)
    (root / "pyproject.toml").touch()
    (demo / "custom.yaml").write_text("value: live\n")
    monkeypatch.setattr("data_collect_dag.config_templates.__file__", str(root / "src/data_collect_dag/config_templates.py"))
    assert read_templates() == {"custom.yaml": b"value: live\n"}
    (demo / "custom.yaml").write_text("value: changed\n")
    assert read_templates() == {"custom.yaml": b"value: changed\n"}


@pytest.mark.parametrize("arguments", [
    [], ["init", "demo", "--config", "cfg.yaml"],
    ["init", "demo", "--background"],
    ["init", "demo", "--clean", "0"],
    ["--config", "cfg.yaml", "--force"],
])
def test_invalid_cli_modes(arguments, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["data_collect_dag"] + arguments)
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_cli_exports_without_runtime_and_reports_conflicts(tmp_path, monkeypatch, capsys):
    destination = tmp_path / "demo"
    def forbidden(*args, **kwargs):
        raise AssertionError("export must not construct the runtime")
    monkeypatch.setattr("data_collect_dag.app.AppRuntime", forbidden)
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "init", str(destination)])
    assert main() == 0
    printed = capsys.readouterr().out
    assert "x2" in printed and str(destination / "cfg.yaml") in printed
    assert "calibrations: all cars; config car: sa4" in printed
    assert main() == 1
    assert "--force" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "init", str(destination), "--force"])
    assert main() == 0


@pytest.mark.parametrize("car_id", ["sa8", "sa10", "sa12", "sa13", "sa15"])
def test_lidar_only_templates_are_available(car_id):
    templates = read_templates()
    assert car_id in available_car_ids(templates)
    calibration = json.loads(templates[f"calibration/{car_id}/cali.json"])
    assert calibration["images"] == {}
    assert len(calibration["pointclouds"]) == 5


@pytest.mark.parametrize("car_id", available_car_ids(read_templates()))
def test_each_available_car_can_be_exported_alone(tmp_path, car_id):
    templates = read_templates()
    destination = export_config_templates(tmp_path / "selected", car_id=car_id)
    assert {path.name for path in (destination / "calibration").iterdir()} == {car_id}
    assert (destination / "calibration" / car_id / "cali.json").read_bytes() == templates[f"calibration/{car_id}/cali.json"]
    config = load_app_config(destination / "cfg.yaml")
    assert config.calibration_path == destination / "calibration" / car_id / "cali.json"
    assert_calibration_matches_source(config.calibration_path, templates[f"calibration/{car_id}/cali.json"])
    clouds = load_calibration(config.calibration_path)["pointclouds"]
    assert config.topics["top_lidar"].topic == "/rslidar_points"
    assert config.topics["top_lidar_scope"].topic == "/tanway/scope"
    init = config.pipelines["init"]
    expected = "top_lidar_scope" if "/tanway/scope" in clouds else "top_lidar"
    assert init.nodes_by_id["sync_top_lidar"].config["source"] == expected
    assert all(config.topics[key].topic in clouds for key in init.topics
               if config.topics[key].role == "pointcloud")
    assert (destination / "models").is_dir()


@pytest.mark.parametrize("car_id,normalized", [("SA14", "sa14"), ("sA4", "sa4"), ("SA15", "sa15"), ("sa15", "sa15")])
def test_car_selection_is_case_insensitive(tmp_path, car_id, normalized):
    destination = export_config_templates(tmp_path / "demo", car_id=car_id)
    config = load_app_config(destination / "cfg.yaml")
    assert config.calibration_path == destination / "calibration" / normalized / "cali.json"
    assert {path.name for path in (destination / "calibration").iterdir()} == {normalized}


@pytest.mark.parametrize("car_id", ["sa999", "", "../sa4", "/sa4", "sa4/..", "sa4\\..", "sa4 "])
def test_invalid_car_fails_before_writes_and_lists_available_cars(tmp_path, car_id):
    destination = tmp_path / "demo"
    with pytest.raises(ValueError, match="unknown car ID") as error:
        export_config_templates(destination, car_id=car_id)
    assert "available car IDs:" in str(error.value)
    assert "sa4" in str(error.value) and "sa14" in str(error.value)
    assert f"installed template version: {__version__}" in str(error.value)
    assert "same Python environment" in str(error.value)
    assert not destination.exists()


def test_selected_car_exports_additional_nested_json_files(tmp_path, monkeypatch):
    templates = read_templates()
    templates["calibration/sa14/extra/details.json"] = b'{"extra": true}'
    monkeypatch.setattr("data_collect_dag.config_templates.read_templates", lambda: templates)
    destination = export_config_templates(tmp_path / "demo", car_id="sa14")
    assert (destination / "calibration/sa14/extra/details.json").read_bytes() == b'{"extra": true}'
    assert not (destination / "calibration/sa4").exists()


def test_force_switching_cars_preserves_other_cars_legacy_files_and_models(tmp_path):
    destination = export_config_templates(tmp_path / "demo", car_id="sa4")
    previous = destination / "calibration/sa4/cali.json"
    previous.write_bytes(b"user's SA4 calibration")
    legacy = destination / "calibration/cali.json"
    legacy.write_bytes(b"legacy calibration")
    weight = destination / "models/yolo26m.pt"
    weight.write_bytes(b"user model")
    export_config_templates(destination, force=True, car_id="sa14")
    assert previous.read_bytes() == b"user's SA4 calibration"
    assert legacy.read_bytes() == b"legacy calibration"
    assert weight.read_bytes() == b"user model"
    assert load_app_config(destination / "cfg.yaml").calibration_path == destination / "calibration/sa14/cali.json"


def test_unselected_car_conflict_is_ignored(tmp_path):
    destination = tmp_path / "demo"
    unselected = destination / "calibration/sa14/cali.json"
    unselected.parent.mkdir(parents=True)
    unselected.write_bytes(b"user's SA14 calibration")
    export_config_templates(destination, car_id="sa4")
    assert unselected.read_bytes() == b"user's SA14 calibration"


def test_selected_car_directory_cannot_escape_destination(tmp_path):
    destination = tmp_path / "demo"
    (destination / "calibration").mkdir(parents=True)
    external = tmp_path / "outside"
    external.mkdir()
    (destination / "calibration/sa14").symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink escapes"):
        export_config_templates(destination, car_id="sa14", force=True)
    assert not (destination / "cfg.yaml").exists()
    assert not list(external.iterdir())


def test_force_replaces_selected_calibration_symlink_not_its_target(tmp_path):
    destination = tmp_path / "demo"
    target = destination / "calibration/sa14/cali.json"
    target.parent.mkdir(parents=True)
    external = tmp_path / "external.json"
    external.write_bytes(b"outside calibration")
    target.symlink_to(external)
    with pytest.raises(ValueError, match="--force"):
        export_config_templates(destination, car_id="sa14")
    export_config_templates(destination, car_id="sa14", force=True)
    assert not target.is_symlink()
    assert load_calibration(target)["pointclouds"]
    assert external.read_bytes() == b"outside calibration"


def test_cli_selected_car_and_unknown_car_report_without_runtime(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("export must not construct a runtime")
    monkeypatch.setattr("data_collect_dag.app.AppRuntime", forbidden)
    destination = tmp_path / "demo"
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "init", str(destination), "--car-id", "SA14"])
    assert main() == 0
    assert "calibrations: sa14; config car: sa14" in capsys.readouterr().out
    assert not (destination / "calibration/sa4").exists()
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "init", str(tmp_path / "invalid"), "--car-id", "sa999"])
    assert main() == 1
    printed = capsys.readouterr().err
    assert "configuration export failed:" in printed and "available car IDs:" in printed
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("ros_version", [1, 2])
def test_sa15_main_lidar_keeps_both_capture_profiles_distinct(tmp_path, ros_version):
    destination = export_config_templates(tmp_path / "sa15", car_id="SA15", ros_version=ros_version)
    config = load_app_config(destination / "cfg.yaml")
    assert config.ros_version == ros_version
    assert config.topics["top_lidar"].topic == "/rslidar_points"
    assert config.topics["top_lidar_scope"].topic == "/tanway/scope"
    assert config.topics["top_lidar"].sensor_name == config.topics["top_lidar_scope"].sensor_name == "top_lidar"
    assert config.pipelines["x2_v2_lidar_only"].main_source == "top_lidar_scope"
    assert config.pipelines["x2"].nodes_by_id["sync_top_lidar"].config["source"] == "top_lidar"
    assert config.pipelines["x2_v2"].nodes_by_id["sync_top_lidar"].config["source"] == "top_lidar_scope"
    init = config.pipelines["init"]
    assert init.nodes_by_id["sync_top_lidar"].config["source"] == "top_lidar_scope"
    assert "top_lidar_scope" in init.topics and "top_lidar" not in init.topics
    clouds = load_calibration(config.calibration_path)["pointclouds"]
    assert "/tanway/scope" in clouds
    assert "/rslidar_points" not in clouds
    original = yaml.safe_load(read_templates()["cfg.yaml"])
    exported = yaml.safe_load((destination / "cfg.yaml").read_text())
    for name in ("x2", "x2_v2", "x2_v2_lidar_only"):
        assert exported["pipelines"][name] == original["pipelines"][name]



def test_switch_main_lidar_back_to_rslidar_with_force(tmp_path):
    destination = export_config_templates(tmp_path / "demo", car_id="sa15")
    export_config_templates(destination, car_id="sa4", force=True)
    config = load_app_config(destination / "cfg.yaml")
    assert config.topics["top_lidar"].topic == "/rslidar_points"
    assert config.topics["top_lidar_scope"].topic == "/tanway/scope"
    assert config.pipelines["init"].nodes_by_id["sync_top_lidar"].config["source"] == "top_lidar"
    assert (destination / "calibration/sa15/cali.json").is_file()


@pytest.mark.parametrize("problem", ["ambiguous", "missing"])
def test_unclear_main_lidar_fails_before_template_writes(tmp_path, monkeypatch, problem):
    templates = read_templates()
    key = "calibration/sa15/cali.json"
    payload = json.loads(templates[key])
    if problem == "ambiguous":
        payload["pointclouds"]["/other"] = {"sensor2base": []}
    else:
        payload["pointclouds"]["/tanway/scope"]["sensor2lidar0"] = {}
    templates[key] = json.dumps(payload).encode()
    monkeypatch.setattr("data_collect_dag.config_templates.read_templates", lambda: templates)
    destination = tmp_path / "demo"
    with pytest.raises(ValueError, match="exactly one main lidar"):
        export_config_templates(destination, car_id="sa15")
    assert not destination.exists()


def test_unrecognized_main_lidar_topic_is_not_silently_aliased(tmp_path, monkeypatch):
    templates = read_templates()
    key = "calibration/sa15/cali.json"
    payload = json.loads(templates[key])
    payload["pointclouds"]["/different_main"] = payload["pointclouds"].pop("/tanway/scope")
    templates[key] = json.dumps(payload).encode()
    monkeypatch.setattr("data_collect_dag.config_templates.read_templates", lambda: templates)
    destination = tmp_path / "exported"
    with pytest.raises(ValueError, match="no unique main lidar key"):
        export_config_templates(destination, car_id="sa15")
    assert not destination.exists()
