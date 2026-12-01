"""Small, ROS-independent readers and geometry for raw recordings."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Tuple

import numpy as np

from data_collect_dag.transforms import normalize_quaternion_xyzw, slerp_quaternion_xyzw


def rotation_quaternion(rotation: np.ndarray) -> np.ndarray:
    """Return an xyzw quaternion, including rotations near 180 degrees."""
    r = np.asarray(rotation, dtype=np.float64)
    # Symmetric eigenproblem avoids division by a small trace or quaternion part.
    k = np.array([
        [r[0, 0]-r[1, 1]-r[2, 2], r[0, 1]+r[1, 0], r[0, 2]+r[2, 0], r[2, 1]-r[1, 2]],
        [r[0, 1]+r[1, 0], r[1, 1]-r[0, 0]-r[2, 2], r[1, 2]+r[2, 1], r[0, 2]-r[2, 0]],
        [r[0, 2]+r[2, 0], r[1, 2]+r[2, 1], r[2, 2]-r[0, 0]-r[1, 1], r[1, 0]-r[0, 1]],
        [r[2, 1]-r[1, 2], r[0, 2]-r[2, 0], r[1, 0]-r[0, 1], np.trace(r)],
    ]) / 3.0
    _, vectors = np.linalg.eigh(k)
    q = vectors[:, -1]
    return normalize_quaternion_xyzw(q if q[3] >= 0 else -q)


def save_raw_cloud(path: Path, message: Any) -> None:
    metadata = {
        "fields": [{"name": f.name, "offset": int(f.offset), "datatype": int(f.datatype),
                    "count": int(f.count)} for f in message.fields],
        "width": int(message.width), "height": int(message.height),
        "point_step": int(message.point_step), "row_step": int(message.row_step),
        "is_bigendian": bool(message.is_bigendian), "is_dense": bool(message.is_dense),
    }
    np.savez(path, data=np.frombuffer(bytes(message.data), dtype=np.uint8),
             metadata=np.array(json.dumps(metadata)))


def load_raw_cloud(path: Path) -> Any:
    with np.load(path, allow_pickle=False) as archive:
        metadata = json.loads(str(archive["metadata"].item()))
        data = archive["data"].tobytes()
    metadata["fields"] = [SimpleNamespace(**field) for field in metadata["fields"]]
    return SimpleNamespace(data=data, **metadata)


def interpolate_pose(times: np.ndarray, positions: np.ndarray, quaternions: np.ndarray,
                     query: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    query = np.asarray(query, dtype=np.int64)
    if len(times) < 2 or np.any(query < times[0]) or np.any(query > times[-1]):
        raise ValueError("pose coverage missing")
    upper = np.clip(np.searchsorted(times, query, side="right"), 1, len(times)-1)
    lower = upper - 1
    # Subtract integers first to preserve small offsets at epoch-nanosecond scale.
    ratio = (query-times[lower]).astype(np.float64) / (times[upper]-times[lower])
    position = positions[lower] + (positions[upper]-positions[lower]) * ratio[:, None]
    quaternion = slerp_quaternion_xyzw(quaternions[lower], quaternions[upper], ratio)
    return position, quaternion
