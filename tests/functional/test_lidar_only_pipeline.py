"""Verify the shipped lidar-only DAG writes complete, unmodified cloud groups."""

import json
import queue
import struct
import time
from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.app import load_calibration
from data_collect_dag.config import load_app_config
from data_collect_dag.config_templates import export_config_templates
from data_collect_dag.models import FrameMeta, PointCloudFrame
from data_collect_dag.raw_data import load_raw_cloud
from data_collect_dag.ros_adapter import RosAdapter
from data_collect_dag.session import SessionRuntime
from data_collect_dag.status import StatusManager
from tests.helpers import wait_until


@pytest.mark.parametrize("ros_version", [1, 2])
def test_lidar_only_saves_without_camera_pose_or_speed(tmp_path, monkeypatch, ros_version):
    root = export_config_templates(tmp_path / "config", car_id="sa15", ros_version=ros_version)
    config = load_app_config(root / "cfg.yaml")
    config.output_root_dir = tmp_path
    config.disk_storage_need_gb = config.disk_storage_limit_gb = None
    pipeline = config.pipelines["x2_v2_lidar_only"]
    pipeline.runtime.main_frame_delay_ms = 0
    pipeline.runtime.stop_timeout_sec = 5
    pipeline.continuity.recover_after_sec = 0
    adapter = RosAdapter(config.topics, config.ros_node_name, config.control)
    checked = []

    def precheck(keys, timeout_ms):
        checked.extend(keys)
        assert timeout_ms == 600000
        return []

    monkeypatch.setattr(adapter, "wait_for_topic_messages", precheck)
    session = SessionRuntime(config, pipeline, load_calibration(config.calibration_path),
                             adapter, StatusManager(), queue.Queue().put)
    expected = {}
    session.start()
    try:
        # Five warmup periods, seven complete groups, then one incomplete group.
        for index in range(13):
            reference = 1_700_000_000_000_000_000 + index * 100_000_000
            order = [key for key in pipeline.topics if key != pipeline.main_source] + [pipeline.main_source]
            for key in order:
                if index == 12 and key == "front_left_lidar":
                    continue
                topic = config.topics[key]
                stamp = reference + (0 if key == pipeline.main_source else 10_000_000)
                payload = struct.pack("<ffff", float(index), 2.0, 3.0, 42.0)
                message = SimpleNamespace(
                    fields=[SimpleNamespace(name=name, offset=i * 4, datatype=7, count=1)
                            for i, name in enumerate(("x", "y", "z", "intensity"))],
                    width=1, height=1, point_step=16, row_step=16, data=payload,
                    is_bigendian=False, is_dense=True,
                )
                meta = FrameMeta(key, topic.topic, topic.sensor_name, topic.role, stamp, time.time_ns())
                session.accept_frame(key, PointCloudFrame(meta, None, raw_msg_ref=message))
                expected[key, stamp] = payload
            sequence = session._next_sequence
            wait_until(lambda: session._next_commit >= sequence, timeout=2)
    finally:
        session.stop()

    assert set(checked) == set(pipeline.topics)
    assert session.metrics.metrics.samples_saved == 7
    assert session.metrics.metrics.samples_failed == 0
    assert session.metrics.metrics.samples_skipped >= 1
    manifest = json.loads((session.recording.root / "manifest.json").read_text())
    assert manifest["recording"]["cameras"] == []
    assert manifest["main_source"] == "top_lidar_scope"
    assert manifest["sensors"]["top_lidar_scope"] == {"topic": "/tanway/scope", "sensor_name": "top_lidar"}
    assert "top_lidar" not in manifest["sensors"]
    assert manifest["recording"]["pose_source"] is None
    [row] = [json.loads(line) for line in session.recording.catalog.read_text().splitlines()]
    assert row["closed"] and not row["error"] and row["poses"] == 0
    recording = session.recording.root / row["token"]
    entries = [json.loads(line) for line in (recording / "index.jsonl").read_text().splitlines()]
    assert len(entries) == 7
    for entry in entries:
        group_path = recording / entry["filename"]
        group = json.loads(group_path.read_text())
        assert set(group["observations"]) == set(pipeline.topics)
        for key, observation in group["observations"].items():
            path = group_path.parent / observation["filename"]
            assert path.suffix == ".npz"
            if key == "top_lidar_scope":
                assert path.name == "top_lidar.npz"
            cloud = load_raw_cloud(path)
            assert cloud.data == expected[key, int(observation["timestamp_ns"])]
            assert [field.name for field in cloud.fields] == ["x", "y", "z", "intensity"]
            with np.load(path, allow_pickle=False) as archive:
                assert archive["data"].dtype == np.uint8
    assert not list(recording.rglob("*.jpg"))
    assert not (recording / "odom.csv").exists()
    from data_collect_dag.nuscenes_export import export_dataset

    report = export_dataset(session.session_root, tmp_path / 'delivery')
    assert report['saved'] == 7 and not report['skipped']
    assert report['pointcloud_processing'] == 'static_fusion'
