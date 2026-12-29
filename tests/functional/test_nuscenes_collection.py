"""Run the ordinary sample DAG with a parallel recording sink and offline export."""

import csv
import json
from pathlib import Path
import queue
import struct
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.app import load_calibration
from data_collect_dag.config import load_app_config
from data_collect_dag.models import FrameMeta, ImageFrame, LocalizationFrame, PointCloudFrame, VehicleStatusFrame
from data_collect_dag.ros_adapter import RosAdapter
from data_collect_dag.session import SessionRuntime
from data_collect_dag.status import StatusManager
from tests.helpers import wait_until
from tools.nuscenes.export import export_dataset
from tools.nuscenes.preview import generate_preview


PERIOD_NS = 100_000_000
EPOCH = 1_700_000_000_000_000_000


@pytest.fixture
def collection(tmp_path, monkeypatch, request):
    cfg = load_app_config(Path("demo/cfg.yaml"))
    cfg.output_root_dir = tmp_path
    cfg.disk_storage_need_gb = cfg.disk_storage_limit_gb = None
    mode = getattr(request, "param", False)
    profile = "x2_v2" if mode == "x2_v2" else "x2"
    pipeline = cfg.pipelines[profile]
    # Legacy custom continuous graphs without the optional gate remain supported.
    # Explicitly opt into the demo's gate in the new cycle tests.
    if mode is not True:
        pipeline.nodes_by_id.pop("recording_gate")
        pipeline.predecessors.pop("recording_gate")
        pipeline.successors.pop("recording_gate")
        pipeline.successors["start"] = ["speed_gate"]
        pipeline.predecessors["speed_gate"] = ["start"]
    # Synthetic feed() supplies the complete pose span before the main event.
    pipeline.runtime.main_frame_delay_ms = 0
    pipeline.continuity.recover_after_sec = 0
    pipeline.runtime.stop_timeout_sec = 5
    cfg.calibration_path = Path("demo/calibration/sa9/cali.json")
    calibration = load_calibration(cfg.calibration_path)
    if profile == "x2_v2":
        # Synthetic Scope + five-camera vehicle for end-to-end coverage. This
        # is a test fixture only, not a physical calibration conversion.
        clouds = calibration["pointclouds"]
        clouds["/tanway/scope"] = clouds.pop("/rslidar_points")
    adapter = RosAdapter(cfg.topics, cfg.ros_node_name, cfg.control)
    adapter.wait_for_topic_messages = lambda *args: pytest.fail("unexpected input precheck")
    commands = queue.Queue()
    session = SessionRuntime(cfg, pipeline, calibration, adapter, StatusManager(), commands.put)
    return session, commands


def meta(session, key, stamp):
    topic = session.app_config.topics[key]
    return FrameMeta(key, topic.topic, topic.sensor_name, topic.role, stamp, time.time_ns())


def pose(session, stamp):
    return LocalizationFrame(meta(session, "localization", stamp), [float(stamp - EPOCH) / 1e9, 0, 0], [0, 0, 0, 1], None, None)


def cloud(stamp):
    fields = [SimpleNamespace(name=key, datatype=dtype, offset=offset, count=1)
              for key, dtype, offset in [("x", 7, 0), ("y", 7, 4), ("z", 7, 8), ("timestamp", 8, 12)]]
    return SimpleNamespace(width=1, height=1, point_step=20, row_step=20, data=struct.pack("<fffd", 5, 0, 0, stamp / 1e9),
                           fields=fields, is_bigendian=False, is_dense=True)


def feed(session, stamp, missing=None, *, wait=True, padding=True):
    # Every 7 ms is approximately 143 Hz; overlap exercises deduplication.
    producer = session.recording
    last = session._clocks.heads.get("localization")
    first = max(stamp - 126_000_000, last.timestamp_ns + 7_000_000) if last else stamp - 126_000_000
    if last and session.cache.query_latest_before("localization", last.timestamp_ns, 1):
        first = last.timestamp_ns + 7_000_000
    if padding:
        for ns in range(first, stamp + 112_000_000, 7_000_000):
            session.accept_frame("localization", pose(session, ns))
    session.accept_frame("iccp_status", VehicleStatusFrame(meta(session, "iccp_status", stamp), 1.0))
    for key in producer.sources:
        if key in {missing, producer.main_source}:
            continue
        timestamp = stamp + (10_000_000 if session.app_config.topics[key].role == "pointcloud" else 0)
        frame_meta = meta(session, key, timestamp)
        if frame_meta.role == "pointcloud":
            frame = PointCloudFrame(frame_meta, None, raw_msg_ref=cloud(timestamp))
        else:
            frame = ImageFrame(frame_meta, np.full((9, 16, 3), 125, dtype=np.uint8), "bgr8", 16, 9)
        session.accept_frame(key, frame)
    root = producer.main_source
    if root != missing:
        session.accept_frame(root, ImageFrame(meta(session, root, stamp), np.zeros((4, 5, 3), np.uint8), "bgr8", 5, 4))
    if wait and root != missing:
        target = session._next_sequence
        wait_until(lambda: session._next_commit >= target, timeout=2)


