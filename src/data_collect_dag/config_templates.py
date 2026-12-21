"""Offline export of bundled configuration templates; no ROS or inference dependencies."""

from __future__ import annotations

import io
import os
import re
import tempfile
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional
from zipfile import ZipFile

import yaml

from data_collect_dag import __version__


DEFAULT_CAR_ID = "sa4"


def read_templates() -> Dict[str, bytes]:
    module_path = Path(__file__).resolve()
    checkout = module_path.parents[2]
    demo = checkout / "demo"
    if module_path.parent.parent.name == "src" and (checkout / "pyproject.toml").is_file() and demo.is_dir():
        # Editable installs use live templates, rather than a stale build artifact.
        assets = sorted(list(demo.glob("*.yaml")) + list(demo.glob("*.yml"))
                        + list((demo / "calibration").rglob("*.json")))
        return {asset.relative_to(demo).as_posix(): asset.read_bytes() for asset in assets}
    with ZipFile(io.BytesIO(resources.read_binary("data_collect_dag", "_demo.zip"))) as bundle:
        return {name: bundle.read(name) for name in bundle.namelist()}


def _demo_path(value: Any, destination: Path) -> Any:
    if isinstance(value, str) and value.startswith("demo/"):
        relative = Path(value).relative_to("demo")
        if ".." in relative.parts:
            raise ValueError(f"unsafe configuration reference: {value}")
        return str(destination / relative)
    return value


def available_car_ids(templates: Dict[str, bytes]) -> List[str]:
    cars = set()
    for name in templates:
        parts = Path(name).parts
        if (len(parts) == 3 and parts[0] == "calibration" and parts[2] == "cali.json"
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", parts[1])):
            cars.add(parts[1])
    return sorted(cars)


def _rewrite_config(payload: bytes, destination: Path, car_id: str, ros_version: Optional[int] = None) -> bytes:
    config = yaml.safe_load(payload)
    if not isinstance(config, dict):
        raise ValueError("configuration template must be a YAML mapping")
    if ros_version is not None and isinstance(config.get("ros"), dict):
        ros = config["ros"]
        ros["version"] = ros_version
        if ros_version == 1:
            aliases = {"bdstar/msg/String": "bdstar/string", "igv_msgs/msg/Location": "igv_msgs/location"}
            for topic in ros.get("topics", {}).values():
                name = topic["msg_type"]
                topic["msg_type"] = aliases.get(name, name.replace("/msg/", "/"))
                topic.pop("qos", None)
                topic["subscriber_queue_size"] = 50
                topic["subscriber_buff_size_bytes"] = 16 * 1024 * 1024
                if topic.get("role") == "vehicle_status":
                    topic["speed_field"] = "Current_Speed"
    calibration = config.get("calibration")
    if isinstance(calibration, dict) and "path" in calibration:
        calibration["path"] = str(destination / "calibration" / car_id / "cali.json")

    def rewrite_models(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "model_path":
                    value[key] = _demo_path(item, destination)
                else:
                    rewrite_models(item)
        elif isinstance(value, list):
            for item in value:
                rewrite_models(item)

    rewrite_models(config)
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")


def _check_directory(directory: Path, destination: Path) -> None:
    # The destination itself may be a user-selected symlink; it is already resolved.
    for ancestor in [directory] + list(directory.parents):
        if ancestor == destination.parent:
            break
        try:
            ancestor.resolve().relative_to(destination)
        except ValueError:
            raise ValueError(f"directory symlink escapes configuration destination: {ancestor}")
        if ancestor.exists() and not ancestor.is_dir():
            raise ValueError(f"expected a directory: {ancestor}")
        if ancestor.is_symlink() and not ancestor.exists():
            raise ValueError(f"dangling directory symlink: {ancestor}")


def export_config_templates(destination: Path, force: bool = False, car_id: Optional[str] = None, ros_version: Optional[int] = None) -> Path:
    from data_collect_dag.ros_env import select_ros_version
    ros_version = select_ros_version(ros_version)
    destination = destination.expanduser().resolve()
    templates = read_templates()
    if not templates:
        raise ValueError("no configuration templates found")
    cars = available_car_ids(templates)
    config_car = DEFAULT_CAR_ID if car_id is None else car_id.lower()
    if config_car not in cars:
        raise ValueError(
            f"unknown car ID {config_car!r}; available car IDs: {', '.join(cars) or '(none)'}; "
            f"installed template version: {__version__}. "
            "If the expected car is missing, update data-collect-dag in the same Python environment."
        )
    files: Dict[Path, bytes] = {}
    for name, payload in templates.items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"unsafe configuration template path: {name}")
        if relative.parts[0] == "calibration":
            if len(relative.parts) < 3 or relative.parts[1] not in cars:
                continue
            if car_id is not None and relative.parts[1] != config_car:
                continue
        target = destination / relative
        _check_directory(target.parent, destination)
        if target.is_dir() and not target.is_symlink():
            raise ValueError(f"template destination is a directory: {target}")
        if not force and (target.exists() or target.is_symlink()):
            raise ValueError(f"configuration template already exists: {target}; choose another directory or use --force")
        files[target] = _rewrite_config(payload, destination, config_car, ros_version) if relative.suffix in {".yaml", ".yml"} else payload
    models = destination / "models"
    _check_directory(models, destination)

    # Validate every filename before making changes. Each replacement is atomic and
    # never follows a destination file symlink, even when --force is requested.
    models.mkdir(parents=True, exist_ok=True)
    for target, payload in files.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(target.parent), delete=False) as output:
                temporary = Path(output.name)
                output.write(payload)
            if force:
                os.replace(str(temporary), str(target))
            else:
                # Also refuse a filename created concurrently after preflight.
                os.link(str(temporary), str(target))
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
    return destination
