import csv
from contextlib import contextmanager
import json
import math
import struct
import time
from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.app import load_calibration
from data_collect_dag.config import load_app_config
from data_collect_dag.config_templates import export_config_templates
from data_collect_dag.pose_process import PoseProcessWriter
from data_collect_dag.models import FrameMeta, ImageFrame, PointCloudFrame, VehicleStatusFrame
from data_collect_dag.nuscenes_export import export_dataset
from data_collect_dag.ros_adapter import RosAdapter
from data_collect_dag.session import SessionRuntime
from data_collect_dag.status import StatusManager
from tests.helpers import wait_until
from tests.unit.test_pose_process import _crashed_transport, _transport


@contextmanager
def _epoch_transport(spec, receive, name, domain):
    def at_epoch(message):
        message.header.stamp.sec += 1_700_000_000
        receive(message)

    with _transport(spec, at_epoch, name, domain) as executor:
        yield executor


def _feed_media_group(session, stamp):
    def meta(key):
        topic = session.app_config.topics[key]
        return FrameMeta(key, topic.topic, topic.sensor_name, topic.role, stamp, time.time_ns())

    frames = {}
    for key, topic in session.recording.sources.items():
        if topic.role == "image":
            width, height = session.calibration["images"][topic.topic]["resolution"]
            divisor = math.gcd(width, height)
            width, height = width // divisor, height // divisor
            frames[key] = ImageFrame(meta(key), np.zeros((height, width, 3), np.uint8), "bgr8", width, height)
        else:
            fields = [SimpleNamespace(name=name, datatype=dtype, offset=offset, count=1)
                      for name, dtype, offset in (("x", 7, 0), ("y", 7, 4), ("z", 7, 8), ("timestamp", 8, 12))]
            cloud = SimpleNamespace(width=1, height=1, point_step=20, row_step=20,
                                    data=struct.pack("<fffd", 5, 0, 0, stamp / 1e9), fields=fields,
                                    is_bigendian=False, is_dense=True)
            frames[key] = PointCloudFrame(meta(key), None, raw_msg_ref=cloud)
    session.accept_frame("iccp_status", VehicleStatusFrame(meta("iccp_status"), 1.))
    for key, frame in frames.items():
        if key != session.pipeline.main_source:
            session.accept_frame(key, frame)
    session.accept_frame(session.pipeline.main_source, frames[session.pipeline.main_source])


def _session(tmp_path, monkeypatch, transport=_transport):
    config = load_app_config(export_config_templates(tmp_path / "config", car_id="sa9") / "cfg.yaml")
    config.output_root_dir = tmp_path / "data"
    config.disk_storage_limit_gb = config.disk_storage_need_gb = None
    adapter = RosAdapter(config.topics, config.ros_node_name, config.control)

    def create(session, root, capacity, key):
        return PoseProcessWriter(session, root, capacity, config.topics[key], "/collector_pose_recording", 0,
                                 transport_factory=transport)

    monkeypatch.setattr(adapter, "create_localization_writer", create)
    status = StatusManager()
    session = SessionRuntime(config, config.pipelines["x2"], load_calibration(config.calibration_path),
                             adapter, status, lambda command: None)
    return session


def test_session_keeps_pose_process_through_pause_and_media_backpressure(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch)
    session.start()
    root = session.session_root / "raw_recordings"

    def rows():
        with (root / "odom.csv").open() as stream:
            return len(list(csv.DictReader(stream)))

    try:
        wait_until(lambda: rows() >= 2)
        pid = session.recording.localization.process.pid
        session.pause()
        before = rows()
        wait_until(lambda: rows() >= before + 3)
        session.resume()
        with session._state_condition:
            session.recording._groups = 1  # Model an admitted media job still being saved.
            session.recording.backpressure("save_queue_full")
        try:
            assert session.recording.draining
            before = rows()
            wait_until(lambda: rows() >= before + 3)
            assert session.recording.localization.process.pid == pid
        finally:
            with session._state_condition:
                session.recording._groups = 0
                session.recording._resume_if_empty()
    finally:
        session.stop()
    summary = json.loads((session.session_root / "session_summary.json").read_text())
    assert summary["end_status"] == "STOPPED"
    assert rows() == summary["metrics"]["received_messages"]["localization"]
    assert rows() == summary["metrics"]["performance"]["counts"]["poses_written"]
    assert not session.recording.localization.process.is_alive()


def test_pose_process_crash_keeps_media_admission_and_marks_final_session_failed(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch, _crashed_transport)
    session.start()
    try:
        wait_until(lambda: bool(session.status_manager.snapshot().last_error))
        assert session._active and session._accepting_frames
        key = session.pipeline.main_source
        topic = session.app_config.topics[key]
        meta = FrameMeta(key, topic.topic, topic.sensor_name, "image", 10**9, time.time_ns())
        session.accept_frame(key, ImageFrame(meta, None, "bgr8", 1, 1))
        assert session.metrics.metrics.main_frame_events == 1
    finally:
        with pytest.raises(RuntimeError):
            session.stop()
    summary = json.loads((session.session_root / "session_summary.json").read_text())
    assert summary["end_status"] == "FAILED" and summary["last_error"]
    assert not session.recording.localization.process.is_alive()