def segments(session):
    path = session.recording.root / "recordings.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def verify_segment(session, row):
    folder = session.recording.root / row["token"]
    index = [json.loads(line) for line in (folder / "index.jsonl").read_text().splitlines()]
    times = [int(item["reference_timestamp_ns"]) for item in index]
    assert len(times) == row["saved"]
    assert row["duration_sec"] == (times[-1] - times[0]) / 1e9
    assert np.diff(times).tolist() == [PERIOD_NS] * (len(times) - 1)
    previous = {}
    for i, item in enumerate(index):
        group = json.loads((folder / item["filename"]).read_text())
        assert group["frame_index"] == i
        assert set(group["observations"]) == set(session.recording.sources)
        for key, sensor in group["observations"].items():
            assert (folder / item["filename"]).parent.joinpath(sensor["filename"]).is_file()
            stamp = int(sensor["timestamp_ns"])
            assert stamp > previous.get(key, 0)
            previous[key] = stamp
            if key != session.pipeline.main_source:
                assert sensor["reference_key"] in group["observations"]
    with (folder / "odom.csv").open() as stream:
        poses = [int(item["timestamp_ns"]) for item in csv.DictReader(stream)]
    assert len(poses) == row["poses"]
    assert poses[0] < times[0] < times[-1] + 1 < poses[-1]
    assert np.diff(poses).tolist() == [7_000_000] * (len(poses) - 1)


