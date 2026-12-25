"""Real Humble DDS and CLI integration in an isolated local domain."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import time

import pytest

from tests.helpers import minimal_config, write_config as write_payload, process_alive, wait_until, terminate_process

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.environ.get("DCD_TEST_REAL_ROS") != "1",
                               reason="set DCD_TEST_REAL_ROS=1 with Humble sourced")


@pytest.fixture
def ros_env(monkeypatch, tmp_path):
    assert os.environ.get("ROS_DISTRO") == "humble"
    monkeypatch.setenv("ROS_LOCALHOST_ONLY", "1")
    monkeypatch.setenv("RMW_IMPLEMENTATION", "rmw_cyclonedds_cpp")
    monkeypatch.setenv("CYCLONEDDS_URI", (
        "<CycloneDDS><Domain><General><AllowMulticast>false</AllowMulticast>"
        "<MaxMessageSize>1400B</MaxMessageSize><FragmentSize>1024B</FragmentSize></General>"
        '<Discovery><ParticipantIndex>auto</ParticipantIndex><Peers><Peer Address="127.0.0.1"/></Peers>'
        "</Discovery></Domain></CycloneDDS>"
    ))
    monkeypatch.setenv("ROS_DOMAIN_ID", str(random.randrange(20, 100)))
    monkeypatch.setenv("ROS_LOG_DIR", str(tmp_path / "ros_logs"))
    monkeypatch.delenv("ROS_NAMESPACE", raising=False)
    return dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]))


def cli(env, *args):
    return subprocess.run([sys.executable, "-m", "data_collect_dag", *args], env=env,
                          capture_output=True, text=True, timeout=10)


def wait_status(env, state, pipeline=None, error=None):
    deadline = time.monotonic() + 10
    while True:
        result = cli(env, "status", "--timeout", "2")
        fields = status_fields(result.stdout)
        if result.returncode == 0 and fields.get("State") == state:
            if (pipeline is None or fields.get("Pipeline") == pipeline) and (error is None or error in result.stdout):
                return result.stdout
        assert time.monotonic() < deadline, result.stdout + result.stderr
        time.sleep(0.05)


def status_fields(text):
    return {label: value.strip() for label, _, value in (line.partition(":") for line in text.splitlines())}


def write_config(tmp_path, name):
    raw = minimal_config(tmp_path)
    raw["ros"].update({"node_name": name, "control": {
        "control_topic": "/data_collect/control", "status_topic": "/data_collect/status",
    }})
    raw["pipelines"]["fps"] = raw["pipelines"]["init"]
    return write_payload(tmp_path, raw)


def wait_process_exit(process, pid):
    wait_until(lambda: not process_alive(pid), 10, f"collector PID {pid} did not exit")
    assert process.wait(timeout=5) == 0


def terminate_collector(process, pid):
    try:
        terminate_process(pid)
    finally:
        process.wait(timeout=5)


@contextmanager
def collector(env, config, background, log, pipeline="init"):
    args = ["run", "launch", "--config", str(config), "--pipeline", pipeline] + (["--background"] if background else [])
    process = subprocess.Popen([sys.executable, "-m", "data_collect_dag", *args], env=env,
                               stdout=log, stderr=log, start_new_session=True)
    pid = process.pid
    try:
        if background:
            assert process.wait(timeout=10) == 0
            pid = int(re.search(r"PID=(\d+)", Path(log.name).read_text()).group(1))
        yield process, pid
    finally:
        terminate_collector(process, pid)


@pytest.mark.parametrize("background", [False, True])
def test_real_ros_cli_lifecycle(tmp_path, ros_env, background):
    from data_collect_dag.instance_guard import InstanceGuard
    from data_collect_dag.ros_env import ros_node
    from rclpy.executors import SingleThreadedExecutor
    from std_srvs.srv import Trigger

    name = "/vehicle/dcd_test"
    config = write_config(tmp_path, name)
    import yaml
    raw = yaml.safe_load(config.read_text())
    raw["ros"]["control"]["status_service"] = "/data_collect/status_snapshot"
    config = write_payload(tmp_path, raw)
    with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, background, log) as (process, pid):
        initial = status_fields(wait_status(ros_env, "RUNNING", "init"))
        from data_collect_dag import __version__
        assert initial["Version"] == __version__
        assert initial["Config"] == str(config.resolve())
        assert initial["Calibration"] == str(tmp_path / "calibration.json")
        assert initial["Output Root"] == str(tmp_path / "output")
        initial_root = tmp_path / "output" / initial["Session"]
        assert initial["Session Dir"] == str(initial_root) and initial_root.is_dir()
        with ros_node("dcd_test_observer") as node:
            wait_until(lambda: any(f"{namespace.rstrip('/')}/{base}" == name for base, namespace in node.get_node_names_and_namespaces()))
            service = node.create_client(Trigger, "/data_collect/status_snapshot")
            assert service.wait_for_service(timeout_sec=2)
            future = service.call_async(Trigger.Request())
            executor = SingleThreadedExecutor(context=node.context)
            executor.add_node(node)
            try:
                executor.spin_until_future_complete(future, timeout_sec=2)
                snapshot = json.loads(future.result().message)
                assert snapshot["tool_state"] == "RUNNING"
                assert snapshot["config_path"] == initial["Config"]
                assert snapshot["calibration_path"] == initial["Calibration"]
                assert snapshot["output_root_dir"] == initial["Output Root"]
                assert snapshot["current_session_root"] == initial["Session Dir"]
            finally:
                executor.shutdown(timeout_sec=1)
        assert cli(ros_env, "run", "start", "fps").returncode == 0
        second = status_fields(wait_status(ros_env, "RUNNING", "fps"))
        assert second["Recent Dir"] == str(initial_root)
        assert second["Recent Session"] == initial["Session"] and second["Recent Pipeline"] == "init"
        assert second["Recent State"] == "STOPPED"
        assert second["Session Dir"] != initial["Session Dir"]
        assert cli(ros_env, "run", "pause").returncode == 0
        paused = status_fields(wait_status(ros_env, "PAUSED", "fps"))
        assert paused["Session Dir"] == second["Session Dir"]
        assert cli(ros_env, "run", "resume").returncode == 0
        resumed = status_fields(wait_status(ros_env, "RUNNING", "fps"))
        assert resumed["Session Dir"] == second["Session Dir"]
        assert cli(ros_env, "run", "start", "missing").returncode == 0
        invalid = status_fields(wait_status(ros_env, "RUNNING", "fps", "unknown pipeline: missing"))
        assert invalid["Session Dir"] == second["Session Dir"] and invalid["Recent Dir"] == str(initial_root)
        assert cli(ros_env, "run", "stop").returncode == 0
        idle = status_fields(wait_status(ros_env, "IDLE"))
        assert idle["Session Dir"] == idle["Pipeline"] == idle["Session"] == "N/A"
        assert idle["Recent Dir"] == second["Session Dir"] and idle["Recent Session"] == second["Session"]
        assert idle["Recent Pipeline"] == "fps" and idle["Recent State"] == "STOPPED"
        assert idle["Config"] == initial["Config"] and idle["Output Root"] == initial["Output Root"]
        duplicate = cli(ros_env, "run", "launch", "--config", str(config))
        assert duplicate.returncode == 1 and "already running" in duplicate.stderr
        missing = cli(ros_env, "run", "pause", "--control-topic", "/absent/control", "--timeout", "0.2")
        assert missing.returncode == 1 and "no collection control subscriber" in missing.stderr
        result = cli(ros_env, "shutdown")
        assert result.returncode == 0, result.stderr
        wait_process_exit(process, pid)
        with InstanceGuard(name):
            pass
        assert len(list((tmp_path / "output").glob("*/saved_samples.json"))) == 2


def test_signal_cancels_startup_wait(tmp_path, ros_env):
    raw = minimal_config(tmp_path)
    raw["ros"]["control"] = {"status_topic": "/data_collect/status"}
    raw["pipelines"]["init"].update(topics=["camera"], time_delay_ms=600000)
    config = write_payload(tmp_path, raw)
    with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, False, log) as (process, pid):
        wait_status(ros_env, "IDLE")
        wait_until(lambda: any((tmp_path / "output").glob("*/debug.log")))
        os.kill(pid, signal.SIGTERM)
        wait_process_exit(process, pid)
        assert not list((tmp_path / "output").glob("*/saved_samples.json"))
        summary, = (tmp_path / "output").glob("*/session_summary.json")
        assert json.loads(summary.read_text())["end_reason"] == "signal_15"


def test_qos_precheck_reports_incompatible_publisher(tmp_path, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image

    raw = minimal_config(tmp_path)
    raw["ros"]["control"] = {"status_topic": "/data_collect/status"}
    raw["ros"]["topics"]["camera"]["qos"] = {"reliability": "reliable"}
    raw["pipelines"]["init"].update(topics=["camera"], time_delay_ms=1500)
    config = write_payload(tmp_path, raw)
    with ros_node("dcd_test_camera") as node:
        node.create_publisher(Image, "/camera", qos_profile(1, "best_effort", "volatile"))
        with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, False, log):
            wait_status(ros_env, "IDLE", error="incompatible QoS")


def test_live_timing_reports_source_gaps_in_callback_order(tmp_path, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image

    config = write_payload(tmp_path, minimal_config(tmp_path))
    report_path = tmp_path / "live.json"
    with ros_node("dcd_timing_publisher") as node:
        publisher = node.create_publisher(Image, "/camera", qos_profile(10, "reliable", "volatile"))
        command = [sys.executable, "-m", "data_collect_dag", "tools", "ros", "timing",
                   "--config", str(config), "--topic", "/camera", "--duration", "2",
                   "--gap-ms", "30", "60", "100", "--json", str(report_path)]
        child = subprocess.Popen(command, env=ros_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            wait_until(lambda: publisher.get_subscription_count() > 0, timeout=6)
            for offset_ms in (0, 7, 14, 45, 106, 207, None):
                message = Image()
                if offset_ms is not None:
                    message.header.stamp.sec = 1_700_000_000
                    message.header.stamp.nanosec = offset_ms * 1_000_000
                publisher.publish(message)
                time.sleep(.025)
            output, _ = child.communicate(timeout=6)
            assert child.returncode == 3, output
        finally:
            terminate_process(child.pid)
            child.wait(timeout=3)
    report = json.loads(report_path.read_text())
    stream = report["topics"]["camera"]
    assert report["receive_interval_basis"] == "callback_monotonic_clock"
    assert stream["messages"] == 7 and stream["invalid_source_timestamps"] == 1
    assert [entry["count"] for entry in stream["source_thresholds"]] == [3, 2, 1]
    assert stream["receive_interval_count"] == 6 and stream["source_interval_count"] == 5


def test_live_timing_explains_incompatible_qos(tmp_path, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image

    raw = minimal_config(tmp_path)
    raw["ros"]["topics"]["camera"]["qos"] = {"reliability": "reliable"}
    config = write_payload(tmp_path, raw)
    with ros_node("dcd_incompatible_timing") as node:
        node.create_publisher(Image, "/camera", qos_profile(1, "best_effort", "volatile"))
        result = cli(ros_env, "tools", "ros", "timing", "--config", str(config), "--duration", "1.5")
    assert result.returncode == 3
    assert "incompatible QoS" in result.stdout


def test_record_split_and_read_rosbag(tmp_path, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image, PointCloud2

    raw = minimal_config(tmp_path)
    raw["ros"]["topics"]["cloud"] = {"topic": "/cloud", "msg_type": "sensor_msgs/msg/PointCloud2", "role": "pointcloud"}
    raw["cache"]["defaults_by_role"]["pointcloud"] = {"max_frames": 10, "max_age_sec": 1.0}
    raw["pipelines"]["init"].update(topics=["camera", "cloud"], time_delay_ms=1000)
    config = write_payload(tmp_path, raw)
    bag = tmp_path / "sensor_data"
    with ros_node("dcd_bag_source") as node:
        publisher = node.create_publisher(PointCloud2, "/cloud", qos_profile(3, "best_effort", "volatile"))
        camera = node.create_publisher(Image, "/camera", qos_profile(3, "best_effort", "volatile"))
        child = subprocess.Popen(
            [sys.executable, "-m", "data_collect_dag", "tools", "ros", "record", "--config", str(config),
             "--pipeline", "init", "--output", str(bag), "--split-duration", "1"], env=ros_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            def recording_ready():
                if child.poll() is not None:
                    pytest.fail(child.stdout.read())
                return publisher.get_subscription_count() > 0 and camera.get_subscription_count() > 0

            wait_until(recording_ready, timeout=8)
            end = time.monotonic() + 1.8
            while time.monotonic() < end:
                message = PointCloud2()
                message.header.stamp = node.get_clock().now().to_msg()
                publisher.publish(message)
                camera.publish(Image(header=message.header))
                time.sleep(0.05)
            child.send_signal(signal.SIGINT)
            output, _ = child.communicate(timeout=12)
            assert child.returncode == 0, output
        finally:
            terminate_process(child.pid)
            child.wait(timeout=5)
    assert len(list(bag.glob("*.db3"))) >= 2
    timing_path, sync_path = tmp_path / "timing.json", tmp_path / "sync.json"
    timing = cli(ros_env, "tools", "ros", "timing", "--config", str(config), "--bag", str(bag),
                 "--pipeline", "init", "--compare-clock", "--json", str(timing_path))
    assert timing.returncode == 0, timing.stdout + timing.stderr
    timing_report = json.loads(timing_path.read_text())
    assert timing_report["receive_interval_basis"] == "bag_record_timestamp"
    for stream in timing_report["topics"].values():
        assert stream["messages"] > 10 and stream["receive_minus_source"]["count"] > 10
    sync = cli(ros_env, "tools", "ros", "sync", "--config", str(config), "--bag", str(bag),
               "--main-topic", "camera", "--topic", "/cloud", "--json", str(sync_path))
    assert sync.returncode == 0, sync.stdout + sync.stderr
    assert json.loads(sync_path.read_text())["relations"][0]["absolute_offset_ms"]["max"] == 0
    _replay_bag_at_double_speed(bag, ros_env)


def _replay_bag_at_double_speed(bag, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from rclpy.executors import SingleThreadedExecutor
    from rosbag2_interfaces.srv import GetRate, Resume
    from sensor_msgs.msg import PointCloud2

    with ros_node("dcd_bag_observer") as node:
        received = []
        node.create_subscription(PointCloud2, "/cloud", received.append, qos_profile(10, "best_effort", "volatile"))
        rate = node.create_client(GetRate, "/rosbag2_player/get_rate")
        resume = node.create_client(Resume, "/rosbag2_player/resume")
        executor = SingleThreadedExecutor(context=node.context)
        executor.add_node(node)
        player = subprocess.Popen(["ros2", "bag", "play", str(bag), "--start-paused", "--rate", "2",
                                   "--disable-keyboard-controls"], env=ros_env)
        try:
            assert rate.wait_for_service(timeout_sec=5)
            assert resume.wait_for_service(timeout_sec=5)
            future = rate.call_async(GetRate.Request())
            executor.spin_until_future_complete(future, timeout_sec=3)
            assert future.result().rate == 2
            assert not received
            future = resume.call_async(Resume.Request())
            executor.spin_until_future_complete(future, timeout_sec=3)
            assert future.done()
            deadline = time.monotonic() + 5
            while player.poll() is None and time.monotonic() < deadline:
                executor.spin_once(timeout_sec=0.1)
            assert player.wait(timeout=2) == 0
            assert len(received) > 1
        finally:
            terminate_process(player.pid)
            player.wait(timeout=5)
            executor.shutdown(timeout_sec=1)


def use_standard_demo_messages(raw):
    # CI has stock Humble interfaces, not the vehicle's custom packages.
    topics = raw["ros"]["topics"]
    if "bdstar_nmea" in topics:
        topics["bdstar_nmea"]["msg_type"] = "nmea_msgs/msg/Sentence"
    if "localization" in topics:
        topics["localization"]["msg_type"] = "nav_msgs/msg/Odometry"
    if "iccp_status" in topics:
        topics["iccp_status"].update(msg_type="nav_msgs/msg/Odometry",
                                     speed_field="twist.twist.linear.x", speed_unit="m/s")


def test_raw_demo_collects_and_exports_standard_messages(tmp_path, ros_env):
    import yaml
    from tools.nuscenes.export import export_dataset
    from tools.nuscenes.preview import generate_preview

    raw = yaml.safe_load(Path("demo/cfg.yaml").read_text())
    use_standard_demo_messages(raw)
    raw["output"] = {"root_dir": str(tmp_path / "output")}
    config = write_payload(tmp_path, raw)
    producer = subprocess.Popen([sys.executable, "tools/publish_demo.py", "--config", str(config), "--pipeline", "x2"], env=ros_env)
    try:
        with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, False, log, "x2") as (process, pid):
            wait_status(ros_env, "RUNNING", "x2")
            def has_ten_seconds():
                for index in (tmp_path / "output").glob("*/raw_recordings/*/index.jsonl"):
                    rows = [json.loads(line) for line in index.read_text().splitlines() if line.endswith("}")]
                    if len(rows) >= 101:
                        duration = int(rows[-1]["reference_timestamp_ns"]) - int(rows[0]["reference_timestamp_ns"])
                        if duration >= 10_000_000_000:
                            return True
                return False

            wait_until(has_ten_seconds, timeout=22)
            result = cli(ros_env, "shutdown")
            assert result.returncode == 0, result.stderr
            wait_process_exit(process, pid)
    finally:
        terminate_process(producer.pid)
        producer.wait(timeout=5)
    session, = (tmp_path / "output").iterdir()
    delivery = tmp_path / "delivery"
    assert export_dataset(session, delivery)["saved"] >= 101
    assert generate_preview(delivery).is_file()


def test_reliable_large_input_and_subscription_recovery(ros_env):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from data_collect_dag.models import ControlConfig, TopicConfig, TopicQoS
    from data_collect_dag.ros_adapter import RosAdapter
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image

    topic = TopicConfig("camera", "/camera_large", "sensor_msgs/msg/Image", "image", "camera",
                        TopicQoS(1, "reliable", "volatile"))
    adapter = RosAdapter({"camera": topic}, "dcd_test_large_input", ControlConfig())
    session = SimpleNamespace(recovery_ready=lambda: True, inputs_recovered=Mock(),
                              wants_frame=lambda _: True, accept_frame=Mock())
    adapter.bind_session(session)
    try:
        adapter.start()
        with ros_node("dcd_test_large_camera") as node:
            publisher = node.create_publisher(Image, topic.topic, qos_profile(1, "reliable", "volatile"))
            wait_until(lambda: publisher.get_subscription_count() == 1, timeout=5)
            image = Image(width=1024, height=768, encoding="bgr8", step=3072, data=bytes(1024 * 768 * 3))
            image.header.stamp = node.get_clock().now().to_msg()
            publisher.publish(image)
            wait_until(lambda: session.accept_frame.call_count == 1, timeout=5)
            assert adapter.request_input_recovery(session, ["camera"])
            wait_until(lambda: session.inputs_recovered.called, timeout=5)
            session.inputs_recovered.assert_called_once_with(None)
            wait_until(lambda: publisher.get_subscription_count() == 1, timeout=5)
            image.header.stamp = node.get_clock().now().to_msg()
            publisher.publish(image)
            wait_until(lambda: session.accept_frame.call_count == 2, timeout=5)
    finally:
        adapter.stop()


def test_custom_static_processing_dag_saves_samples(tmp_path, ros_env):
    import yaml

    raw = yaml.safe_load(Path("tests/fixtures/legacy_processing.yaml").read_text())
    use_standard_demo_messages(raw)
    raw["output"] = {"root_dir": str(tmp_path / "output")}
    raw["runtime"]["debug"] = False
    raw["pipelines"]["fps_undist_nomotion"]["time_delay_ms"] = 5000
    config = write_payload(tmp_path, raw)
    producer = subprocess.Popen([sys.executable, "tools/publish_demo.py", "--config", str(config)], env=ros_env)
    try:
        with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, False, log, "fps_undist_nomotion") as (process, pid):
            wait_status(ros_env, "RUNNING", "fps_undist_nomotion")
            wait_until(lambda: any((tmp_path / "output").rglob("*.pcd")), timeout=12)
            result = cli(ros_env, "shutdown")
            assert result.returncode == 0, result.stderr
            wait_process_exit(process, pid)
    finally:
        terminate_process(producer.pid)
        producer.wait(timeout=5)
    report, = (tmp_path / "output").glob("*/session_summary.json")
    assert json.loads(report.read_text())["metrics"]["samples_saved"] > 0


def test_retained_sensor_sample_does_not_satisfy_precheck(tmp_path, ros_env):
    from data_collect_dag.ros_env import qos_profile, ros_node
    from sensor_msgs.msg import Image

    raw = minimal_config(tmp_path)
    raw["ros"]["control"] = {"status_topic": "/data_collect/status"}
    raw["ros"]["topics"]["camera"]["qos"] = {"reliability": "reliable", "durability": "transient_local"}
    raw["pipelines"]["init"].update(topics=["camera"], time_delay_ms=1500)
    config = write_payload(tmp_path, raw)
    with ros_node("dcd_retained_camera") as node:
        publisher = node.create_publisher(Image, "/camera", qos_profile(1, "reliable", "transient_local"))
        image = Image()
        image.header.stamp = node.get_clock().now().to_msg()
        publisher.publish(image)
        with (tmp_path / "collector.log").open("w") as log, collector(ros_env, config, False, log):
            wait_status(ros_env, "IDLE", error="no new message")
