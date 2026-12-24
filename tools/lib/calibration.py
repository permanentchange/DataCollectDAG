#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from data_collect_dag.calibration import (
    _finite_vector, extrinsic_pair, load_lidar0_to_base, pose_to_matrix, round_floats,
)
from data_collect_dag.opencv_compat import load_cv2


def normalize_topic(topic: str) -> str:
    topic = topic.strip()
    if not topic:
        raise ValueError("topic is empty")
    if not topic.startswith("/"):
        topic = "/" + topic
    return topic


def read_matrix(storage: Any, name: str, shape: Tuple[int, int]) -> List[Any]:
    node = storage.getNode(name)
    if node.empty():
        raise ValueError(f"missing field: {name}")
    mat = node.mat()
    if mat is None:
        raise ValueError(f"invalid matrix field: {name}")
    if not np.isfinite(mat).all():
        raise ValueError(f"field {name} must contain finite numbers")
    if mat.shape != shape:
        raise ValueError(f"field {name} shape mismatch, expect {shape}, got {mat.shape}")
    return [[float(v) for v in row] for row in mat.tolist()]


def read_vector(storage: Any, name: str, length: int, as_int: bool = False) -> List[Any]:
    node = storage.getNode(name)
    if node.empty():
        raise ValueError(f"missing field: {name}")
    mat = node.mat()
    if mat is None:
        raise ValueError(f"invalid vector field: {name}")
    if not np.isfinite(mat).all():
        raise ValueError(f"field {name} must contain finite numbers")
    flat = mat.reshape(-1)
    if flat.size != length:
        raise ValueError(f"field {name} length mismatch, expect {length}, got {flat.size}")
    if as_int:
        return [int(v) for v in flat.tolist()]
    return [float(v) for v in flat.tolist()]


def parse_camera_yaml(yaml_path: Path) -> Dict[str, Dict[str, Any]]:
    cv2 = load_cv2()
    fs = cv2.FileStorage(str(yaml_path), cv2.FILE_STORAGE_READ)
    if not fs.isOpened():
        raise FileNotFoundError(f"cannot open yaml: {yaml_path}")

    try:
        topic = fs.getNode("topic").string()
        if not topic:
            raise ValueError("missing field: topic")

        key = normalize_topic(topic)
        camera_data = {
            "camera_matrix": read_matrix(fs, "camera_matrix", (3, 3)),
            "dist_coeffs": read_vector(fs, "dist_coeffs", 4),
            "resolution": read_vector(fs, "resolution", 2, as_int=True),
            "scale_xy": [1.0, 1.0],
            "shift_xy": [0.0, 0.0],
            "dist_model": "equidistant",
        }
        camera_data.update(extrinsic_pair(
            read_matrix(fs, "base2camera", (4, 4)), direction="base2sensor", field=str(yaml_path),
        ))
        return {key: camera_data}
    finally:
        fs.release()


def parse_camera_dir(camera_dir: Path) -> Dict[str, Dict[str, Any]]:
    if not camera_dir.exists() and not camera_dir.is_symlink():
        return {}
    if not camera_dir.is_dir():
        raise NotADirectoryError(f"camera dir not found: {camera_dir}")

    merged: Dict[str, Dict[str, Any]] = {}
    yaml_files = sorted(camera_dir.glob("*.yaml"))

    for yaml_file in yaml_files:
        parsed = parse_camera_yaml(yaml_file)
        for key, value in parsed.items():
            if key in merged:
                raise ValueError(f"duplicated camera key {key} from file: {yaml_file}")
            merged[key] = value

    return merged


def _canonical_car_id(value: str) -> str:
    value = value.strip().upper()
    match = re.fullmatch(r"SA0*([1-9][0-9]*)", value)
    return "SA" + match.group(1) if match else value


def _check_car_id(path: Path, car_id: Any, allow_mismatch: bool) -> None:
    expected = path.parent.parent.name
    if car_id is None or (isinstance(car_id, str) and not car_id.strip()):
        print(f"warning: {path}: car_id missing or empty; using vehicle directory {expected!r}",
              file=sys.stderr)
        return
    if isinstance(car_id, str) and _canonical_car_id(car_id) == _canonical_car_id(expected):
        return
    message = f"{path}: car_id mismatch: JSON={car_id!r}, directory={expected!r}"
    if not allow_mismatch:
        raise ValueError(message + "; use --allow-car-id-mismatch only after verifying the calibration belongs to this vehicle")
    print("warning: " + message + "; explicitly accepted by --allow-car-id-mismatch",
          file=sys.stderr)