@pytest.mark.parametrize("save_fails", [False, True], ids=["complete-groups", "media-write-failure"])
def test_pose_process_session_finalizes_nonempty_recording(tmp_path, monkeypatch, save_fails):
    session = _session(tmp_path, monkeypatch, _epoch_transport)
    if save_fails:
        from data_collect_dag.recording_files import MediaFiles
        original = MediaFiles.write

        def fail_one(self, staging, key, frame):
            if key == session.pipeline.main_source:
                raise OSError("synthetic media write failure")
            return original(self, staging, key, frame)

        monkeypatch.setattr(MediaFiles, "write", fail_one)
    session.start()
    root = session.recording.root

    def poses():
        with (root / "odom.csv").open() as handle:
            return list(csv.DictReader(handle))

    try:
        wait_until(lambda: len(poses()) >= 40)
        stamp = int(poses()[20]["timestamp_ns"])
        _feed_media_group(session, stamp)
        if save_fails:
            wait_until(lambda: session.metrics.metrics.samples_failed == 1)
        else:
            _feed_media_group(session, stamp + 100_000_000)
            wait_until(lambda: session.metrics.metrics.samples_saved == 2)
            wait_until(lambda: int(poses()[-1]["timestamp_ns"]) >= stamp + 180_000_000)
    finally:
        if save_fails:
            with pytest.raises(RuntimeError, match="synthetic media write failure"):
                session.stop()
        else:
            session.stop()

    summary = json.loads((session.session_root / "session_summary.json").read_text())
    [record] = [json.loads(line) for line in (root / "recordings.jsonl").read_text().splitlines()]
    directory = root / record["token"]
    assert record == json.loads((directory / "recording_meta.json").read_text())
    assert record["closed"] is not save_fails
    assert summary["end_status"] == ("FAILED" if save_fails else "STOPPED")
    assert summary["metrics"]["performance"]["counts"]["recordings"] == 1
    assert not session.recording.localization.process.is_alive()
    if save_fails:
        assert record["error"] == "synthetic media write failure"
        assert summary["metrics"]["performance"]["counts"]["recordings_incomplete"] == 1
        return

    assert record["error"] is None and record["saved"] == 2
    index = [json.loads(line) for line in (directory / "index.jsonl").read_text().splitlines()]
    assert len(index) == 2
    for item in index:
        path = directory / item["filename"]
        group = json.loads(path.read_text())
        assert set(group["observations"]) == set(session.recording.sources)
        assert all((path.parent / row["filename"]).is_file() for row in group["observations"].values())
    pose_meta = json.loads((root / "pose_meta.json").read_text())
    assert pose_meta["map_from_odom"] == session.recording.localization.map_from_odom
    assert pose_meta["poses"] == len(poses()) == summary["metrics"]["received_messages"]["localization"]
    assert record["map_from_odom"] in (None, pose_meta["map_from_odom"])
    for source in (session.session_root, directory):
        report = export_dataset(source, tmp_path / "delivery", dry_run=True, min_scene_sec=0)
        assert report["saved"] == 2 and not report["skipped"]
        assert len(report["scenes"]) == 1
    assert not (tmp_path / "delivery").exists()

    from data_collect_dag import nuscenes_export
    compensate = nuscenes_export._compensate
    calls = []

    def tracked(*args):
        calls.append(1)
        return compensate(*args)

    monkeypatch.setattr(nuscenes_export, "_compensate", tracked)
    result = export_dataset(session.session_root, tmp_path / "delivery", min_scene_sec=0)
    assert len(calls) == 10  # Two groups, five lidars; publishing uses the cache.
    assert result["saved"] == 2 and result["scenes"] == report["scenes"]
    matrices = [np.asarray(session.calibration["pointclouds"][topic.topic])
                for topic in session.recording.sources.values() if topic.role == "pointcloud"]
    expected = np.asarray([matrix[:3, :3] @ [5., 0, 0] + matrix[:3, 3] for matrix in matrices], dtype="<f4")
    for path in (tmp_path / "delivery").rglob("*.pcd"):
        payload = path.read_bytes().split(b"DATA binary\n", 1)[1]
        np.testing.assert_array_equal(np.frombuffer(payload, dtype="<f4").reshape(-1, 3), expected)
    image_sources = {}
    for item in index:
        path = directory / item["filename"]
        for row in json.loads(path.read_text())["observations"].values():
            if row["filename"].endswith(".jpg"):
                image_sources[row["token"]] = path.parent / row["filename"]
    for path in (tmp_path / "delivery").rglob("*.jpg"):
        assert path.stat().st_ino == image_sources[path.stem].stat().st_ino
    assert not (tmp_path / "delivery/.prepared").exists()
