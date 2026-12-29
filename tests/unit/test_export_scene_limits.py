import copy
import json
import shutil
import struct
from types import SimpleNamespace

import pytest

from data_collect_dag.nuscenes_export import export_dataset
from data_collect_dag.raw_data import save_raw_cloud
from data_collect_dag.recording_files import PoseFile
from tests.unit.test_lidar_export import raw_session


def timeline(root, seconds, base_ns=10**9):
    directories = sorted(root.glob("*/recording_meta.json"))
    directory = directories[0].parent
    for meta in directories[1:]:
        shutil.rmtree(meta.parent)
    template = json.loads((directory / "frame.json").read_text())
    entries = []
    for index, seconds_from_start in enumerate(seconds):
        stamp = base_ns + round(seconds_from_start * 10**9)
        group = copy.deepcopy(template)
        group.update(token=f"{1000+index:032x}", frame_index=index, reference_timestamp_ns=str(stamp))
        for row in group["observations"].values():
            row["timestamp_ns"] = str(stamp)
        name = f"frame_{index}.json"
        (directory / name).write_text(json.dumps(group))
        entries.append({"filename": name})
    (directory / "index.jsonl").write_text("".join(json.dumps(row)+"\n" for row in entries))
    return directory


def export(root, output, **kwargs):
    return export_dataset(root, output, lidar_calibration_map={"top_lidar": "/rslidar_points"}, **kwargs)


def test_default_limits_split_39_seconds_without_reusing_boundary_frames(raw_session, tmp_path):
    timeline(raw_session, [index / 2 for index in range(79)])
    report = export(raw_session, tmp_path / "delivery")
    assert report["thresholds"] == {"min_scene_sec": 1, "max_scene_sec": 10, "max_frame_gap_ms": 2000,
                                     "max_pose_gap_ms": 150, "pose_padding_ms": 80}
    assert report["saved"] == 79 and not report["skipped"] and not report["excluded_scenes"]
    assert [row["duration_sec"] for row in report["scenes"]] == [10, 10, 10, 7.5]
    assert [row["samples"] for row in report["scenes"]] == [21, 21, 21, 16]
    assert [row["start_frame_index"] for row in report["scenes"]] == [0, 21, 42, 63]
    samples = json.loads((tmp_path / "delivery/sample.json").read_text())
    assert [row["frame_index"] for row in samples] == list(range(79))
    assert len({row["token"] for row in samples}) == 79
    assert not (tmp_path / "delivery/.prepared").exists()


def test_maximum_is_inclusive_and_short_tail_is_excluded(raw_session, tmp_path):
    timeline(raw_session, [0, 1, 2, 3, 4, 5, 5.5])
    report = export(raw_session, tmp_path / "delivery", max_scene_sec=2)
    assert [row["duration_sec"] for row in report["scenes"]] == [2, 2]
    assert report["saved"] == 6
    [tail] = report["excluded_scenes"]
    assert (tail["start_frame_index"], tail["samples"], tail["duration_sec"]) == (6, 1, 0)
    assert tail["reason"] == "below_min_scene_sec"
    assert len(json.loads((tmp_path / "delivery/sample.json").read_text())) == 6
    assert len(list((tmp_path / "delivery").rglob("*.pcd"))) == 6


def test_frame_gap_is_in_milliseconds_and_strictly_greater_splits(raw_session, tmp_path):
    timeline(raw_session, [0, 2, 4.000000001])
    report = export(raw_session, tmp_path / "delivery", min_scene_sec=0, max_frame_gap_ms=2000)
    assert [row["samples"] for row in report["scenes"]] == [2, 1]
    assert report["scenes"][0]["max_gap_ms"] == 2000


@pytest.mark.parametrize("limit", [{"max_scene_sec": .6e-9}, {"max_frame_gap_ms": .6e-6}])
def test_fractional_nanosecond_limits_are_not_rounded_up(raw_session, tmp_path, limit):
    timeline(raw_session, [0, 1e-9])
    report = export(raw_session, tmp_path / "delivery", min_scene_sec=0, **limit)
    assert [row["samples"] for row in report["scenes"]] == [1, 1]


def test_excluding_bad_group_does_not_split_valid_neighbors(raw_session, tmp_path):
    directory = timeline(raw_session, [0, .5, 1, 1.5, 2])
    path = directory / "frame_1.json"
    group = json.loads(path.read_text())
    group["observations"]["rf"]["filename"] = "missing.npz"
    path.write_text(json.dumps(group))
    report = export(raw_session, tmp_path / "delivery")
    assert len(report["scenes"]) == 1 and report["saved"] == 4
    assert report["scenes"][0]["duration_sec"] == 2
    assert report["skipped"][0]["frame_index"] == 1


def test_pose_discontinuity_splits_scenes_even_when_frame_gap_is_small(raw_session, tmp_path):
    epoch = 1_700_000_000_000_000_000
    directory = timeline(raw_session, [0, .1, .2, 1, 1.1, 1.2], epoch)
    manifest = json.loads((raw_session / "manifest.json").read_text())
    manifest["recording"].update(pose_source="pose", pose_file="odom.csv")
    (raw_session / "manifest.json").write_text(json.dumps(manifest))
    writer = PoseFile(raw_session / "odom.csv")
    try:
        for offset in [*range(-10, 41), *range(80, 141)]:
            stamp = epoch + offset * 10_000_000
            writer.write(SimpleNamespace(position_xyz=[0, 0, 0], quaternion_xyzw=[0, 0, 0, 1],
                                         meta=SimpleNamespace(source_timestamp_ns=stamp, receive_timestamp_ns=stamp)))
    finally:
        writer.handle.close()
    for path in directory.glob("frame_*.json"):
        group = json.loads(path.read_text())
        stamp = int(group["reference_timestamp_ns"])
        for key, row in group["observations"].items():
            name = f"{group['frame_index']}_{key}.npz"
            fields = [SimpleNamespace(name=name, datatype=dtype, offset=offset, count=1)
                      for name, dtype, offset in (("x", 7, 0), ("y", 7, 4), ("z", 7, 8), ("timestamp", 8, 12))]
            cloud = SimpleNamespace(width=1, height=1, point_step=20, row_step=20,
                                    data=struct.pack("<fffd", 1, 2, 3, stamp/1e9), fields=fields,
                                    is_bigendian=False, is_dense=True)
            save_raw_cloud(directory / name, cloud)
            row["filename"] = name
        path.write_text(json.dumps(group))
    report = export(raw_session, tmp_path / "delivery", min_scene_sec=0)
    assert report["saved"] == 6 and not report["skipped"]
    assert [row["samples"] for row in report["scenes"]] == [3, 3]
    assert [row["duration_sec"] for row in report["scenes"]] == [.2, .2]


@pytest.mark.parametrize("limits", [
    {"min_scene_sec": -1}, {"min_scene_sec": 11}, {"max_scene_sec": 0}, {"max_scene_sec": float("nan")},
    {"max_frame_gap_ms": 0}, {"max_frame_gap_ms": float("inf")}, {"max_pose_gap_ms": 0}, {"pose_padding_ms": -1},
])
def test_invalid_limits_fail_before_creating_work_directory(tmp_path, limits):
    with pytest.raises(ValueError, match="invalid export continuity thresholds"):
        export_dataset(tmp_path / "missing", tmp_path / "delivery", **limits)
    assert not (tmp_path / "delivery.partial").exists()
    assert not (tmp_path / "delivery").exists()
