"""Source-time diagnostics and installed CLI contracts without ROS."""

import argparse
import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import pytest

from data_collect_dag.cli import main
from data_collect_dag.config import load_app_config
from data_collect_dag.ros_messages import source_timestamp_ns
from data_collect_dag.ros_observe import Capture, Observation, Stream, append_observation, read_bag, select_topics
from data_collect_dag.ros_tools import _verify_bag, record
from data_collect_dag.sync_report import SyncRule, find_match, pipeline_rules, report_sync
from data_collect_dag.timing_report import report_timing, source_continuity

CONFIG = Path("demo/cfg.yaml").resolve()
MS = 1_000_000
EPOCH = 1_700_000_000_000_000_000


@pytest.mark.parametrize("stamp,multiplier", [
    (1_700_000_000, 10**9), (1_700_000_000_001, 10**6),
    (1_700_000_000_001_001, 10**3), (EPOCH + 1, 1),
])
def test_localization_units_use_acquisition_clock(stamp, multiplier):
    message = SimpleNamespace(timestamp=stamp, car_pose=None)
    assert source_timestamp_ns(message, "localization") == stamp * multiplier


@pytest.mark.parametrize("role", ["image", "pointcloud", "imu", "vehicle_status", "odometry", "nmea", "localization"])
def test_header_stamps_are_shared_by_acquisition_and_diagnostics(role):
    message = SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(sec=12, nanosec=9)))
    assert source_timestamp_ns(message, role) == 12_000_000_009


def test_missing_timestamp_is_retained_in_receive_order():
    topic = load_app_config(CONFIG).topics["localization"]
    stream = Stream(topic)
    append_observation(stream, SimpleNamespace(car_pose=None, timestamp=0), 123, EPOCH)
    assert stream.observations == [Observation(None, 123, EPOCH)]
    assert stream.timestamp_errors == {"localization requires a valid epoch timestamp": 1}


def test_pose_gaps_and_independent_receive_frequency():
    config = load_app_config(CONFIG)
    # 7 ms nominal followed by 31, 61 and 101 ms gaps.
    stamps = [0, 7, 14, 45, 52, 113, 120, 221]
    observations = [Observation(EPOCH + value * MS, index * 8 * MS, EPOCH + (value + 25) * MS)
                    for index, value in enumerate(stamps)]
    capture = Capture({"localization": Stream(config.topics["localization"], observations)}, "live")
    report = report_timing(capture, config.pipelines["x2"], [20, 60, 100], 1000, True)
    row = report["topics"]["localization"]
    assert row["first_source_ns"] == EPOCH and row["last_source_ns"] == EPOCH + 221 * MS
    assert row["receive_hz"] == 125 and row["source_hz"] == pytest.approx(7000 / 221)
    assert row["source_interval_ms"] == pytest.approx(
        {"min": 7, "mean": 221 / 7, "p50": 7, "p95": 101, "p99": 101, "max": 101})
    assert [(entry["threshold_ms"], entry["count"]) for entry in row["source_thresholds"]] == [
        (20, 3), (30, 3), (60, 2), (100, 1)]
    assert all(entry["count"] == 0 for entry in row["receive_thresholds"])
    assert row["receive_minus_source"]["stats_ms"]["mean"] == 25
    assert report["status"] == "attention"


def test_duplicates_reorder_reset_and_invalid_do_not_inflate_source_intervals():
    stamps = [100, 107, 107, 105, 114, None, 400, 12, 19]
    rows = [Observation(stamp, index * 10, 0) for index, stamp in enumerate(stamps)]
    metrics = source_continuity(rows, 200)
    assert [delta for delta, _, _ in metrics.intervals] == [7, 7, 7]
    assert (metrics.duplicates, metrics.reordered, metrics.resets) == (1, 1, 1)


def test_receive_source_offset_requires_explicit_common_timebase():
    topic = load_app_config(CONFIG).topics["localization"]
    rows = [Observation(100, 0, EPOCH), Observation(200, 100, EPOCH + 100)]
    capture = Capture({"localization": Stream(topic, rows)}, "bag")
    assert report_timing(capture, None, [], 1000, False)["topics"]["localization"]["receive_minus_source"] is None
    row = report_timing(capture, None, [], 1000, True)["topics"]["localization"]
    assert row["receive_minus_source"]["count"] == 0 and row["receive_minus_source"]["skipped_incompatible"] == 2


@pytest.mark.parametrize("window, candidate, matched", [
    ((-20, 20), 80, 80), ((-20, 20), 120, 120), ((-20, 20), 121, None),
    ((10, 20), 110, 110), ((10, 20), 109, None), ((-20, -10), 80, 80),
])
def test_inclusive_and_asymmetric_windows(window, candidate, matched):
    rule = SyncRule("manual", "cloud", "camera", None, "nearest", *window, True)
    assert find_match([candidate], 100, rule) == matched


def test_latest_before_and_closest_ties():
    latest = SyncRule("test", "cloud", "camera", None, "latest_before", -20, 0, True)
    nearest = SyncRule("test", "cloud", "camera", None, "nearest", -20, 20, True)
    assert find_match([91, 102], 100, latest) == 91
    assert find_match([90, 110], 100, nearest) == 90