@pytest.mark.parametrize("collection", [False, "x2_v2"], indirect=True, ids=["x2", "x2_v2"])
def test_saved_groups_export_and_preview(collection, tmp_path):
    session, _ = collection
    session.pipeline.continuity.target_sec = 0.3
    session.start()
    try:
        for index in range(4):
            feed(session, EPOCH + index * PERIOD_NS)
    finally:
        session.stop()
    [row] = segments(session)
    verify_segment(session, row)
    timings = json.loads((session.session_root / "session_summary.json").read_text())["metrics"]["performance"]["timings"]
    assert {"index_commit", "frame_json_write", "frame_directory_publish", "index_append"} <= set(timings)
    manifest = json.loads((session.recording.root / "manifest.json").read_text())
    top_key = "top_lidar_scope" if session.pipeline.name == "x2_v2" else "top_lidar"
    top_topic = "/tanway/scope" if top_key == "top_lidar_scope" else "/rslidar_points"
    assert manifest["pipeline"] == session.pipeline.name
    assert manifest["sensors"][top_key] == {"topic": top_topic, "sensor_name": "top_lidar"}
    assert len(manifest["recording"]["cameras"]) == len(manifest["recording"]["lidars"]) == 5
    assert len(list(session.recording.root.rglob("top_lidar.npz"))) == 4
    result = export_dataset(session.session_root, tmp_path / "delivery")
    assert result["saved"] == 4 and not result["skipped"]
    assert result["source_mode"] == "session"
    from data_collect_dag.calibration import read_extrinsics
    snapshot_payload = json.loads((session.recording.root / "calibration.json").read_text())
    for group in ("images", "pointclouds"):
        for topic, params in snapshot_payload[group].items():
            read_extrinsics(params, topic)
    expected = {
        "recording": {"token", "sensor_tokens"},
        "scene": {"token", "recording_token", "start_frame_index", "end_frame_index"},
        "sensor": {"token", "channel", "modality"},
        "calibrated_sensor": {"token", "sensor_token", "translation", "rotation", "camera_intrinsic",
                              "camera_model", "camera_distortion"},
        "sample": {"token", "recording_token", "frame_index"},
        "ego_pose": {"token", "recording_token", "timestamp_ns", "translation", "rotation", "pose_segment"},
    }
    for table, fields in expected.items():
        rows = json.loads((tmp_path / "delivery" / (table + ".json")).read_text())
        assert rows and all(set(record) == fields for record in rows)
    rows = json.loads((tmp_path / "delivery/sample_data.json").read_text())
    fields = {"token", "sample_token", "sensor_token", "timestamp_ns", "valid", "ego_pose_token", "filename",
              "calibrated_sensor_token", "alignment_status"}
    for record in rows:
        assert set(record) == fields
        assert isinstance(record["timestamp_ns"], str) and record["valid"] is True
        if record["filename"].endswith(".jpg"):
            assert record["calibrated_sensor_token"] and record["alignment_status"] == "unknown"
        else:
            assert record["filename"].startswith("samples/LIDAR_FUSED/")
            assert record["calibrated_sensor_token"] is None and record["alignment_status"] is None
    calibrations = json.loads((tmp_path / "delivery/calibrated_sensor.json").read_text())
    assert all(record["camera_model"] == "fisheye" for record in calibrations)
    assert not result["invalid_observations"] and result["partial_samples"] == 0
    assert result["scenes"][0]["samples"] == result["scenes"][0]["complete_samples"] == 4
    assert result["scenes"][0]["max_gap_ms"] == 100
    assert set(result) == {"camera_profile", "pointcloud_processing", "pointcloud_frame", "lidar_calibration_map",
                           "lidar_calibration_source", "lidar_calibration_path", "lidar_calibration_sha256",
                           "source_mode", "meets_target_only", "selected_recordings", "candidates", "saved",
                           "skipped", "excluded_recordings", "invalid_observations", "partial_samples", "scenes"}
    [recording] = segments(session)
    single = export_dataset(
        session.recording.root / recording["token"], tmp_path / "single_delivery", dry_run=True
    )
    assert single["source_mode"] == "recording"
    assert single["selected_recordings"] == [recording["token"]]
    assert single["saved"] == 4 and not single["skipped"]
    with pytest.raises(ValueError, match="outside raw_recordings"):
        export_dataset(
            session.recording.root / recording["token"],
            session.recording.root / recording["token"] / "nested_delivery",
            dry_run=True,
        )
    assert generate_preview(tmp_path / "delivery").is_file()
    renamed = tmp_path / "renamed_delivery"
    renamed_report = export_dataset(tmp_path / "delivery", renamed, mode="nus",
                                    camera_map={"front_camera": "FRONT"}, lidar_name="FUSED")
    assert renamed_report["saved"] == result["saved"]
    assert (renamed / "samples/FRONT").is_dir() and (renamed / "samples/FUSED").is_dir()
    assert generate_preview(renamed, workers=1).is_file()

    # Override only lidar extrinsics, including the motion-compensated path.
    snapshot = session.recording.root / "calibration.json"
    original_bytes = snapshot.read_bytes()
    clouds = json.loads(original_bytes)["pointclouds"]
    for entry in clouds.values():
        entry["sensor2base"][0][3] += 2.0
    external = tmp_path / "cali.json"
    external.write_text(json.dumps({"images": {}, "pointclouds": {
        topic: {"sensor2base": entry["sensor2base"]} for topic, entry in clouds.items()
    }}))
    corrected = tmp_path / "corrected"
    recalibrated = export_dataset(session.session_root, corrected, lidar_calibration=external)
    assert recalibrated["pointcloud_processing"] == "motion_compensated"
    assert recalibrated["saved"] == result["saved"] and not recalibrated["skipped"]
    assert snapshot.read_bytes() == original_bytes
    baseline = tmp_path / "delivery"
    for name in ("calibrated_sensor.json", "ego_pose.json", "sample.json", "sample_data.json"):
        assert (corrected / name).read_bytes() == (baseline / name).read_bytes()
    pcds = list(baseline.rglob("*.pcd"))
    assert len(pcds) == 4
    for path in pcds:
        original = np.frombuffer(path.read_bytes().split(b"DATA binary\n", 1)[1],
                                 dtype="<f4").reshape(-1, 3)
        updated = np.frombuffer((corrected / path.relative_to(baseline)).read_bytes().split(b"DATA binary\n", 1)[1],
                                dtype="<f4").reshape(-1, 3)
        np.testing.assert_allclose(updated, original + [2, 0, 0], atol=1e-5, rtol=0)


