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


def write_camera(path: Path, transform=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fs = cv2.FileStorage(str(path), cv2.FILE_STORAGE_WRITE)
    try:
        fs.write("topic", "/camera")
        fs.write("camera_matrix", np.eye(3))
        fs.write("dist_coeffs", np.array([[0.1], [-0.02], [0.003], [-0.004]]))
        fs.write("resolution", np.array([[1920], [1080]]))
        fs.write("base2camera", np.eye(4) if transform is None else transform)
    finally:
        fs.release()


def make_vehicle(path: Path) -> Path:
    params = path / "usr_param"
    params.mkdir(parents=True, exist_ok=True)
    (params / "lidar_extrinsic.json").write_text(json.dumps({
        "car_id": path.name, "lidars": [
            {"id": 0, "topic": "/rslidar_points"},
            {"id": 1, "topic": "/aux", "extrinsic_to_lidar0": {
                "t_xyz": [2, 0, 0], "q_wxyz": [1, 0, 0, 0]}},
        ],
    }))
    (params / "localization.yaml").write_text(yaml.safe_dump({
        "extrinsics": {"schema_version": 2, "sensors": {"lidar_main": {
            "parent_frame": "base_link", "child_frame": "lidar",
            "xyz_m": [1.123456789, 0, 0], "quaternion_xyzw": [0, 0, 0, 1],
        }}},
    }))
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
        (vehicle / "usr_param" / "camera").mkdir()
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
    write_camera(vehicle / "usr_param" / "camera" / "front.yaml")
    output = tmp_path / "output" / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text())
    assert payload["images"]["/camera"]["dist_coeffs"] == [0.1, -0.02, 0.003, -0.004]
    assert set(payload["pointclouds"]) == {"/rslidar_points", "/aux"}
    assert "camera count: 1" in result.stdout


@pytest.mark.parametrize("problem", ["camera_file", "camera_symlink", "invalid_yaml", "duplicate", "lidar_json", "localization"])
def test_invalid_calibration_does_not_write_output(tmp_path, problem):
    vehicle = make_vehicle(tmp_path / "SA3")
    camera = vehicle / "usr_param" / "camera"
    if problem == "camera_file":
        camera.write_text("not a directory")
    elif problem == "camera_symlink":
        camera.symlink_to(vehicle / "missing_camera")
    elif problem == "invalid_yaml":
        camera.mkdir()
        (camera / "front.yaml").write_text("%YAML:1.0\n---\nother: 1\n")
    elif problem == "duplicate":
        write_camera(camera / "front.yaml")
        write_camera(camera / "back.yaml")
    elif problem == "lidar_json":
        (vehicle / "usr_param" / "lidar_extrinsic.json").write_text("invalid\n")
    else:
        (vehicle / "usr_param" / "localization.yaml").unlink()
    output = tmp_path / "output" / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert not output.parent.exists()
    output.parent.mkdir()
    output.write_text("existing output")
    assert convert(vehicle, output).returncode != 0
    assert output.read_text() == "existing output"


def test_batch_conversion_continues_after_missing_new_files(tmp_path):
    source = tmp_path / "source"
    (source / "SA2").mkdir(parents=True)
    make_vehicle(source / "SA3")
    with_camera = make_vehicle(source / "SA4")
    write_camera(with_camera / "usr_param" / "camera" / "front.yaml")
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
    assert "needs usr_param/lidar_extrinsic.json and usr_param/localization.yaml" in result.stderr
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
        (params / "localization.yaml").write_text(yaml.safe_dump({
            "extrinsics": {"schema_version": 2, "sensors": {"lidar_main": {
                "parent_frame": "base_link", "child_frame": "lidar",
                "xyz_m": [10, 20, 30], "quaternion_xyzw": [0, 0, 1, 1],
            }}},
        }), encoding="utf-8")
    return path


def test_new_format_composes_lidar0_to_base_and_keeps_topics(tmp_path):
    vehicle = make_new_vehicle(tmp_path / "SA15")
    write_camera(vehicle / "usr_param" / "camera" / "front.yaml")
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


def test_missing_localization_never_uses_old_directory(tmp_path):
    vehicle = make_new_vehicle(tmp_path / "SA15", with_base=False)
    old = vehicle / "freespace"
    old.mkdir()
    (old / "freespace.yaml").write_text("lidar: {}")
    output = tmp_path / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert "lidar0-to-base" in result.stderr
    assert not output.exists()


def test_missing_new_localization_without_legacy_preserves_output(tmp_path):
    vehicle = make_new_vehicle(tmp_path / "SA15", with_base=False)
    output = tmp_path / "cali.json"
    output.write_text("keep")
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert "lidar0-to-base" in result.stderr
    assert output.read_text() == "keep"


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
        loc = vehicle / "usr_param/localization.yaml"
        config = yaml.safe_load(loc.read_text())
        config["extrinsics"]["sensors"]["lidar_main"]["quaternion_xyzw"] = [0, 0, 0, 0]
        loc.write_text(yaml.safe_dump(config))
    else:
        del data["lidars"][0]["extrinsic_to_lidar0"]
    path.write_text(json.dumps(data))
    output = tmp_path / "cali.json"
    output.write_text("keep")
    assert convert(vehicle, output).returncode != 0
    assert output.read_text() == "keep"


