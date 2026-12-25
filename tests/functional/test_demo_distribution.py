"""Exercise an offline installation built from the source distribution."""

import io
import os
from configparser import ConfigParser
from email.parser import Parser
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from zipfile import ZipFile

from packaging.requirements import Requirement
import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
LIDAR_ONLY_CARS = ("sa8", "sa10", "sa12", "sa13", "sa15")


def _project_version():
    project = (ROOT / "setup.cfg").read_text(encoding="utf-8")
    config = ConfigParser()
    config.read_string(project)
    return config["metadata"]["version"]


def _copy_source(source):
    source.mkdir()
    for name in ["pyproject.toml", "setup.cfg", "setup.py", "MANIFEST.in", "README.md"]:
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    demo = source / "demo"
    demo.mkdir()
    for pattern in ["*.yaml", "*.yml"]:
        for path in (ROOT / "demo").glob(pattern):
            shutil.copy2(path, demo / path.name)
    shutil.copytree(ROOT / "demo/calibration", demo / "calibration", symlinks=True)


def _isolated_python(directory, run):
    """Reuse the caller's tools without installing into its environment."""
    run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(directory)])
    import setuptools
    import wheel
    build_paths = {str(Path(module.__file__).resolve().parent.parent) for module in (setuptools, wheel)}
    site_dir = next((directory / "lib").glob("python*/site-packages"))
    (site_dir / "test_build_tools.pth").write_text("\n".join(sorted(build_paths)) + "\n")
    return str(directory / "bin/python"), site_dir


