import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np
import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
CALI_PARSER_PATH = ROOT / "tools" / "cali_parser.py"


def load_cali_parser():
    spec = importlib.util.spec_from_file_location("cali_parser", CALI_PARSER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_resolve_output_path_defaults_to_vehicle_cali_json():
    parser = load_cali_parser()

    assert parser.resolve_output_path(Path("/tmp/vehicle"), None) == Path("/tmp/vehicle/cali.json")


def test_resolve_output_path_expands_explicit_output_path():
    parser = load_cali_parser()

    assert parser.resolve_output_path(Path("/tmp/vehicle"), Path("~/cali.json")) == Path.home() / "cali.json"


def write_camera(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fs = cv2.FileStorage(str(path), cv2.FILE_STORAGE_WRITE)
    try:
        fs.write("topic", "/camera")
        fs.write("camera_matrix", np.eye(3))
        fs.write("dist_coeffs", np.array([[0.1], [-0.02], [0.003], [-0.004]]))
        fs.write("resolution", np.array([[1920], [1080]]))
        fs.write("base2camera", np.eye(4))
    finally:
        fs.release()


def make_vehicle(path: Path) -> Path:
    freespace = path / "freespace"
    freespace.mkdir(parents=True)
    transform = np.eye(4)
    transform[0, 3] = 1.123456789
    (freespace / "freespace.yaml").write_text(yaml.safe_dump({
        "lidar": {
            "rslidar2base": transform.tolist(),
            "auxiliary_lidar_topic": ["/aux"],
            "aux_lidar_calib_file": str(freespace / "lidar_ref.json"),
        },
    }), encoding="utf-8")
    (freespace / "lidar_ref.json").write_text("2 0 0 1 0 0 0\n", encoding="utf-8")
    return path


def convert(vehicle: Path, output: Path, legacy: bool = False) -> subprocess.CompletedProcess:
    command = ([str(CALI_PARSER_PATH)] if legacy else
               [str(ROOT / "tools/toolkit.py"), "calibration", "convert"])
    return subprocess.run(
        [sys.executable, *command, str(vehicle), "-o", str(output)],
        capture_output=True, text=True, timeout=20, cwd=vehicle.parent,
    )


def test_camera_conversion_outputs_explicit_model_and_preserves_coefficients(tmp_path):
    parser = load_cali_parser()
    path = tmp_path / "camera.yaml"
    write_camera(path)
    result = parser.parse_camera_yaml(path)["/camera"]
    assert result["dist_model"] == "equidistant"
    assert result["dist_coeffs"] == [0.1, -0.02, 0.003, -0.004]
    assert "is_fisheye" not in result and "distortion_model" not in result


@pytest.mark.parametrize("empty_camera_dir", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_lidar_only_conversion(tmp_path, empty_camera_dir, legacy):
    vehicle = make_vehicle(tmp_path / "SA3")
    if empty_camera_dir:
        (vehicle / "camera").mkdir()
    output = tmp_path / "output" / "cali.json"
    result = convert(vehicle, output, legacy)
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text())
    assert payload["images"] == {}
    assert set(payload["pointclouds"]) == {"/rslidar_points", "/aux"}
    assert payload["pointclouds"]["/rslidar_points"]["sensor2base"][0][3] == 1.12345679
    assert payload["pointclouds"]["/aux"]["sensor2base"][0][3] == 3.12345679
    assert "camera count: 0" in result.stdout
    assert "pointcloud count: 2" in result.stdout


def test_conversion_with_camera_preserves_both_sensor_types(tmp_path):
    vehicle = make_vehicle(tmp_path / "SA4")
    write_camera(vehicle / "camera" / "front.yaml")
    output = tmp_path / "output" / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text())
    assert payload["images"]["/camera"]["dist_coeffs"] == [0.1, -0.02, 0.003, -0.004]
    assert set(payload["pointclouds"]) == {"/rslidar_points", "/aux"}
    assert "camera count: 1" in result.stdout


@pytest.mark.parametrize("problem", ["camera_file", "invalid_yaml", "duplicate", "lidar_ref", "freespace"])
def test_invalid_calibration_does_not_write_output(tmp_path, problem):
    vehicle = make_vehicle(tmp_path / "SA3")
    camera = vehicle / "camera"
    if problem == "camera_file":
        camera.write_text("not a directory")
    elif problem == "invalid_yaml":
        camera.mkdir()
        (camera / "front.yaml").write_text("%YAML:1.0\n---\nother: 1\n")
    elif problem == "duplicate":
        write_camera(camera / "front.yaml")
        write_camera(camera / "back.yaml")
    elif problem == "lidar_ref":
        (vehicle / "freespace" / "lidar_ref.json").write_text("invalid\n")
    else:
        (vehicle / "freespace" / "freespace.yaml").unlink()
    output = tmp_path / "output" / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert not output.parent.exists()
    output.parent.mkdir()
    output.write_text("existing output")
    assert convert(vehicle, output).returncode != 0
    assert output.read_text() == "existing output"


def test_batch_conversion_continues_after_missing_freespace(tmp_path):
    source = tmp_path / "source"
    (source / "SA2").mkdir(parents=True)
    make_vehicle(source / "SA3")
    with_camera = make_vehicle(source / "SA4")
    write_camera(with_camera / "camera" / "front.yaml")
    output = tmp_path / "output"
    output.mkdir()
    unrelated = output / "keep.txt"
    unrelated.write_text("keep")
    result = subprocess.run(
        ["bash", str(ROOT / "tools/batch_cali_parser.sh"), "-i", str(source),
         "-o", str(output), "--python", sys.executable, "SA2", "sa3", "SA4"],
        capture_output=True, text=True, timeout=20, cwd=tmp_path,
    )
    assert result.returncode == 1
    assert "Summary: 2 succeeded, 1 failed" in result.stdout
    assert "Failed vehicles: SA2" in result.stderr
    assert "needs usr_param/lidar_extrinsic.json or freespace/freespace.yaml" in result.stderr
    assert json.loads((output / "sa3/cali.json").read_text())["images"] == {}
    assert "/camera" in json.loads((output / "sa4/cali.json").read_text())["images"]
    assert not (output / "sa2").exists()
    assert unrelated.read_text() == "keep"


def test_batch_dry_run_accepts_lidar_only_without_python_or_writes(tmp_path):
    source = tmp_path / "source"
    make_vehicle(source / "SA3")
    (source / "SA2").mkdir()
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", str(ROOT / "tools/batch_cali_parser.sh"), "-i", str(source),
         "-o", str(output), "--python", str(tmp_path / "no-python"),
         "--dry-run", "SA1", "SA2", "SA3"],
        capture_output=True, text=True, timeout=20, cwd=tmp_path,
    )
    assert result.returncode == 1
    assert "Dry run: 1 ready, 2 failed" in result.stdout
    assert "vehicle directory not found:" in result.stderr
    assert "Failed vehicles: SA1 SA2" in result.stderr
    assert "calibration convert" in result.stdout
    assert not output.exists()