def test_batch_requires_new_localization_even_when_old_sources_exist(tmp_path):
    source = tmp_path / "argus"
    make_vehicle(source / "SA3")
    vehicle = make_new_vehicle(source / "SA15", with_base=False)
    old = vehicle / "freespace"
    old.mkdir()
    (old / "freespace.yaml").write_text("lidar: {}")
    output = tmp_path / "output"
    command = ["bash", str(ROOT / "tools/batch_cali_parser.sh"), "-i", str(source),
               "-o", str(output), "--python", sys.executable, "SA3", "sa15"]
    dry = subprocess.run(command + ["--dry-run"], capture_output=True, text=True, timeout=20)
    assert dry.returncode == 1 and "Dry run: 1 ready, 1 failed" in dry.stdout
    assert not output.exists()
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    assert (output / "sa3/cali.json").is_file()
    assert not (output / "sa15").exists()
    make_new_vehicle(vehicle)
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "Summary: 2 succeeded, 0 failed" in result.stdout


@pytest.mark.parametrize("problem", ["schema", "missing_main", "parent", "child",
                                     "xyz", "quaternion", "malformed_yaml"])
def test_invalid_localization_does_not_overwrite_calibration(tmp_path, problem):
    vehicle = make_new_vehicle(tmp_path / "SA15")
    loc = vehicle / "usr_param/localization.yaml"
    data = yaml.safe_load(loc.read_text())
    extrinsics = data["extrinsics"]
    main = extrinsics["sensors"]["lidar_main"]
    if problem == "schema":
        extrinsics["schema_version"] = 1
    elif problem == "missing_main":
        del extrinsics["sensors"]["lidar_main"]
    elif problem == "parent":
        main["parent_frame"] = "lidar"
    elif problem == "child":
        main["child_frame"] = "base_link"
    elif problem == "xyz":
        main["xyz_m"] = [1, 2, float("inf")]
    elif problem == "quaternion":
        main["quaternion_xyzw"] = [0, 0, 1]
    loc.write_text("extrinsics: [" if problem == "malformed_yaml" else yaml.safe_dump(data))
    output = tmp_path / "cali.json"
    output.write_text("keep")
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert output.read_text() == "keep"


def test_sa15_calibration_with_real_layout(tmp_path):
    # The main frame in localization is a logical alias, not the ROS frame_id.
    vehicle = tmp_path / "SA15"
    params = vehicle / "usr_param"
    params.mkdir(parents=True)
    (params / "localization.yaml").write_text("""
extrinsics:
  schema_version: 2
  sensors:
    lidar_main:
      parent_frame: base_link
      child_frame: lidar
      xyz_m: [1.3373, 0.0, 1.7983]
      quaternion_xyzw: [-0.015343275870324273, 0.010600955181365827, 0.011159137088999602, 0.9997638107544395]
    imu:
      parent_frame: imu
      child_frame: base_link
      xyz_m: [-1.473, 0.06, -0.435]
      quaternion_xyzw: [0, 0, 0, 1]
lidar:
  base_match: true
""", encoding="utf-8")
    samples = [
        ("lf", [0.0718111, 0.703132, -0.213762], [-0.0401901, 0.835196, 0.410295, 0.363992],
         [1.38870146, 0.69759614, 1.56173468]),
        ("rf", [0.078768, -0.660995, -0.178476], [-0.0258441, -0.859134, 0.357212, -0.365542],
         [1.42727247, -0.66430498, 1.63837401]),
        ("lb", [-1.8353, 0.681749, -0.842642], [-0.0754624, 0.341618, 0.925748, 0.143506],
         [-0.53013691, 0.61485317, 0.97502100]),
        ("rb", [-1.82482, -0.69027, -0.805404], [-0.0720867, -0.370634, 0.915207, -0.140814],
         [-0.48782510, -0.75479646, 1.05377534]),
    ]
    lidars = [{"id": 0, "name": "tanway_scope", "topic": "/tanway/scope", "frame_id": "TanwayTP"}]
    for idx, (name, t, q, _) in enumerate(samples, 1):
        lidars.append({"id": idx, "name": "livox_" + name, "topic": "/livox/lidar_" + name,
                       "frame_id": "livox_" + name, "extrinsic_to_lidar0": {"t_xyz": t, "q_wxyz": q}})
    (params / "lidar_extrinsic.json").write_text(json.dumps({"car_id": "SA15", "lidars": lidars}))
    output = tmp_path / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    data = json.loads(output.read_text())
    assert data["images"] == {}
    clouds = data["pointclouds"]
    assert len(clouds) == 5
    np.testing.assert_allclose(clouds["/tanway/scope"]["sensor2base"],
        [[0.99952619, -0.02263831, 0.02085447, 1.3373],
         [0.02198770, 0.99928012, 0.03091590, 0.0],
         [-0.02153934, -0.03044271, 0.99930441, 1.7983],
         [0, 0, 0, 1]], atol=1e-8, rtol=0)
    for name, _, _, expected in samples:
        matrix = np.asarray(clouds["/livox/lidar_" + name]["sensor2base"])
        np.testing.assert_allclose(matrix[:3, 3], expected, atol=1e-8, rtol=0)
        np.testing.assert_allclose(matrix[:3, :3].T @ matrix[:3, :3], np.eye(3), atol=2e-8, rtol=0)


