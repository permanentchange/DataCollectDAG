"""Bidirectional calibration, installed init, and preflight failure contracts."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from data_collect_dag.calibration import extrinsic_pair, read_extrinsics
from data_collect_dag.cli import main
from data_collect_dag.config_templates import export_config_templates, read_templates
from data_collect_dag.nodes.recording import RecordGroupNode


def localization(path):
    path.write_text(yaml.safe_dump({"extrinsics": {"schema_version": 2, "sensors": {
        "lidar_main": {"parent_frame": "base_link", "child_frame": "lidar",
                       "xyz_m": [10, -5, 2], "quaternion_xyzw": [0, 0, 1, 1]},
    }}}))
    return path


def test_nontrivial_pair_both_directions():
    matrix = np.array([[0, -1, 0, 4], [1, 0, 0, -3], [0, 0, 1, 2], [0, 0, 0, 1.]])
    for direction in ("base2sensor", "sensor2base"):
        pair = extrinsic_pair(matrix, direction=direction)
        np.testing.assert_array_equal(pair[direction], matrix)
        forward, backward = read_extrinsics(pair, "camera")
        np.testing.assert_allclose(forward @ backward, np.eye(4), rtol=0, atol=1e-12)


@pytest.mark.parametrize("problem", ["singular", "nan", "shape", "bottom", "strings"])
def test_invalid_transform_rejected(problem):
    matrix = np.eye(4)
    if problem == "singular":
        matrix[0] = 0
    elif problem == "nan":
        matrix[0, 0] = np.nan
    elif problem == "shape":
        matrix = np.eye(3)
    elif problem == "bottom":
        matrix[3, 0] = 1
    else:
        matrix = matrix.astype(str)
    with pytest.raises(ValueError, match="invalid or singular"):
        extrinsic_pair(matrix)


@pytest.mark.parametrize("problem", ["legacy", "inconsistent", "missing"])
def test_camera_pair_requires_new_consistent_fields(problem):
    pair = extrinsic_pair(np.eye(4))
    if problem == "legacy":
        pair["base2camera"] = pair.pop("base2sensor")
    elif problem == "inconsistent":
        pair["base2sensor"][0][3] = 2
    else:
        pair.pop("sensor2base")
    with pytest.raises(ValueError):
        read_extrinsics(pair, "/camera")


def test_init_override_rebases_all_lidars_and_preserves_cameras(tmp_path, monkeypatch):
    source = json.loads(read_templates()["calibration/sa9/cali.json"])
    path = localization(tmp_path / "localization.yaml")
    destination = tmp_path / "exported"
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "init", str(destination),
                                     "--car-id", "SA9", "--localization", str(path)])
    assert main() == 0
    updated = json.loads((destination / "calibration/sa9/cali.json").read_text())
    assert updated["images"] == source["images"]
    base = np.array([[0, -1, 0, 10], [1, 0, 0, -5], [0, 0, 1, 2], [0, 0, 0, 1.]])
    old_main = np.array(source["pointclouds"]["/rslidar_points"]["sensor2base"])
    for topic, entry in updated["pointclouds"].items():
        forward, backward = read_extrinsics(entry, topic)
        old = np.array(source["pointclouds"][topic]["sensor2base"])
        np.testing.assert_allclose(forward, base @ np.linalg.inv(old_main) @ old, rtol=0, atol=1e-7)
        np.testing.assert_allclose(forward @ backward, np.eye(4), rtol=0, atol=1e-6)
        if topic != "/rslidar_points":
            assert entry["sensor2lidar0"] == source["pointclouds"][topic]["sensor2lidar0"]


@pytest.mark.parametrize("problem", ["no_car", "missing", "invalid", "bad_relative"])
def test_init_override_preflights_before_writes(tmp_path, monkeypatch, problem):
    path = localization(tmp_path / "localization.yaml")
    car = "sa9"
    if problem == "no_car":
        car = None
    elif problem == "missing":
        path = tmp_path / "missing.yaml"
    elif problem == "invalid":
        path.write_text("extrinsics: [")
    else:
        templates = read_templates()
        payload = json.loads(templates["calibration/sa9/cali.json"])
        payload["pointclouds"]["/livox/lidar_lf"]["sensor2lidar0"] = {}
        templates["calibration/sa9/cali.json"] = json.dumps(payload).encode()
        monkeypatch.setattr("data_collect_dag.config_templates.read_templates", lambda: templates)
    destination = tmp_path / "exported"
    with pytest.raises((ValueError, FileNotFoundError)):
        export_config_templates(destination, car_id=car, localization=path)
    assert not destination.exists()


def test_force_invalid_override_preserves_existing_files(tmp_path):
    destination = export_config_templates(tmp_path / "exported", car_id="sa9")
    before = {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
    with pytest.raises(FileNotFoundError):
        export_config_templates(destination, force=True, car_id="sa9", localization=tmp_path / "missing")
    assert before == {p.relative_to(destination): p.read_bytes() for p in destination.rglob("*") if p.is_file()}


def test_init_localization_does_not_import_optional_packages(tmp_path):
    path = localization(tmp_path / "localization.yaml")
    script = '''
import sys
from pathlib import Path
from data_collect_dag.config_templates import export_config_templates
export_config_templates(Path(sys.argv[1]), car_id="sa9", localization=Path(sys.argv[2]))
assert not {"cv2", "torch", "torchvision", "ultralytics", "rclpy", "rospy"}.intersection(sys.modules)
'''
    subprocess.run([sys.executable, "-c", script, str(tmp_path / "exported"), str(path)],
                   check=True, capture_output=True, text=True, timeout=20)


def test_recording_rejects_missing_camera_before_media_setup():
    node = object.__new__(RecordGroupNode)
    node.config = {"sources": ["front"]}
    node.session = SimpleNamespace(calibration={"images": {}, "pointclouds": {}},
                                   app_config=SimpleNamespace(topics={"front": SimpleNamespace(role="image", topic="/front")}))
    with pytest.raises(ValueError, match="missing camera calibration for front"):
        node.setup()


def test_committed_resources_have_consistent_pairs():
    paths = list(Path("demo/calibration").glob("*/cali.json"))
    assert len(paths) == 20
    assert not {"sa1", "sa3", "sa5", "sa7", "sa20"}.intersection(p.parent.name for p in paths)
    for path in paths:
        payload = json.loads(path.read_text())
        for group in ("images", "pointclouds"):
            for topic, entry in payload[group].items():
                read_extrinsics(entry, f"{path}: {topic}")
    sa9 = json.loads(Path("demo/calibration/sa9/cali.json").read_text())
    assert len(sa9["images"]) == len(sa9["pointclouds"]) == 5


@pytest.mark.parametrize("field", ["camera_matrix", "resolution", "sensor2base", "base2sensor", "dist_coeffs"])
def test_recording_rejects_incomplete_camera(field):
    params = {**extrinsic_pair(np.eye(4)), "camera_matrix": np.eye(3).tolist(), "resolution": [1920, 1080],
              "dist_model": "equidistant", "dist_coeffs": [0, 0, 0, 0]}
    del params[field]
    node = object.__new__(RecordGroupNode)
    node.config = {"sources": ["front"]}
    node.session = SimpleNamespace(calibration={"images": {"/front": params}, "pointclouds": {}},
                                   app_config=SimpleNamespace(topics={"front": SimpleNamespace(role="image", topic="/front")}))
    with pytest.raises(ValueError, match="invalid camera calibration for front"):
        node.setup()