def make_new_vehicle(path: Path, with_base: bool = True) -> Path:
    params = path / "usr_param"
    params.mkdir(parents=True, exist_ok=True)
    data = {
        "car_id": path.name,
        "lidars": [
            {"id": 2, "topic": "/livox/lidar_rf", "extrinsic_to_lidar0": {
                "t_xyz": [2, 0, 0], "q_wxyz": [1, 0, 0, 0]}},
            {"id": 0, "topic": "/tanway/scope"},
            {"id": 1, "topic": "/livox/lidar_lf", "extrinsic_to_lidar0": {
                "t_xyz": [0, 1, 0], "q_wxyz": [1, 0, 0, 1]}},
        ],
    }
    (params / "lidar_extrinsic.json").write_text(json.dumps(data))
    (params / "freespace.yaml").write_text("freespace:\n  self_range_front: 2.01\n")
    if with_base:
        (params / "lidar0_to_base.json").write_text(json.dumps(
            [[0, -1, 0, 10], [1, 0, 0, 20], [0, 0, 1, 30], [0, 0, 0, 1]]))
    return path


def test_new_format_composes_lidar0_to_base_and_keeps_topics(tmp_path):
    vehicle = make_new_vehicle(tmp_path / "SA15")
    write_camera(vehicle / "camera" / "front.yaml")
    output = tmp_path / "out.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    data = json.loads(output.read_text())
    assert "/camera" in data["images"]
    clouds = data["pointclouds"]
    assert set(clouds) == {"/tanway/scope", "/livox/lidar_lf", "/livox/lidar_rf"}
    np.testing.assert_allclose(clouds["/tanway/scope"]["sensor2base"],
                               [[0, -1, 0, 10], [1, 0, 0, 20], [0, 0, 1, 30], [0, 0, 0, 1]])
    np.testing.assert_allclose(clouds["/livox/lidar_lf"]["sensor2base"],
                               [[-1, 0, 0, 9], [0, -1, 0, 20], [0, 0, 1, 30], [0, 0, 0, 1]])
    np.testing.assert_allclose(np.array(clouds["/livox/lidar_rf"]["sensor2base"])[:3, 3], [10, 22, 30])
    assert clouds["/livox/lidar_lf"]["sensor2lidar0"]["qw"] == 1


