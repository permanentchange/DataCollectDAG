"""Focused offline checks for independent localization and scene accounting."""
from types import SimpleNamespace

import pytest

from data_collect_dag.nuscenes_export import _poses, _pose_at, _scene_record, _trajectory_for
from data_collect_dag.recording_files import PoseFile


def write_poses(path, times):
    writer = PoseFile(path)
    for i, stamp in enumerate(times):
        writer.write(SimpleNamespace(position_xyz=[0, 0, 0], quaternion_xyzw=[0, 0, 0, 1],
                     meta=SimpleNamespace(source_timestamp_ns=stamp, receive_timestamp_ns=(i+1)*10**9)))
    writer.handle.close()


def test_pose_gap_blocks_interpolation_but_keeps_both_sides(tmp_path):
    path = tmp_path / "odom.csv"
    write_poses(path, [10**9, 1100000000, 1400000000, 1500000000])
    trajectory = _poses(path, 150)[0][:4]
    _pose_at(trajectory, [1050000000])
    _pose_at(trajectory, [1450000000])
    with pytest.raises(ValueError, match="segment boundary"):
        _pose_at(trajectory, [1250000000])


def test_pose_clock_epochs_are_selected_by_receive_time(tmp_path):
    path = tmp_path / "odom.csv"
    write_poses(path, [10**9, 1100000000, 10**9, 1100000000])
    epochs = _poses(path)
    assert len(epochs) == 2
    early = _trajectory_for(epochs, 1050000000, 10**9)
    late = _trajectory_for(epochs, 1050000000, 4*10**9)
    assert early[3][0] != late[3][0]


def test_scene_sample_count_does_not_include_removed_frames():
    _, stats = _scene_record("0"*32, 0, 4, 10**9, 4*10**9, 2, 2*10**9)
    assert stats["samples"] == 2
    assert stats["duration_sec"] == 3
