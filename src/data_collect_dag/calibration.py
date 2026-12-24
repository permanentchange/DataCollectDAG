"""Shared calibration validation and localization updates without ROS or OpenCV."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Tuple

import numpy as np
import yaml


FLOAT_PRECISION = 8


def round_floats(data: Any) -> Any:
    """Recursively round all floating-point values to 8 decimal places."""
    if isinstance(data, dict):
        return {key: round_floats(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [round_floats(value) for value in data]
    if isinstance(data, (float, np.floating)):
        return round(float(data), FLOAT_PRECISION)
    return data


def _normalize_quaternion(qw: float, qx: float, qy: float, qz: float) -> Tuple[float, float, float, float]:
    norm = float(np.sqrt(qw * qw + qx * qx + qy * qy + qz * qz))
    if not np.isfinite(norm) or norm == 0.0:
        raise ValueError("invalid quaternion: norm is zero")
    return qw / norm, qx / norm, qy / norm, qz / norm


def quaternion_to_rotation_matrix(qw: float, qx: float, qy: float, qz: float) -> np.ndarray:
    from data_collect_dag.transforms import quaternion_to_rotation_matrix as rotation
    qw, qx, qy, qz = _normalize_quaternion(qw, qx, qy, qz)
    return rotation([qx, qy, qz, qw])


def pose_to_matrix(tx: float, ty: float, tz: float, qw: float, qx: float, qy: float, qz: float) -> np.ndarray:
    if not np.isfinite([tx, ty, tz]).all():
        raise ValueError("translation must contain finite numbers")
    transform = np.eye(4, dtype=np.float64)
    transform[:3, :3] = quaternion_to_rotation_matrix(qw, qx, qy, qz)
    transform[:3, 3] = np.array([tx, ty, tz], dtype=np.float64)
    return transform


def _finite_vector(value: Any, length: int, field: str) -> np.ndarray:
    if (not isinstance(value, list) or len(value) != length
            or any(type(item) not in (int, float) for item in value)):
        raise ValueError(f"{field} must contain {length} numbers")
    result = np.asarray(value, dtype=np.float64)
    if not np.isfinite(result).all():
        raise ValueError(f"{field} must contain finite numbers")
    return result


def load_lidar0_to_base(path: Path) -> np.ndarray:
    """Read the main lidar pose in base_link from the vehicle localization config."""
    if not path.is_file():
        raise FileNotFoundError(f"missing lidar0-to-base localization config: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid localization YAML: {exc}") from exc
    extrinsics = data.get("extrinsics") if isinstance(data, dict) else None
    if (not isinstance(extrinsics, dict)
            or extrinsics.get("schema_version") != 2):
        raise ValueError(f"{path}: expected extrinsics.schema_version: 2")
    sensors = extrinsics.get("sensors")
    main = sensors.get("lidar_main") if isinstance(sensors, dict) else None
    if not isinstance(main, dict):
        raise ValueError(f"{path}: missing extrinsics.sensors.lidar_main")
    child = main.get("child_frame")
    if (main.get("parent_frame") != "base_link"
            or not isinstance(child, str) or not child.strip() or child == "base_link"):
        raise ValueError(f"{path}: lidar_main must have parent_frame base_link and a lidar child_frame")
    field = f"{path}: extrinsics.sensors.lidar_main"
    tx, ty, tz = _finite_vector(main.get("xyz_m"), 3, f"{field}.xyz_m")
    qx, qy, qz, qw = _finite_vector(main.get("quaternion_xyzw"), 4, f"{field}.quaternion_xyzw")
    return pose_to_matrix(tx, ty, tz, qw, qx, qy, qz)


def read_transform(value: Any, field: str) -> np.ndarray:
    """Read a finite, invertible homogeneous transform without repairing it."""
    try:
        raw = np.asarray(value)
        if raw.dtype.kind not in "fiu":
            raise ValueError("matrix entries must be numbers")
        matrix = raw.astype(np.float64)
        if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
                or not np.allclose(matrix[3], [0, 0, 0, 1], rtol=0, atol=1e-8)):
            raise ValueError("expected finite 4x4 homogeneous matrix")
        inverse = np.linalg.inv(matrix)
        if not np.isfinite(inverse).all():
            raise ValueError("non-finite inverse")
    except (TypeError, ValueError, OverflowError, np.linalg.LinAlgError) as exc:
        raise ValueError(f"{field}: invalid or singular transform: {exc}") from exc
    return matrix


def extrinsic_pair(value: Any, direction: str = "sensor2base", field: str = "extrinsic") -> Dict[str, Any]:
    if direction not in {"sensor2base", "base2sensor"}:
        raise ValueError(f"unknown extrinsic direction: {direction}")
    matrix = read_transform(value, field + "." + direction)
    inverse = np.linalg.inv(matrix)
    return ({"sensor2base": matrix.tolist(), "base2sensor": inverse.tolist()}
            if direction == "sensor2base" else
            {"sensor2base": inverse.tolist(), "base2sensor": matrix.tolist()})


def read_extrinsics(params: Dict[str, Any], field: str) -> Tuple[np.ndarray, np.ndarray]:
    if not isinstance(params, dict):
        raise ValueError(f"{field}: expected sensor calibration mapping")
    if "base2camera" in params:
        raise ValueError(f"{field}: base2camera is no longer supported; use sensor2base and base2sensor")
    forward = read_transform(params.get("sensor2base"), field + ".sensor2base")
    backward = read_transform(params.get("base2sensor"), field + ".base2sensor")
    if (not np.allclose(forward @ backward, np.eye(4), rtol=0, atol=1e-6)
            or not np.allclose(backward @ forward, np.eye(4), rtol=0, atol=1e-6)):
        raise ValueError(f"{field}: sensor2base and base2sensor must be inverses")
    return forward, backward


def update_lidar_extrinsics(payload: Dict[str, Any], localization: Path) -> Dict[str, Any]:
    """Rebase all template lidars using their original poses relative to lidar 0."""
    base = load_lidar0_to_base(localization)
    clouds = payload.get("pointclouds")
    if not isinstance(clouds, dict) or not clouds:
        raise ValueError("calibration requires pointclouds for localization override")
    mains = [key for key, entry in clouds.items()
             if isinstance(entry, dict) and "sensor2lidar0" not in entry]
    if len(mains) != 1:
        raise ValueError("localization override requires exactly one main lidar")
    updated = {}
    for topic, entry in clouds.items():
        read_extrinsics(entry, topic)
        transform = base
        if topic != mains[0]:
            relative = entry.get("sensor2lidar0")
            fields = {"tx", "ty", "tz", "qw", "qx", "qy", "qz"}
            if not isinstance(relative, dict) or set(relative) != fields:
                raise ValueError(f"{topic}: missing or invalid sensor2lidar0")
            try:
                transform = base @ pose_to_matrix(**relative)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{topic}: invalid sensor2lidar0: {exc}") from exc
        updated[topic] = {**entry, **extrinsic_pair(transform, field=topic)}
    return {**payload, "pointclouds": round_floats(updated)}


def recording_calibration(calibration: Dict[str, Any]) -> Dict[str, Any]:
    return {"images": calibration["images"], "pointclouds": {
        topic: round_floats(extrinsic_pair(matrix, field=topic))
        for topic, matrix in calibration["pointclouds"].items()
    }}