def test_new_pair_takes_precedence_over_legacy(tmp_path):
    vehicle = make_vehicle(tmp_path / "SA4")
    make_new_vehicle(vehicle)
    output = tmp_path / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    clouds = json.loads(output.read_text())["pointclouds"]
    assert "/tanway/scope" in clouds and "/rslidar_points" not in clouds


@pytest.mark.parametrize("car_id", [" sa004 ", "SA4", "", None])
def test_car_id_format_and_optional_metadata(tmp_path, car_id):
    vehicle = make_new_vehicle(tmp_path / "SA4")
    path = vehicle / "usr_param/lidar_extrinsic.json"
    data = json.loads(path.read_text())
    if car_id is None:
        del data["car_id"]
    else:
        data["car_id"] = car_id
    path.write_text(json.dumps(data))
    output = tmp_path / "cali.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    assert "/tanway/scope" in json.loads(output.read_text())["pointclouds"]
    if not car_id:
        assert "car_id missing or empty" in result.stderr


def test_car_id_mismatch_reports_values_and_requires_explicit_override(tmp_path):
    source = tmp_path / "argus"
    vehicle = make_new_vehicle(make_vehicle(source / "SA4"))
    path = vehicle / "usr_param/lidar_extrinsic.json"
    data = json.loads(path.read_text())
    data["car_id"] = "SA6"
    path.write_text(json.dumps(data))
    output = tmp_path / "output"
    existing = output / "sa4/cali.json"
    existing.parent.mkdir(parents=True)
    existing.write_text("keep")
    command = ["bash", str(ROOT / "tools/batch_cali_parser.sh"), "-i", str(source),
               "-o", str(output), "--python", sys.executable, "SA4"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    assert "JSON='SA6', directory='SA4'" in result.stderr
    assert "--allow-car-id-mismatch" in result.stderr
    assert existing.read_text() == "keep"
    result = subprocess.run(command + ["--allow-car-id-mismatch", "--dry-run"],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0
    assert "--allow-car-id-mismatch" in result.stdout
    assert existing.read_text() == "keep"
    result = subprocess.run(command + ["--allow-car-id-mismatch"],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "explicitly accepted" in result.stderr
    assert "/tanway/scope" in json.loads(existing.read_text())["pointclouds"]


def test_invalid_new_localization_does_not_fall_back_to_legacy(tmp_path):
    vehicle = make_new_vehicle(make_vehicle(tmp_path / "SA4"))
    (vehicle / "usr_param/localization.yaml").write_text("extrinsics: [")
    output = tmp_path / "cali.json"
    output.write_text("keep")
    result = convert(vehicle, output)
    assert result.returncode != 0
    assert "invalid localization YAML" in result.stderr
    assert "using legacy calibration" not in result.stderr
    assert output.read_text() == "keep"


def test_only_new_camera_directory_is_read(tmp_path):
    vehicle = make_vehicle(tmp_path / "SA9")
    write_camera(vehicle / "camera/front.yaml")
    output = tmp_path / "out.json"
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text())["images"] == {}
    matrix = np.array([[0., -1, 0, 3], [1, 0, 0, -2], [0, 0, 1, 1], [0, 0, 0, 1]])
    write_camera(vehicle / "usr_param/camera/front.yaml", matrix)
    result = convert(vehicle, output)
    assert result.returncode == 0, result.stderr
    camera = json.loads(output.read_text())["images"]["/camera"]
    assert "base2camera" not in camera
    np.testing.assert_allclose(camera["base2sensor"], matrix)
    np.testing.assert_allclose(camera["sensor2base"], np.linalg.inv(matrix))


@pytest.mark.parametrize("invalid", [np.zeros((4, 4)), np.full((4, 4), np.nan), np.eye(3)])
def test_invalid_camera_transform_preserves_existing_output(tmp_path, invalid):
    vehicle = make_vehicle(tmp_path / "SA9")
    write_camera(vehicle / "usr_param/camera/front.yaml", invalid)
    output = tmp_path / "out.json"
    output.write_text("keep")
    assert convert(vehicle, output).returncode != 0
    assert output.read_text() == "keep"


def test_legacy_lidar_directory_without_usr_param_is_rejected(tmp_path):
    vehicle = tmp_path / "SA9"
    (vehicle / "freespace").mkdir(parents=True)
    (vehicle / "freespace/freespace.yaml").write_text("lidar: {}")
    result = convert(vehicle, tmp_path / "output/cali.json")
    assert result.returncode != 0
    assert "usr_param/lidar_extrinsic.json" in result.stderr
    assert not (tmp_path / "output").exists()