def test_pipeline_sync_uses_selected_parent_and_counts_blocked():
    config = load_app_config(CONFIG)
    rules, unsupported = pipeline_rules(config.pipelines["x2"])
    assert not unsupported and len(rules) == 9
    corner = next(rule for rule in rules if rule.sensor == "front_left_lidar")
    assert corner.parent == ("sync_top_lidar", "top_lidar")
    data = {
        "front_ext_camera": [100, 300, 500], "top_lidar": [140, 540], "front_left_lidar": [158, 580],
    }
    for rule in rules:
        data.setdefault(rule.sensor, [100, 300, 500] if rule.parent is None else [140, 540])
    capture = Capture({
        key: Stream(config.topics[key], [Observation(value * MS, n * MS, 0) for n, value in enumerate(stamps)])
        for key, stamps in data.items()
    }, "bag")
    report = report_sync(capture, "front_ext_camera", rules, unsupported, 1000)
    row = next(row for row in report["relations"] if row["sensor"] == "front_left_lidar")
    assert row["matched"] == row["unmatched"] == row["blocked_by_upstream"] == 1
    assert row["out_of_window_ratio"] == .5
    assert row["signed_offset_ms"]["max"] == 18
    assert report["complete_groups"] == 1 and report["complete_group_ratio"] == pytest.approx(1 / 3)


def test_multisync_graph_and_unsupported_bindings_are_reported():
    config = load_app_config(CONFIG)
    pipeline = config.pipelines["init"]
    rules, unsupported = pipeline_rules(pipeline)
    assert not unsupported and len(rules) == 9
    pipeline.nodes_by_id["sync_corner_lidars"].inputs["reference_frame"] = "unknown_output"
    rules, unsupported = pipeline_rules(pipeline)
    assert all(rule.node != "sync_corner_lidars" for rule in rules)
    assert "unknown_output" in unsupported[0]


@pytest.mark.parametrize("words", [
    ["tools"], ["tools", "ros"], ["tools", "ros", "timing"], ["tools", "ros", "sync"], ["tools", "ros", "record"],
])
def test_help_without_ros(monkeypatch, words):
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    monkeypatch.setattr("sys.argv", ["data_collect_dag", *words, "--help"])
    with pytest.raises(SystemExit, match="0"):
        main()


def test_timing_writes_multitopic_report_even_with_no_data(tmp_path, monkeypatch):
    import data_collect_dag.ros_observe as observe

    def capture(topics, duration, requested):
        return Capture({topic.topic_key: Stream(topic) for topic in topics}, "live", 1.0)

    monkeypatch.setattr(observe, "read_live", capture)
    output = tmp_path / "report.json"
    monkeypatch.setattr("sys.argv", ["dcd", "tools", "ros", "timing", "--config", str(CONFIG),
                                     "--topic", "localization", "/iccp_status", "--json", str(output)])
    assert main() == 3
    report = json.loads(output.read_text())
    assert list(report["topics"]) == ["localization", "iccp_status"]
    assert report["topics"]["localization"]["source_hz"] is None


@pytest.mark.parametrize("name", ["x2", "x2_v2", "x2_v2_lidar_only"])
def test_pipeline_topic_selection_and_record_dry_run(tmp_path, monkeypatch, capsys, name):
    config = load_app_config(CONFIG)
    expected = set(config.pipelines[name].topics)
    assert set(select_topics(config, config.pipelines[name], None)) == expected
    output = tmp_path / "bag"
    monkeypatch.setattr("data_collect_dag.ros_tools.run_child", lambda _: pytest.fail("dry-run started child"))
    assert record(argparse.Namespace(config=CONFIG, pipeline=name, topic=None, output=output,
                                     split_duration=60, dry_run=True)) == 0
    command = shlex.split(capsys.readouterr().out)
    assert command[:5] == ["ros2", "bag", "record", "--storage", "sqlite3"]
    assert set(command[11:]) == {config.topics[key].topic for key in expected}
    assert not output.exists()


def test_bag_preflight_before_loading_ros(tmp_path):
    with pytest.raises(ValueError, match="metadata.yaml"):
        read_bag(tmp_path, [], [])
    with pytest.raises(RuntimeError, match="metadata.yaml"):
        _verify_bag(tmp_path)


def test_record_propagates_failure_and_rejects_existing_output(tmp_path, monkeypatch):
    monkeypatch.setattr("data_collect_dag.ros_env.import_ros_module", lambda _: None)
    monkeypatch.setattr("data_collect_dag.ros_tools.run_child", lambda _: 7)
    output = tmp_path / "bag"
    args = argparse.Namespace(config=CONFIG, pipeline=None, topic=["/localization"], output=output,
                              split_duration=60, dry_run=False)
    assert record(args) == 7
    output.mkdir()
    with pytest.raises(ValueError, match="already exists"):
        record(args)


def test_tool_config_resolves_relative_topic_from_collector_namespace(tmp_path, monkeypatch):
    from data_collect_dag.ros_observe import load_tool_config, topic_key
    from tests.helpers import minimal_config, write_config

    raw = minimal_config(tmp_path)
    raw["ros"]["node_name"] = "collector"
    raw["ros"]["topics"]["camera"]["topic"] = "~/private_image"
    monkeypatch.setenv("ROS_NAMESPACE", "/car")
    config = load_tool_config(write_config(tmp_path, raw))
    assert topic_key(config, "/car/collector/private_image") == "camera"


def test_sigterm_requests_rosbag_interrupt(monkeypatch):
    from contextlib import contextmanager
    import signal
    from unittest.mock import Mock

    from data_collect_dag.ros_tools import run_child

    @contextmanager
    def requested_termination():
        yield [signal.SIGTERM]

    child = Mock()
    child.poll.side_effect = [None, 0]
    child.wait.return_value = 0
    monkeypatch.setattr("data_collect_dag.ros_observe.interruption", requested_termination)
    monkeypatch.setattr("data_collect_dag.ros_tools.subprocess.Popen", Mock(return_value=child))
    assert run_child(["ros2", "bag", "record"]) == 0
    child.send_signal.assert_called_once_with(signal.SIGINT)
    child.wait.assert_called_once_with(timeout=10)