@pytest.mark.parametrize("collection", [False, True], indirect=True)
def test_two_long_recordings_with_blocked_media_and_out_of_order_work(collection, monkeypatch):
    session, _ = collection
    config = session.pipeline.continuity
    config.save_queue_size = 101
    session.start()
    permit = threading.Event()
    later_job_started = threading.Event()
    original = session.recording._media.write
    delay_key = session.pipeline.main_source
    starts = [EPOCH, EPOCH + 14_000_000_000]
    first_stamp = set(starts)

    def delay_first(directory, key, frame):
        stamp = frame.meta.source_timestamp_ns
        if key == delay_key and stamp in first_stamp:
            if not permit.wait(10):
                raise TimeoutError("test media gate")
        elif key == delay_key:
            later_job_started.set()
        return original(directory, key, frame)

    monkeypatch.setattr(session.recording._media, "write", delay_first)
    try:
        for start in starts:
            permit.clear()
            later_job_started.clear()
            for i in range(102):
                feed(session, start + i * PERIOD_NS)
            assert later_job_started.wait(2)
            assert session.recording.draining
            assert session.metrics.metrics.samples_saved in (0, 101)
            assert session.metrics.report()["performance"]["queues"]["save_groups"]["peak"] == 101
            permit.set()
            wait_until(lambda: not session.recording.draining, timeout=5)
    finally:
        permit.set()
        session.stop()
    rows = segments(session)
    assert len(rows) == 2
    for row in rows:
        assert row["meets_target"] and row["end_reason"] == "save_queue_full"
        assert row["duration_sec"] == 10
        verify_segment(session, row)


def test_missing_parent_and_main_gap_make_distinct_segments(collection):
    session, _ = collection
    session.start()
    try:
        feed(session, EPOCH)
        feed(session, EPOCH + PERIOD_NS, missing="top_lidar")
        feed(session, EPOCH + 2 * PERIOD_NS)
        feed(session, EPOCH + 4 * PERIOD_NS)
        session.pause()
        session.resume()
        feed(session, EPOCH + 7 * PERIOD_NS)
    finally:
        session.stop()
    rows = segments(session)
    assert [row["saved"] for row in rows] == [1, 1, 1, 1]
    assert [row["end_reason"] for row in rows] == [
        "sync_top_lidar_not_matched", "main_timestamp_gap", "manual_pause", "external_stop",
    ]
    assert not any(row["meets_target"] for row in rows)
    counts = session.metrics.report()["performance"]["counts"]
    assert counts["sync_miss/top_lidar/stream_behind"] == 1
    assert not any("sync_miss/front_left_lidar" in key for key in counts)


def test_failed_write_never_publishes_incomplete_group(collection, monkeypatch):
    session, commands = collection
    session.start()
    original = session.recording._media.write

    def fail(directory, key, frame):
        if key == "top_lidar":
            raise OSError("simulated disk failure")
        return original(directory, key, frame)

    monkeypatch.setattr(session.recording._media, "write", fail)
    feed(session, EPOCH)
    assert commands.get(timeout=2).reason == "save_failed"
    with pytest.raises(RuntimeError, match="simulated disk failure"):
        session.stop()
    [row] = segments(session)
    assert not row["closed"] and row["saved"] == 0
    assert session.metrics.metrics.samples_saved == 0
    assert not list(session.recording.root.glob("*/frames/*"))


def test_stop_is_bounded_if_a_media_worker_stalls(collection, monkeypatch):
    session, _ = collection
    session.runtime.stop_timeout_sec = 0.25
    session.start()
    permit = threading.Event()
    entered = threading.Event()
    original = session.recording._media.write

    def stall(*args):
        entered.set()
        permit.wait(5)
        return original(*args)

    monkeypatch.setattr(session.recording._media, "write", stall)
    try:
        feed(session, EPOCH)
        assert entered.wait(2)
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="did not drain"):
            session.stop()
        assert time.monotonic() - started < 1
        assert session.metrics.metrics.samples_saved == 0
    finally:
        permit.set()
        session.recording._writer.join(2)
    assert not session.recording._writer.is_alive()


