"""Rename a delivered dataset without RAW inputs or media conversion."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from data_collect_dag.config import validate_storage_name
from data_collect_dag.storage import nearest_existing_path


def _source_file(root: Path, filename: str) -> Path:
    relative = Path(filename)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"media filename is outside delivery: {filename}")
    path = (root / relative).resolve()
    if root not in path.parents:
        raise ValueError(f"media filename is outside delivery: {filename}")
    if not path.is_file():
        raise ValueError(f"delivery file missing: {filename}")
    return path


def _reference(index: Dict[str, Any], token: Any, field: str) -> Dict[str, Any]:
    if not isinstance(token, str) or token not in index:
        raise ValueError(f"unknown {field}: {token!r}")
    return index[token]


def _validate_references(tables: Dict[str, Any], indices: Dict[str, Any]) -> None:
    for row in tables["recording"]:
        sensors = row.get("sensor_tokens")
        if not isinstance(sensors, list) or any(not isinstance(key, str) for key in sensors):
            raise ValueError("recording.sensor_tokens must be an array of tokens")
        if len(set(sensors)) != len(sensors):
            raise ValueError("duplicate recording.sensor_tokens")
        for token in sensors:
            _reference(indices["sensor"], token, "recording.sensor_tokens")
    for name in ("sample", "scene", "ego_pose"):
        for row in tables[name]:
            _reference(indices["recording"], row.get("recording_token"), f"{name}.recording_token")
    for row in tables["calibrated_sensor"]:
        _reference(indices["sensor"], row.get("sensor_token"), "calibrated_sensor.sensor_token")
    for row in tables["sample_data"]:
        sample = _reference(indices["sample"], row.get("sample_token"), "sample_data.sample_token")
        _reference(indices["sensor"], row.get("sensor_token"), "sample_data.sensor_token")
        recording = indices["recording"][sample["recording_token"]]
        if row["sensor_token"] not in recording["sensor_tokens"]:
            raise ValueError("sample_data sensor belongs to another recording")
        for field, table in (("ego_pose_token", "ego_pose"), ("calibrated_sensor_token", "calibrated_sensor")):
            if row.get(field) is not None:
                target = _reference(indices[table], row[field], f"sample_data.{field}")
                if (table == "ego_pose" and target["recording_token"] != sample["recording_token"]
                        or table == "calibrated_sensor" and target["sensor_token"] != row["sensor_token"]):
                    raise ValueError(f"sample_data.{field} belongs to another sensor or recording")


def rename_delivery(source: Path, output: Path, dry_run: bool = False,
                    camera_map: Optional[Dict[str, str]] = None,
                    lidar_name: Optional[str] = None) -> Dict[str, Any]:
    """Preflight seven tables and hard-link their media into a new delivery."""
    from data_collect_dag.nuscenes_export import TABLES

    source, output = source.expanduser().resolve(), output.expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"source directory does not exist: {source}")
    if output == source or source in output.parents or output in source.parents:
        raise ValueError("delivery output must be outside source delivery")
    partial = output.with_name(output.name + ".partial")
    report_path = output.with_name(output.name + ".report.json")
    if any(path.exists() or path.is_symlink() for path in (output, partial, report_path)):
        raise ValueError("output, partial directory or report already exists")

    payloads, tables, indices = {}, {}, {}
    for name in TABLES:
        payloads[name] = _source_file(source, name + ".json").read_bytes()
        rows = json.loads(payloads[name])
        if not isinstance(rows, list):
            raise ValueError(f"{name}.json must contain an array")
        index = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("token"), str) or not row["token"]:
                raise ValueError(f"{name}.json requires object rows with nonempty tokens")
            if row["token"] in index:
                raise ValueError(f"duplicate token in {name}.json: {row['token']}")
            index[row["token"]] = row
        tables[name], indices[name] = rows, index
    _validate_references(tables, indices)

    cameras = set()
    for row in tables["sensor"]:
        validate_storage_name(row.get("channel"))
        if row.get("modality") not in ("camera", "lidar_fusion"):
            raise ValueError(f"unsupported sensor modality: {row.get('modality')!r}")
        if row["modality"] == "camera":
            cameras.add(row["channel"])
    camera_map = {} if camera_map is None else dict(camera_map)
    if set(camera_map) - cameras:
        raise ValueError("unknown camera name: " + ", ".join(sorted(set(camera_map) - cameras))
                         + "; available camera names: " + ", ".join(sorted(cameras)))
    if lidar_name is not None:
        validate_storage_name(lidar_name)
    resolved_cameras, resolved_lidars = {}, {}
    for row in tables["sensor"]:
        old = row["channel"]
        new = camera_map.get(old, old) if row["modality"] == "camera" else (
            old if lidar_name is None else lidar_name)
        row["channel"] = validate_storage_name(new)
        (resolved_cameras if row["modality"] == "camera" else resolved_lidars)[old] = new
    for row in tables["recording"]:
        channels = [indices["sensor"][key]["channel"] for key in row["sensor_tokens"]]
        if len(set(channels)) != len(channels):
            raise ValueError(f"camera and fused lidar output names must be unique in recording {row['token']}")

    links = {}
    for row in tables["sample_data"]:
        if not isinstance(row.get("valid"), bool):
            raise ValueError("sample_data.valid must be boolean")
        filename = row.get("filename")
        if filename is None and row["valid"] is False:
            continue
        if not isinstance(filename, str) or not filename:
            raise ValueError("sample_data requires a nonempty filename for available media")
        path = _source_file(source, filename)
        channel = indices["sensor"][row["sensor_token"]]["channel"]
        relative = Path("samples") / channel / Path(filename).name
        if relative in links and links[relative] != path:
            raise ValueError(f"conflicting output media path: {relative}")
        links[relative] = path
        row["filename"] = relative.as_posix()
    destination_device = nearest_existing_path(output.parent).stat().st_dev
    if any(path.stat().st_dev != destination_device for path in links.values()):
        raise ValueError("delivery must be on the same filesystem as all media (hard links only)")
    for name in ("sensor", "sample_data"):
        payloads[name] = (json.dumps(tables[name], ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    report = {"source_mode": "delivery", "source_path": str(source),
              "camera_map": resolved_cameras, "lidar_map": resolved_lidars,
              "saved": len(tables["sample"]), "media_files": len(links)}
    if dry_run:
        return report

    partial.mkdir(parents=True)
    for name, payload in payloads.items():
        with (partial / (name + ".json")).open("xb") as handle:
            handle.write(payload)
    for relative, path in links.items():
        target = partial / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(path, target)
    # Refuse a destination created while processing rather than replacing it.
    if output.exists() or output.is_symlink():
        raise ValueError("output already exists")
    partial.rename(output)
    with report_path.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return report
