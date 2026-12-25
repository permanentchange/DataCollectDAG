"""Re-deliver existing metadata and media without access to RAW inputs."""
import copy
import errno
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from data_collect_dag.nuscenes_export import TABLES, export_dataset, run_export


def make_delivery(root, cameras=5):
    root.mkdir()
    tables = {name: [] for name in TABLES}
    for recording in ("r1", "r2"):
        keys = [f"{recording}_c{i}" for i in range(cameras)] + [recording + "_lidar"]
        tables["recording"].append({"token": recording, "sensor_tokens": keys})
        tables["scene"].append({"token": recording + "_scene", "recording_token": recording,
                                "start_frame_index": 2, "end_frame_index": 4})
        for i, key in enumerate(keys):
            camera = i < cameras
            tables["sensor"].append({"token": key, "channel": f"CAM{i}" if camera else "OLD_LIDAR",
                                     "modality": "camera" if camera else "lidar_fusion"})
            if camera:
                tables["calibrated_sensor"].append({"token": key + "_cali", "sensor_token": key,
                                                   "camera_model": "fisheye", "translation": [1, 2, 3]})
        for frame in (2, 3):
            sample = f"{recording}_{frame}"
            tables["sample"].append({"token": sample, "recording_token": recording, "frame_index": frame})
            tables["ego_pose"].append({"token": sample + "_pose", "recording_token": recording,
                                       "timestamp_ns": str(1700000000000000000 + frame)})
            for i, key in enumerate(keys):
                camera = i < cameras
                filename = f"samples/original/{sample}_{key}" + (".jpg" if camera else ".pcd")
                path = root / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                # Opaque bytes prove renaming never decodes/re-encodes media.
                path.write_bytes((sample + key).encode())
                tables["sample_data"].append({
                    "token": sample + key, "sample_token": sample, "sensor_token": key,
                    "calibrated_sensor_token": key + "_cali" if camera else None,
                    "ego_pose_token": sample + "_pose", "filename": filename, "valid": True,
                    "timestamp_ns": str(1700000000000000000 + frame),
                    "alignment_status": "unknown" if camera else None,
                })
    write_tables(root, tables)
    return tables


def write_tables(root, tables):
    for name, rows in tables.items():
        (root / (name + ".json")).write_text(json.dumps(rows), encoding="utf-8")


def load_tables(root):
    return {name: json.loads((root / (name + ".json")).read_bytes()) for name in TABLES}


@pytest.mark.parametrize("cameras", [0, 5, 7])
def test_rename_without_raw_preserves_metadata_media_and_supports_repeat(tmp_path, cameras):
    source, output = tmp_path / "only delivery 中文", tmp_path / "renamed"
    original = make_delivery(source, cameras)
    (source / "old_viewer.html").write_text("unused")
    before = {path: path.read_bytes() for path in source.rglob("*") if path.is_file()}
    options = {"camera_map": {"CAM0": "FRONT"}} if cameras else {}
    dry = export_dataset(source, output, dry_run=True, mode="nus", **options)
    assert not output.exists() and not output.with_suffix(".report.json").exists()
    assert not output.with_suffix(".partial").exists()
    assert export_dataset(source, output, mode="nus", **options) == dry
    changed = load_tables(output)
    assert dry["source_mode"] == "delivery" and dry["saved"] == 4
    assert dry["lidar_map"] == {"OLD_LIDAR": "OLD_LIDAR"}
    assert dry["media_files"] == len(original["sample_data"])
    assert not (output / "old_viewer.html").exists()
    assert json.loads(output.with_suffix(".report.json").read_text()) == dry
    expected = copy.deepcopy(original)
    for sensor in expected["sensor"]:
        if cameras and sensor["channel"] == "CAM0":
            sensor["channel"] = "FRONT"
    channels = {row["token"]: row["channel"] for row in expected["sensor"]}
    for row in expected["sample_data"]:
        old_path = source / row["filename"]
        row["filename"] = f"samples/{channels[row['sensor_token']]}/{old_path.name}"
        new_path = output / row["filename"]
        assert new_path.read_bytes() == old_path.read_bytes()
        assert new_path.stat().st_ino == old_path.stat().st_ino
    assert changed == expected
    for name in set(TABLES) - {"sensor", "sample_data"}:
        assert (output / (name + ".json")).read_bytes() == (source / (name + ".json")).read_bytes()
    assert before == {path: path.read_bytes() for path in source.rglob("*") if path.is_file()}
    second = tmp_path / "again"
    report = run_export(output, second, mode="nus", lidar_name="FINAL_LIDAR",
                        camera_map_items=["FRONT=LAST_FRONT"] if cameras else [])
    assert report["lidar_map"] == {"OLD_LIDAR": "FINAL_LIDAR"}
    assert (second / "samples/FINAL_LIDAR").is_dir()
    if cameras:
        assert (second / "samples/LAST_FRONT").is_dir()