def test_timestamp_reset_does_not_reuse_previous_epoch_media(collection):
    session, _ = collection
    session.start()
    try:
        feed(session, EPOCH + 10 * PERIOD_NS)
        session.accept_frame("localization", pose(session, EPOCH - 140_000_000))
        feed(session, EPOCH)
        feed(session, EPOCH + PERIOD_NS)
    finally:
        session.stop()
    rows = segments(session)
    assert [row["end_reason"] for row in rows] == ["timestamp_reset", "external_stop"]
    assert [row["saved"] for row in rows] == [1, 2]
    for row in rows:
        verify_segment(session, row)


def test_continuous_pipeline_runs_extra_dag_nodes_before_submission(collection):
    from data_collect_dag.models import NodeConfig
    from PIL import Image

    pytest.importorskip("cv2")
    session, _ = collection
    graph = session.pipeline
    key = "front_camera"
    before = "sync_" + key
    graph.nodes_by_id["undistort"] = NodeConfig(
        "undistort", "image_undistort", {"image": key}, {"image": "corrected"}, {"source": key},
    )
    graph.successors[before] = ["undistort"]
    graph.predecessors["undistort"] = [before]
    graph.successors["undistort"] = ["save"]
    graph.predecessors["save"] = ["undistort" if node == before else node for node in graph.predecessors["save"]]
    graph.nodes_by_id["save"].inputs[key] = "corrected"

    captured = []
    session.start()
    try:
        original = session._nodes["undistort"].run

        def record_result(sample):
            result = original(sample)
            captured.append(sample.get("corrected").image_bgr)
            return result

        session._nodes["undistort"].run = record_result
        feed(session, EPOCH)
    finally:
        session.stop()
    [pixels] = captured
    [image] = session.recording.root.glob("*/frames/*/images/front_camera.jpg")
    with Image.open(image) as jpeg:
        assert jpeg.size == pixels.shape[:2][::-1]


@pytest.mark.parametrize("collection", [True], indirect=True)
def test_recording_gate_normal_input_stays_in_one_recording(collection):
    session, _ = collection
    session.start()
    try:
        for i in range(107):
            feed(session, EPOCH + i * PERIOD_NS)
        assert session.metrics.report()["performance"]["counts"]["recording_gate_opened"] == 1
    finally:
        session.stop()
    [row] = segments(session)
    assert row["saved"] == 107 and row["meets_target"]
    assert row["end_reason"] == "external_stop"
    verify_segment(session, row)


@pytest.mark.parametrize("collection", [True], indirect=True)
def test_recording_gate_resumes_immediately_after_drain(collection):
    session, _ = collection
    session.start()
    try:
        feed(session, EPOCH)
        assert session.recording.gate_open
        feed(session, EPOCH + PERIOD_NS, missing="top_lidar")
        wait_until(lambda: not session.recording.draining, timeout=3)
        start = EPOCH + 20 * PERIOD_NS
        sequence = session._next_sequence
        feed(session, start)
        assert session._next_sequence == sequence + 1
        assert session.recording.gate_open
    finally:
        session.stop()
    assert [row["saved"] for row in segments(session)] == [1, 1]


@pytest.mark.parametrize("collection", [True], indirect=True)
def test_recording_gate_splits_on_pose_gap_without_rewarming(collection):
    session, _ = collection
    session.start()
    try:
        for index in range(6):
            feed(session, EPOCH + index * PERIOD_NS)
        assert session.recording.gate_open

        generation = session.cache.generation
        last_pose_ns = session._clocks.heads["localization"].timestamp_ns
        bad_stamp = EPOCH + 6 * PERIOD_NS
        # Leave a 200 ms source-time hole inside this group's required pose span.
        session.accept_frame("localization", pose(session, last_pose_ns + 200_000_000))
        feed(session, bad_stamp, padding=False)

        assert session.cache.generation == generation
        assert session.recording.gate_open and not session.recording.draining
        assert session.recording._current is None
        assert session._next_commit == session._next_sequence

        # The next complete group starts a new Recording directly.
        feed(session, EPOCH + 9 * PERIOD_NS)
        assert session.cache.generation == generation
        assert session.recording.gate_open and not session.recording.draining
    finally:
        session.stop()

    rows = segments(session)
    assert [row["end_reason"] for row in rows] == ["pose_gap", "external_stop"]
    assert [row["saved"] for row in rows] == [6, 1]
    counts = session.metrics.report()["performance"]["counts"]
    assert counts["recording_gate_opened"] == 1
    assert counts.get("recording_gate_closed", 0) == 0
    assert counts.get("dag_results_discarded", 0) == 0
    assert session.metrics.metrics.drop_reasons.get("admission_paused", 0) == 0
    assert session.metrics.metrics.skip_reasons["pose_gap"] == 1