def test_new_format_requires_base_even_if_legacy_exists(tmp_path):
    vehicle = make_vehicle(tmp_path / "SA15")
    make_new_vehicle(vehicle, with_base=False)
    output = tmp_path / "cali.json"
    output.write_text("keep")
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert "lidar0-to-base" in result.stderr
    assert output.read_text() == "keep"
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools/toolkit.py"), "calibration", "convert",
         str(vehicle), "-o", str(output), "--lidar0-is-base"],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    clouds = json.loads(output.read_text())["pointclouds"]
    np.testing.assert_allclose(clouds["/tanway/scope"]["sensor2base"], np.eye(4))
    np.testing.assert_allclose(np.array(clouds["/livox/lidar_rf"]["sensor2base"])[:3, 3], [2, 0, 0])


@pytest.mark.parametrize("problem", ["missing_zero", "duplicate_id", "duplicate_topic", "zero_quaternion",
                                     "nan_translation", "bad_car_id", "bad_base", "missing_extrinsic"])
def test_invalid_new_format_preserves_existing_output(tmp_path, problem):
    vehicle = make_new_vehicle(tmp_path / "SA15")
    path = vehicle / "usr_param/lidar_extrinsic.json"
    data = json.loads(path.read_text())
    if problem == "missing_zero":
        del data["lidars"][1]
    elif problem == "duplicate_id":
        data["lidars"][2]["id"] = 2
    elif problem == "duplicate_topic":
        data["lidars"][2]["topic"] = "livox/lidar_rf"
    elif problem == "zero_quaternion":
        data["lidars"][0]["extrinsic_to_lidar0"]["q_wxyz"] = [0, 0, 0, 0]
    elif problem == "nan_translation":
        data["lidars"][0]["extrinsic_to_lidar0"]["t_xyz"][0] = float("nan")
    elif problem == "bad_car_id":
        data["car_id"] = "SA16"
    elif problem == "bad_base":
        (vehicle / "usr_param/lidar0_to_base.json").write_text(json.dumps(np.zeros((4, 4)).tolist()))
    else:
        del data["lidars"][0]["extrinsic_to_lidar0"]
    path.write_text(json.dumps(data))
    output = tmp_path / "cali.json"
    output.write_text("keep")
    assert convert(vehicle, output).returncode != 0
    assert output.read_text() == "keep"


def test_batch_mixed_formats_and_explicit_base(tmp_path):
    source = tmp_path / "argus"
    make_vehicle(source / "SA3")
    make_new_vehicle(source / "SA15", with_base=False)
    output = tmp_path / "output"
    command = ["bash", str(ROOT / "tools/batch_cali_parser.sh"), "-i", str(source),
               "-o", str(output), "--python", sys.executable, "SA3", "sa15"]
    dry = subprocess.run(command + ["--dry-run"], capture_output=True, text=True, timeout=20)
    assert dry.returncode == 1
    assert "Dry run: 1 ready, 1 failed" in dry.stdout
    assert not output.exists()
    dry = subprocess.run(command + ["--dry-run", "--lidar0-is-base"],
                         capture_output=True, text=True, timeout=20)
    assert dry.returncode == 0, dry.stderr
    assert "Dry run: 2 ready, 0 failed" in dry.stdout
    assert "--lidar0-is-base" in dry.stdout
    assert not output.exists()
    result = subprocess.run(command + ["--lidar0-is-base"], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "/rslidar_points" in json.loads((output / "sa3/cali.json").read_text())["pointclouds"]
    assert "/tanway/scope" in json.loads((output / "sa15/cali.json").read_text())["pointclouds"]


def test_explicit_base_rejects_existing_base_matrix(tmp_path):
    vehicle = make_new_vehicle(tmp_path / "SA15")
    parser = load_cali_parser()
    with pytest.raises(ValueError, match="cannot combine"):
        parser.parse_vehicle_dir(vehicle, lidar0_is_base=True)