def parse_lidar_extrinsics(path: Path, lidar0_to_base: np.ndarray,
                           allow_car_id_mismatch: bool = False) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be an object")
    _check_car_id(path, data.get("car_id"), allow_car_id_mismatch)
    lidars = data.get("lidars")
    if not isinstance(lidars, list) or not lidars:
        raise ValueError(f"{path}: lidars must be a non-empty list")

    pointclouds: Dict[str, Any] = {}
    ids = set()
    for lidar in lidars:
        if not isinstance(lidar, dict):
            raise ValueError(f"{path}: each lidar must be an object")
        lidar_id = lidar.get("id")
        if type(lidar_id) is not int or lidar_id < 0 or lidar_id in ids:
            raise ValueError(f"{path}: invalid or duplicate lidar id {lidar_id!r}")
        ids.add(lidar_id)
        topic = lidar.get("topic")
        if not isinstance(topic, str):
            raise ValueError(f"{path}: lidar {lidar_id} requires a topic")
        key = normalize_topic(topic)
        if key in pointclouds:
            raise ValueError(f"{path}: duplicate lidar topic {key}")
        if lidar_id == 0:
            if "extrinsic_to_lidar0" in lidar:
                raise ValueError(f"{path}: lidar 0 must not define extrinsic_to_lidar0")
            pointclouds[key] = extrinsic_pair(lidar0_to_base, field=key)
            continue
        extrinsic = lidar.get("extrinsic_to_lidar0")
        if not isinstance(extrinsic, dict):
            raise ValueError(f"{path}: lidar {lidar_id} requires extrinsic_to_lidar0")
        t = _finite_vector(extrinsic.get("t_xyz"), 3, f"lidar {lidar_id}.t_xyz")
        q = _finite_vector(extrinsic.get("q_wxyz"), 4, f"lidar {lidar_id}.q_wxyz")
        pose = dict(zip(("tx", "ty", "tz", "qw", "qx", "qy", "qz"), (*t, *q)))
        relative = pose_to_matrix(**pose)
        pointclouds[key] = {
            **extrinsic_pair(lidar0_to_base @ relative, field=key),
            "sensor2lidar0": pose,
        }
    if 0 not in ids:
        raise ValueError(f"{path}: missing reference lidar id 0")
    return pointclouds


def parse_vehicle_dir(vehicle_dir: Path, allow_car_id_mismatch: bool = False) -> Dict[str, Any]:
    if not vehicle_dir.is_dir():
        raise NotADirectoryError(f"vehicle dir not found: {vehicle_dir}")
    params = vehicle_dir / "usr_param"
    lidar_path = params / "lidar_extrinsic.json"
    if not lidar_path.is_file():
        raise ValueError(f"missing or invalid lidar calibration file: {lidar_path}")
    lidar0_to_base = load_lidar0_to_base(params / "localization.yaml")
    return {
        "images": parse_camera_dir(params / "camera"),
        "pointclouds": parse_lidar_extrinsics(lidar_path, lidar0_to_base, allow_car_id_mismatch),
    }


def resolve_output_path(vehicle_dir: Path, output_path: Optional[Path]) -> Path:
    if output_path is not None:
        return output_path.expanduser()
    return vehicle_dir / "cali.json"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate calibration json from a vehicle config directory."
    )
    parser.add_argument("vehicle_dir", type=Path, help="vehicle config directory, e.g. SA1")
    parser.add_argument("-o", "--output", type=Path, default=None, help="output json path")
    parser.add_argument("--indent", type=int, default=2, help="json indent")
    parser.add_argument("--allow-car-id-mismatch", action="store_true",
                        help="accept a differing JSON car_id only after verifying vehicle ownership")
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    vehicle_dir = args.vehicle_dir.expanduser()
    output_path = resolve_output_path(vehicle_dir, args.output)

    result = round_floats(parse_vehicle_dir(vehicle_dir, allow_car_id_mismatch=args.allow_car_id_mismatch))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=args.indent, allow_nan=False)
        f.write("\n")

    print(f"saved json: {output_path}")
    print(f"vehicle dir: {vehicle_dir}")
    print(f"camera dir: {vehicle_dir / 'usr_param' / 'camera'}")
    print(f"camera count: {len(result['images'])}")
    print(f"pointcloud count: {len(result['pointclouds'])}")


if __name__ == "__main__":
    main()