def test_export_includes_short_recording_unless_target_filter(collection, tmp_path):
    session, _ = collection
    session.pipeline.continuity.target_sec = 0.2
    session.start()
    try:
        for i in range(3):
            feed(session, EPOCH + i * PERIOD_NS)
        session.pause()
        session.resume()
        feed(session, EPOCH + 10 * PERIOD_NS)
    finally:
        session.stop()
    rows = segments(session)
    assert [row["meets_target"] for row in rows] == [True, False]
    report = export_dataset(session.session_root, tmp_path / "delivery", dry_run=True)
    assert report["source_mode"] == "session"
    assert set(report["selected_recordings"]) == {row["token"] for row in rows}
    assert report["candidates"] == 4
    assert not report["excluded_recordings"]

    target_only = export_dataset(
        session.session_root, tmp_path / "target_only", dry_run=True, meets_target_only=True
    )
    assert target_only["saved"] == 3
    assert [row["recording_token"] for row in target_only["excluded_recordings"]] == [rows[1]["token"]]


def test_old_camera_snapshot_rejected_before_export_output(collection, tmp_path):
    session, _ = collection
    session.start()
    try:
        feed(session, EPOCH)
    finally:
        session.stop()
    snapshot = session.recording.root / "calibration.json"
    payload = json.loads(snapshot.read_text())
    camera = next(iter(payload["images"].values()))
    camera["base2camera"] = camera.pop("base2sensor")
    snapshot.write_text(json.dumps(payload))
    output = tmp_path / "delivery"
    with pytest.raises(ValueError, match="base2camera is no longer supported"):
        export_dataset(session.session_root, output)
    assert not output.exists() and not output.with_suffix(".partial").exists()
    assert not output.with_suffix(".report.json").exists()


def test_missing_camera_fails_session_setup_with_summary(collection):
    session, _ = collection
    session.calibration["images"].clear()
    with pytest.raises(ValueError, match="missing camera calibration"):
        session.start()
    summary = json.loads((session.session_root / "session_summary.json").read_text())
    assert summary["end_reason"] == "setup_failed"
    assert not (session.session_root / "raw_recordings").exists()