def test_sdist_wheel_and_offline_demo_export(tmp_path):
    source = tmp_path / "source"
    _copy_source(source)
    demo = source / "demo"
    version = _project_version()
    # These must not leak into either distribution, even when present locally.
    (demo / "models").mkdir()
    (demo / "models/private.pt").write_bytes(b"weights")
    (demo / "private.bag").write_bytes(b"bag")
    (demo / "OUTPUT").mkdir()
    (demo / "OUTPUT/runtime.json").write_text("{}")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PIP_NO_INDEX"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["DCD_EXPECTED_VERSION"] = version

    def run(arguments, cwd, python=sys.executable):
        result = subprocess.run([python] + arguments, cwd=str(cwd), env=env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        assert result.returncode == 0, result.stdout
        return result.stdout

    run(["setup.py", "sdist", "--dist-dir", str(tmp_path / "sdist")], source)
    archive = next((tmp_path / "sdist").glob("*.tar.gz"))
    with tarfile.open(archive) as distribution:
        names = distribution.getnames()
        assert any(name.endswith("demo/cfg.yaml") for name in names)
        assert any(name.endswith("demo/calibration/sa4/cali.json") for name in names)
        assert any(name.endswith("demo/calibration/sa14/cali.json") for name in names)
        for car in LIDAR_ONLY_CARS:
            assert any(name.endswith(f"demo/calibration/{car}/cali.json") for name in names)
        assert not any(name.endswith("_cali.json") for name in names)
        assert not any("private" in name or "OUTPUT" in name for name in names)
        metadata_file = next(name for name in names if name.count("/") == 1 and name.endswith("/PKG-INFO"))
        metadata = Parser().parsestr(distribution.extractfile(metadata_file).read().decode("utf-8"))
        assert metadata["Version"] == version
        distribution.extractall(tmp_path / "extracted")
    extracted = next((tmp_path / "extracted").iterdir())
    run(["-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(tmp_path / "wheels"), "."], extracted)
    wheel = next((tmp_path / "wheels").glob("*.whl"))
    with ZipFile(wheel) as distribution:
        assert "data_collect_dag/_demo.zip" in distribution.namelist()
        assert not any(name.endswith((".pt", ".bag")) for name in distribution.namelist())
        metadata_file = next(name for name in distribution.namelist() if name.endswith(".dist-info/METADATA"))
        metadata = Parser().parsestr(distribution.read(metadata_file).decode("utf-8"))
        assert metadata["Name"] == "data-collect-dag"
        assert metadata["Version"] == version
        assert set(metadata["Requires-Python"].split(",")) == {">=3.8", "<3.11", "!=3.9.*"}
        assert {extra.replace("_", "-") for extra in metadata.get_all("Provides-Extra")} == {"base", "opencv", "yolo", "yolo-arm", "dev", "yolo-dev"}
        entry_points = next(name for name in distribution.namelist() if name.endswith(".dist-info/entry_points.txt"))
        assert "data_collect_dag = data_collect_dag.cli:main" in distribution.read(entry_points).decode("utf-8")
        requirements = [Requirement(line) for line in metadata.get_all("Requires-Dist") or []]
        base = {req.name.lower() for req in requirements if req.marker is None}
        assert base == {"numpy", "pyyaml", "pillow"}
        opencv = [req for req in requirements if req.name == "opencv-python"]
        assert opencv and all(req.marker is not None for req in opencv)
        assert all("4.2.0" in req.specifier and "4.12.0" not in req.specifier for req in opencv)
        with ZipFile(io.BytesIO(distribution.read("data_collect_dag/_demo.zip"))) as bundle:
            bundled = {name: bundle.read(name) for name in bundle.namelist()}
    expected = {path.relative_to(demo).as_posix(): path.read_bytes()
                for path in list(demo.glob("*.yaml")) + list(demo.glob("*.yml"))
                + list((demo / "calibration").rglob("*.json"))}
    assert bundled == expected
    for car in LIDAR_ONLY_CARS:
        assert f"calibration/{car}/cali.json" in bundled
    run(["-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", str(tmp_path / "direct-wheels"), "."], source)
    with ZipFile(next((tmp_path / "direct-wheels").glob("*.whl"))) as distribution:
        with ZipFile(io.BytesIO(distribution.read("data_collect_dag/_demo.zip"))) as bundle:
            assert {name: bundle.read(name) for name in bundle.namelist()} == expected

    def create_venv(command):
        return run(command[1:], tmp_path, python=command[0])

    editable_python, editable = _isolated_python(tmp_path / "editable-venv", create_venv)
    run(["-m", "pip", "install", "--no-deps", "--no-build-isolation", "--editable", str(source)],
        tmp_path, python=editable_python)
    # A template added after installation proves that editable exports read live files.
    (demo / "live.yaml").write_text("editable_revision: live\n")
    env["DCD_EDITABLE"] = str(editable)
    env["DCD_SOURCE"] = str(source)
    run(["-c", r'''
import os
import site
import sys
from pathlib import Path
previous_paths = list(sys.path)
site.addsitedir(os.environ["DCD_EDITABLE"])
# Prefer this installation over any developer editable install in the test env.
sys.path = [entry for entry in sys.path if entry not in previous_paths] + previous_paths
import data_collect_dag
assert Path(data_collect_dag.__file__).parent.parent.parent == Path(os.environ["DCD_SOURCE"])
assert data_collect_dag.__version__ == os.environ["DCD_EXPECTED_VERSION"]
from data_collect_dag.config_templates import export_config_templates
export_config_templates(Path("editable-export"))
assert Path("editable-export/live.yaml").read_text() == "editable_revision: live\n"
export_config_templates(Path("editable-sa14"), car_id="SA14")
assert {path.name for path in Path("editable-sa14/calibration").iterdir()} == {"sa14"}
export_config_templates(Path("editable-sa15"), car_id="SA15")
assert {path.name for path in Path("editable-sa15/calibration").iterdir()} == {"sa15"}
'''], tmp_path, python=editable_python)
    installed = tmp_path / "installed"
    run(["-m", "pip", "install", "--no-deps", "--target", str(installed), str(wheel)], tmp_path)
    # Remove the build checkouts so the export cannot fall back to repository files.
    shutil.rmtree(source)
    shutil.rmtree(extracted)
    env["PYTHONPATH"] = str(installed)
    env["DCD_INSTALLED"] = str(installed)
    script = r'''
import builtins
import json
import os
import sys
from pathlib import Path

blocked = {"rclpy", "rospy", "cv2", "torch", "torchvision", "ultralytics", "onnx", "onnxruntime"}
original_import = builtins.__import__
def no_external_import(name, *args, **kwargs):
    if name.split(".", 1)[0] in blocked:
        raise AssertionError("unexpected external import: " + name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = no_external_import
import data_collect_dag
assert Path(data_collect_dag.__file__).parent.parent == Path(os.environ["DCD_INSTALLED"])
from importlib import metadata
assert data_collect_dag.__version__ == metadata.version("data-collect-dag") == os.environ["DCD_EXPECTED_VERSION"]
from data_collect_dag.cli import main
from data_collect_dag.config_templates import available_car_ids, read_templates
# Installed delivery renaming needs neither RAW data nor optional image/ROS packages.
from data_collect_dag.nuscenes_export import TABLES
delivery = Path("only_delivery")
(delivery / "samples/OLD").mkdir(parents=True)
(delivery / "samples/OLD/cloud.pcd").write_bytes(b"existing point cloud")
delivery_tables = {name: [] for name in TABLES}
delivery_tables["recording"] = [{"token": "r", "sensor_tokens": ["l"]}]
delivery_tables["scene"] = [{"token": "sc", "recording_token": "r", "start_frame_index": 0, "end_frame_index": 1}]
delivery_tables["sensor"] = [{"token": "l", "modality": "lidar_fusion", "channel": "OLD"}]
delivery_tables["sample"] = [{"token": "s", "recording_token": "r", "frame_index": 0}]
delivery_tables["sample_data"] = [{"token": "d", "sample_token": "s", "sensor_token": "l",
                                  "valid": True, "filename": "samples/OLD/cloud.pcd"}]
for name, rows in delivery_tables.items():
    (delivery / (name + ".json")).write_text(json.dumps(rows))
sys.argv = ["data_collect_dag", "tools", "export", str(delivery), "--mode", "nus",
            "-o", "renamed_delivery", "--lidar-name", "NEW"]
assert main() == 0
assert Path("renamed_delivery/samples/NEW/cloud.pcd").stat().st_ino == (delivery / "samples/OLD/cloud.pcd").stat().st_ino
sys.argv = ["data_collect_dag", "init", "exported"]
assert main() == 0
for words in (["tools"], ["tools", "ros"], *(
        ["tools", "ros", name] for name in ("timing", "sync", "record"))):
    sys.argv = ["data_collect_dag", *words, "--help"]
    try:
        main()
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("help did not terminate parsing")
sys.argv = ["data_collect_dag", "tools", "ros", "record", "--config", "exported/cfg.yaml",
            "--pipeline", "x2", "--dry-run"]
assert main() == 0
assert not Path("sensor_data").exists()
for selection in ([], ["--pipeline", "x2"]):
    sys.argv = ["data_collect_dag", "inspect", "--config", "exported/cfg.yaml"] + selection
    assert main() == 0
assert not {"data_collect_dag.app", "data_collect_dag.session", "data_collect_dag.nodes"}.intersection(sys.modules)
from importlib.util import find_spec
assert find_spec("data_collect_dag.demo_templates") is None
from data_collect_dag.app import load_calibration
from data_collect_dag.config import load_app_config
config = load_app_config(Path("exported/cfg.yaml"))
assert config.calibration_path == Path.cwd() / "exported/calibration/sa4/cali.json"
assert {path.name for path in Path("exported/calibration").iterdir()} == set(available_car_ids(read_templates()))
images = load_calibration(config.calibration_path)["images"]
assert images == json.loads(read_templates()["calibration/sa4/cali.json"])["images"]
assert len(images) == 5
assert set(images) == {
    config.topics[key].topic for key in config.pipelines["x2"].topics
    if config.topics[key].role == "image"
}
assert set(config.pipelines) == {"init", "x2", "x2_v2", "x2_v2_lidar_only"}
assert not config.calibration_path.is_symlink()
assert not list(Path("exported/models").iterdir())
Path("exported/cfg.yaml").write_text("outdated: configuration\n")
Path("exported/custom.txt").write_bytes(b"user data")
Path("exported/models/yolo26m.pt").write_bytes(b"user weights")
Path("exported/calibration/sa4/cali.json").write_bytes(b"user SA4 calibration")
sys.argv = ["data_collect_dag", "init", "exported", "--car-id", "SA21", "--force"]
assert main() == 0
refreshed = load_app_config(Path("exported/cfg.yaml"))
assert set(refreshed.pipelines) == {"init", "x2", "x2_v2", "x2_v2_lidar_only"}
assert refreshed.calibration_path == Path.cwd() / "exported/calibration/sa21/cali.json"
assert Path("exported/custom.txt").read_bytes() == b"user data"
assert Path("exported/models/yolo26m.pt").read_bytes() == b"user weights"
assert Path("exported/calibration/sa4/cali.json").read_bytes() == b"user SA4 calibration"
for car in available_car_ids(read_templates()):
    sys.argv = ["data_collect_dag", "init", car, "--car-id", car.upper()]
    assert main() == 0
    config = load_app_config(Path(car) / "cfg.yaml")
    assert config.calibration_path == Path.cwd() / car / "calibration" / car / "cali.json"
    original = json.loads(read_templates()[f"calibration/{car}/cali.json"])
    calibration = load_calibration(config.calibration_path)
    assert calibration["images"] == original["images"]
    assert calibration["pointclouds"] == {
        topic: entry["sensor2base"] for topic, entry in original["pointclouds"].items()
    }
    assert calibration["pointclouds"]
    assert {path.name for path in (Path(car) / "calibration").iterdir()} == {car}
    sys.argv = ["data_collect_dag", "inspect", "--config", str(Path(car) / "cfg.yaml")]
    assert main() == 0
import yaml
localization = Path("localization.yaml")
localization.write_text(yaml.safe_dump({"extrinsics": {"schema_version": 2, "sensors": {
    "lidar_main": {"parent_frame": "base_link", "child_frame": "lidar",
                   "xyz_m": [6, 7, 8], "quaternion_xyzw": [0, 0, 0, 1]},
}}}))
sys.argv = ["data_collect_dag", "init", "localized", "--car-id", "SA9",
            "--localization", str(localization)]
assert main() == 0
updated = json.loads(Path("localized/calibration/sa9/cali.json").read_text())
assert [row[3] for row in updated["pointclouds"]["/rslidar_points"]["sensor2base"][:3]] == [6, 7, 8]
assert updated["images"] == json.loads(read_templates()["calibration/sa9/cali.json"])["images"]
assert not blocked.intersection(sys.modules)
'''
    run(["-c", script], tmp_path)


@pytest.mark.parametrize("previous_version,missing_cars", [("0.7.0", True), ("0.8.0", False)])
def test_vcs_install_replaces_lower_version_without_upgrade_flag(tmp_path, previous_version, missing_cars):
    source = tmp_path / "source"
    _copy_source(source)
    project = source / "setup.cfg"
    package = source / "src/data_collect_dag/__init__.py"
    current_project = project.read_text(encoding="utf-8")
    current_package = package.read_text(encoding="utf-8")
    version = _project_version()
    # Exercise both calibration additions and a pipeline-only template update.
    demo_path = source / "demo/cfg.yaml"
    current_demo = demo_path.read_bytes()
    previous_demo = yaml.safe_load(current_demo)
    previous_demo["pipelines"].pop("x2_v2_lidar_only")
    demo_path.write_text(yaml.safe_dump(previous_demo, sort_keys=False), encoding="utf-8")
    added_calibrations = {}
    for car in LIDAR_ONLY_CARS if missing_cars else ():
        path = source / "demo/calibration" / car / "cali.json"
        added_calibrations[path] = path.read_bytes()
        shutil.rmtree(path.parent)
    project.write_text(current_project.replace('version = {}'.format(version), 'version = {}'.format(previous_version)), encoding="utf-8")
    package.write_text(current_package.replace('__version__ = "{}"'.format(version), '__version__ = "{}"'.format(previous_version)), encoding="utf-8")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PIP_NO_INDEX"] = "1"
    env["PYTHONNOUSERSITE"] = "1"

    def run(command, cwd=tmp_path):
        result = subprocess.run(command, cwd=str(cwd), env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        assert result.returncode == 0, result.stdout
        return result.stdout

    def commit(message):
        run(["git", "add", "."], cwd=source)
        run(["git", "-c", "user.name=DCD Packaging Test", "-c", "user.email=dcd-test@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", message], cwd=source)

    run(["git", "init", "--quiet", str(source)])
    commit("older release")
    python, _ = _isolated_python(tmp_path / "venv", run)
    # Metadata-only fixtures satisfy the resolver without downloading packages.
    # Offline CLI checks still use real runtime modules from system site-packages.
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    for name, release in [("numpy", "1.23.5"), ("PyYAML", "5.3.1"), ("Pillow", "9.3.0"),
                          ("rospkg", "1.6.0"), ("UNKNOWN", "0.0.0")]:
        wheel_path = fixtures / "{}-{}-py3-none-any.whl".format(name, release)
        info = "{}-{}.dist-info".format(name, release)
        with ZipFile(wheel_path, "w") as bundle:
            bundle.writestr(info + "/METADATA", "Metadata-Version: 2.1\nName: {}\nVersion: {}\n".format(name, release))
            bundle.writestr(info + "/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            bundle.writestr(info + "/RECORD", "")
        run([python, "-m", "pip", "install", "--no-deps", str(wheel_path)])
    snapshot = r'''
from importlib import metadata
print(sorted((d.metadata["Name"], d.version, str(d.locate_file("")), d.read_text("METADATA"))
             for d in metadata.distributions() if d.metadata["Name"] != "data-collect-dag"))
'''
    before = run([python, "-c", snapshot])
    requirement = "git+" + source.as_uri()
    install = [python, "-m", "pip", "install", "--no-build-isolation", requirement]
    # Seed the old release locally even if it also exists in inherited packages.
    run(install + ["--ignore-installed", "--no-deps"])
    verify = r'''
import sys
from pathlib import Path
from importlib import metadata
import data_collect_dag
assert data_collect_dag.__version__ == metadata.version("data-collect-dag") == sys.argv[1]
assert str(Path(data_collect_dag.__file__).resolve()).startswith(str(Path(sys.prefix).resolve()) + "/")
'''
    run([python, "-c", verify, previous_version])
    run([python, "-c", 'import yaml; from data_collect_dag.config_templates import read_templates; '
         'assert "x2_v2_lidar_only" not in yaml.safe_load(read_templates()["cfg.yaml"])["pipelines"]'])
    if missing_cars:
        run([python, "-c", 'from data_collect_dag.config_templates import available_car_ids, read_templates; '
             'assert "sa15" not in available_car_ids(read_templates())'])
    demo_path.write_bytes(current_demo)
    project.write_text(current_project, encoding="utf-8")
    package.write_text(current_package, encoding="utf-8")
    for path, payload in added_calibrations.items():
        path.parent.mkdir(parents=True)
        path.write_bytes(payload)
    commit("current release")
    # The exact same command must install the changed version, with neither
    # --upgrade nor --force-reinstall. Dependencies stay untouched.
    run(install)
    run([python, "-c", verify, version])
    assert run([python, "-c", snapshot]) == before
    help_text = run([python, "-m", "data_collect_dag", "--help"])
    assert "inspect" in help_text
    assert "--car-id CAR_ID" in run([python, "-m", "data_collect_dag", "init", "--help"])
    destination = tmp_path / "exported"
    run([python, "-m", "data_collect_dag", "init", "--car-id", "sa15", "--ros-version", "1", str(destination)])
    assert {path.name for path in (destination / "calibration").iterdir()} == {"sa15"}
    run([python, "-c", r'''
import sys
from pathlib import Path
from data_collect_dag.config import load_app_config
from data_collect_dag.app import load_calibration
from data_collect_dag.config_templates import available_car_ids, read_templates
root = Path(sys.argv[1])
assert set(sys.argv[2:]).issubset(available_car_ids(read_templates()))
config = load_app_config(root / "cfg.yaml")
assert config.ros_version == 1
assert config.pipelines["x2_v2_lidar_only"].main_source == "top_lidar_scope"
assert config.topics["top_lidar"].topic == "/rslidar_points"
assert config.topics["top_lidar_scope"].topic == "/tanway/scope"
assert config.pipelines["init"].nodes_by_id["sync_top_lidar"].config["source"] == "top_lidar_scope"
assert len(config.pipelines["x2_v2_lidar_only"].topics) == 5
calibration_path = config.calibration_path
assert calibration_path == root / "calibration/sa15/cali.json"
calibration = load_calibration(calibration_path)
assert calibration["images"] == {} and len(calibration["pointclouds"]) == 5
assert "/tanway/scope" in calibration["pointclouds"]
assert all(config.topics[key].topic in calibration["pointclouds"]
           for key in config.pipelines["x2_v2_lidar_only"].topics)
''', str(destination), *LIDAR_ONLY_CARS])