def test_swap_and_shared_media_with_partial_observations(tmp_path):
    source, output = tmp_path / "source", tmp_path / "output"
    tables = make_delivery(source)
    rows = tables["sample_data"]
    rows[0]["valid"] = False  # Invalid observation can still have a JPEG.
    rows[1].update(valid=False, filename=None, ego_pose_token=None)
    rows[6]["filename"] = rows[0]["filename"]  # Reuse an existing exposure.
    write_tables(source, tables)
    report = run_export(source, output, mode="nus", camera_map_items=["CAM0=CAM1", "CAM1=CAM0"])
    result = load_tables(output)
    assert result["sample_data"][0]["valid"] is False
    assert result["sample_data"][1] == rows[1]
    assert result["sample_data"][0]["filename"] == result["sample_data"][6]["filename"]
    assert report["media_files"] == len(rows) - 2
    assert [row["channel"] for row in result["sensor"][:2]] == ["CAM1", "CAM0"]


@pytest.mark.parametrize("problem,match", [
    ("missing_table", "missing"), ("not_array", "array"), ("duplicate_token", "duplicate token"),
    ("unknown_sensor", "unknown.*sensor"), ("unknown_sample", "unknown.*sample"),
    ("unknown_calibration", "unknown.*calibrated"), ("unknown_pose", "unknown.*ego_pose"),
    ("wrong_recording", "another recording"), ("missing_file", "missing"),
    ("invalid_with_missing_file", "missing"), ("null_valid_file", "filename"),
    ("escape", "outside delivery"), ("absolute", "outside delivery"),
    ("symlink_escape", "outside delivery"), ("collision", "conflicting output media"),
])
def test_invalid_delivery_fails_before_output(tmp_path, problem, match):
    source, output = tmp_path / "source", tmp_path / "nested/output"
    tables = make_delivery(source)
    row = tables["sample_data"][0]
    if problem == "missing_table":
        (source / "scene.json").unlink()
    elif problem == "not_array":
        tables["scene"] = {}
    elif problem == "duplicate_token":
        tables["sensor"].append(dict(tables["sensor"][0]))
    elif problem.startswith("unknown_"):
        field = {"unknown_sensor": "sensor_token", "unknown_sample": "sample_token",
                 "unknown_calibration": "calibrated_sensor_token", "unknown_pose": "ego_pose_token"}[problem]
        row[field] = "missing"
    elif problem == "wrong_recording":
        row["sample_token"] = "r2_2"
    elif problem in ("missing_file", "invalid_with_missing_file"):
        (source / row["filename"]).unlink()
        if problem == "invalid_with_missing_file":
            row["valid"] = False
    elif problem == "null_valid_file":
        row["filename"] = None
    elif problem in ("escape", "absolute", "symlink_escape"):
        outside = tmp_path / "outside.jpg"
        outside.write_bytes(b"outside")
        if problem == "symlink_escape":
            (source / row["filename"]).unlink()
            (source / row["filename"]).symlink_to(outside)
        else:
            row["filename"] = "../outside.jpg" if problem == "escape" else str(outside)
    else:
        new_path = source / "other" / Path(row["filename"]).name
        new_path.parent.mkdir()
        new_path.write_bytes(b"collision")
        tables["sample_data"][6]["filename"] = new_path.relative_to(source).as_posix()
    if problem != "missing_table":
        write_tables(source, tables)
    with pytest.raises(ValueError, match=match):
        export_dataset(source, output, mode="nus")
    assert not output.parent.exists()