def test_export_keeps_independent_observations_and_splits_scene(collection, tmp_path):
    session, _ = collection
    session.start()
    try:
        for index in range(6):
            feed(session, EPOCH + index * PERIOD_NS)
    finally:
        session.stop()
    [recording] = segments(session)
    folder = session.recording.root / recording["token"]
    entries = [json.loads(line) for line in (folder / "index.jsonl").read_text().splitlines()]
    paths = [folder / item["filename"] for item in entries]
    groups = [json.loads(path.read_text()) for path in paths]
    cameras = [key for key in session.recording.sources if session.app_config.topics[key].role == "image"]
    camera = cameras[0]
    lidar = next(key for key in session.recording.sources if session.app_config.topics[key].role == "pointcloud")
    (paths[0].parent / groups[0]["observations"][camera]["filename"]).unlink()
    (paths[1].parent / groups[1]["observations"][lidar]["filename"]).unlink()
    for row in groups[2]["observations"].values():
        (paths[2].parent / row["filename"]).unlink()
    groups[3]["observations"].pop(camera)
    paths[3].write_text(json.dumps(groups[3]))
    # An image with its own unavailable pose is invalid, not the whole frame.
    groups[4]["observations"][camera]["timestamp_ns"] = str(EPOCH + 99_000_000_000)
    paths[4].write_text(json.dumps(groups[4]))

    output = tmp_path / "delivery_partial"
    dry = export_dataset(session.session_root, output, dry_run=True)
    assert not output.exists() and not output.with_suffix(".report.json").exists()
    report = export_dataset(session.session_root, output)
    assert dry == report
    assert report["candidates"] == 6 and report["saved"] == 5 and report["partial_samples"] == 4
    assert [item["frame_index"] for item in report["skipped"]] == [2]
    assert [item["frame_index"] for item in report["invalid_observations"]] == [0, 1, 3, 4]
    assert [(item["start_frame_index"], item["end_frame_index"], item["complete_samples"])
            for item in report["scenes"]] == [(0, 2, 0), (3, 6, 1)]
    assert [item["duration_sec"] for item in report["scenes"]] == [0.1, 0.2]

    def read(name):
        return json.loads((output / (name + ".json")).read_text())
    samples = {row["token"]: row["frame_index"] for row in read("sample")}
    sensors = {row["token"]: row for row in read("sensor")}
    poses = {row["token"]: row for row in read("ego_pose")}
    calibrations = {row["token"]: row for row in read("calibrated_sensor")}
    rows = read("sample_data")
    assert sorted(samples.values()) == [0, 1, 3, 4, 5]
    assert len(rows) == len(samples)*6
    assert len({(row["sample_token"], row["sensor_token"]) for row in rows}) == len(rows)
    assert [(row["start_frame_index"], row["end_frame_index"]) for row in read("scene")] == [(0, 2), (3, 6)]
    assert len(read("recording")) == 1
    for row in rows:
        if row["ego_pose_token"] is not None:
            pose = poses[row["ego_pose_token"]]
            assert pose["timestamp_ns"] == row["timestamp_ns"]
            assert pose["recording_token"] == recording["token"]
        if row["calibrated_sensor_token"] is not None:
            assert calibrations[row["calibrated_sensor_token"]]["sensor_token"] == row["sensor_token"]
        if row["filename"] is not None:
            assert (output / row["filename"]).is_file()
        if row["valid"]:
            assert row["timestamp_ns"] and row["filename"] and row["ego_pose_token"]
    invalid = {samples[row["sample_token"]]: row for row in rows if not row["valid"]}
    assert set(invalid) == {0, 1, 3, 4}
    assert invalid[0]["filename"] is None and invalid[0]["ego_pose_token"]
    assert invalid[0]["calibrated_sensor_token"] and invalid[0]["timestamp_ns"]
    assert sensors[invalid[1]["sensor_token"]]["modality"] == "lidar_fusion"
    assert invalid[1]["filename"] is None and invalid[1]["calibrated_sensor_token"] is None
    assert invalid[1]["ego_pose_token"] and invalid[1]["alignment_status"] is None
    assert invalid[3]["timestamp_ns"] is invalid[3]["ego_pose_token"] is invalid[3]["filename"] is None
    assert invalid[3]["calibrated_sensor_token"] is None
    assert invalid[4]["ego_pose_token"] is None and invalid[4]["filename"]
    assert invalid[4]["timestamp_ns"] and invalid[4]["calibrated_sensor_token"]
    assert len(list(output.rglob("*.pcd"))) == 4
    assert generate_preview(output).is_file()


def test_export_omits_recording_when_no_sample_is_usable(collection, tmp_path):
    session, _ = collection
    session.start()
    try:
        feed(session, EPOCH)
    finally:
        session.stop()
    [recording] = segments(session)
    folder = session.recording.root / recording["token"]
    (folder / "odom.csv").unlink()
    output = tmp_path / "empty_delivery"
    report = export_dataset(session.session_root, output)
    assert report["saved"] == 0 and report["candidates"] == len(report["skipped"]) == 1
    assert report["scenes"] == [] and report["invalid_observations"] == []
    assert report["excluded_recordings"] == [
        {"recording_token": recording["token"], "reason": "no_valid_samples"}]
    from data_collect_dag.nuscenes_export import TABLES
    assert all(json.loads((output / (name + ".json")).read_text()) == [] for name in TABLES)


@pytest.mark.parametrize("collection", [True], indirect=True)
def test_first_main_frame_waits_for_late_inputs_without_warmup(collection):
    session, _ = collection
    # A legacy warmup value must not prevent the first sample from entering DAG.
    session.pipeline.nodes_by_id["recording_gate"].config["warmup_ms"] = 600000
    session.start()
    try:
        frame = ImageFrame(meta(session, session.pipeline.main_source, EPOCH),
                           np.zeros((2, 2, 3), np.uint8), "bgr8", 2, 2)
        session.accept_frame(session.pipeline.main_source, frame)
        wait_until(lambda: session.metrics.metrics.samples_started == 1, timeout=.3)
        time.sleep(.8)
        feed(session, EPOCH, missing=session.pipeline.main_source)
        wait_until(lambda: session._next_commit == 1, timeout=1)
    finally:
        session.stop()
    assert session.metrics.metrics.samples_saved == 1
    assert segments(session)[0]["saved"] == 1