@pytest.mark.parametrize("options,match", [
    ({"camera_map_items": ["UNKNOWN=NEW"]}, "available camera names.*CAM0"),
    ({"camera_map_items": ["CAM0=CAM1"]}, "unique"),
    ({"camera_map_items": ["CAM0=../BAD"]}, "invalid sensor name"),
    ({"camera_map_items": ["CAM0=A", "CAM0=B"]}, "duplicate --camera-map"),
    ({"lidar_name": "CAM0"}, "unique"), ({"lidar_name": ""}, "invalid sensor name"),
    ({"meets_target_only": True}, "require --mode raw"),
    ({"lidar_calibration": Path("missing.json")}, "require --mode raw"),
    ({"lidar_calibration_map_items": ["top=/top"]}, "require --mode raw"),
])
def test_invalid_options_fail_before_output(tmp_path, options, match):
    source, output = tmp_path / "source", tmp_path / "output"
    make_delivery(source)
    with pytest.raises(ValueError, match=match):
        run_export(source, output, mode="nus", **options)
    assert not output.exists() and not output.with_suffix(".partial").exists()


@pytest.mark.parametrize("existing", ["output", "partial", "report", "source", "inside", "ancestor"])
def test_refuses_existing_or_overlapping_output(tmp_path, existing):
    source, output = tmp_path / "source", tmp_path / "output"
    make_delivery(source)
    if existing == "output":
        output.mkdir()
    elif existing == "partial":
        output.with_suffix(".partial").mkdir()
    elif existing == "report":
        output.with_suffix(".report.json").write_text("{}")
    else:
        output = {"source": source, "inside": source / "nested", "ancestor": tmp_path}[existing]
    with pytest.raises(ValueError, match="outside source|already exists"):
        run_export(source, output, mode="nus")


def test_cross_filesystem_is_rejected_during_dry_run(tmp_path, monkeypatch):
    from data_collect_dag import nuscenes_delivery
    source, output = tmp_path / "source", tmp_path / "new/output"
    make_delivery(source)
    fake = SimpleNamespace(stat=lambda: SimpleNamespace(st_dev=source.stat().st_dev + 1))
    monkeypatch.setattr(nuscenes_delivery, "nearest_existing_path", lambda _: fake)
    with pytest.raises(ValueError, match="same filesystem"):
        run_export(source, output, mode="nus", dry_run=True)
    assert not output.parent.exists()


def test_link_failure_retains_partial_and_leaves_source_unchanged(tmp_path, monkeypatch):
    from data_collect_dag import nuscenes_delivery
    source, output = tmp_path / "source", tmp_path / "output"
    make_delivery(source)
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    def fail_link(*args):
        raise OSError(errno.EXDEV, "hard link failed")
    monkeypatch.setattr(nuscenes_delivery.os, "link", fail_link)
    with pytest.raises(OSError, match="hard link failed"):
        run_export(source, output, mode="nus")
    assert output.with_suffix(".partial").is_dir()
    assert not output.exists() and not output.with_suffix(".report.json").exists()
    assert before == {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}


@pytest.mark.parametrize("compatibility", [False, True])
def test_cli_renames_delivery_and_requires_explicit_mode(tmp_path, compatibility):
    source, output = tmp_path / "source", tmp_path / "output"
    make_delivery(source)
    command = ([sys.executable, str(Path("tools/nuscenes/export.py").resolve())] if compatibility else
               [sys.executable, "-m", "data_collect_dag", "tools", "export"])
    args = [str(source), "-o", str(output), "--camera-map", "CAM0=FRONT", "--lidar-name", "FUSED"]
    result = subprocess.run(command + args, text=True, capture_output=True, timeout=20)
    assert result.returncode == 1 and "RAW session manifest not found" in result.stderr
    result = subprocess.run(command + args + ["--mode", "nus"], text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["source_mode"] == "delivery"
    assert (output / "samples/FRONT").is_dir() and (output / "samples/FUSED").is_dir()
