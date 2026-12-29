"""Offline compatibility contracts for the two native ROS backends."""
import ast
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml

from data_collect_dag.config import ConfigError, load_app_config
from data_collect_dag.config_templates import export_config_templates
from data_collect_dag.ros_env import select_ros_version, validate_runtime
from data_collect_dag.ros_messages import require_positive_stamp_ns


@pytest.mark.parametrize('version', [1, 2])
def test_export_native_template_and_shared_raw_pipeline(tmp_path, version):
    root = export_config_templates(tmp_path / str(version), car_id='SA15', ros_version=version)
    config = load_app_config(root / 'cfg.yaml')
    assert config.ros_version == version
    assert set(config.pipelines) == {"init", "x2", "x2_v2", "x2_v2_lidar_only"}
    assert len(config.topics) == 16
    speed = config.topics['iccp_status']
    assert speed.speed_field == ('Current_Speed' if version == 1 else 'current_speed')
    assert all(('/msg/' in topic.msg_type) == (version == 2) for topic in config.topics.values())
    assert (root / 'calibration/sa15/cali.json').is_file()
    if version == 1:
        from data_collect_dag.ros_adapter import RosAdapter
        from data_collect_dag.ros1_adapter import RosAdapter as Ros1Adapter
        assert isinstance(RosAdapter(config.topics, config.ros_node_name, config.control), Ros1Adapter)


def test_legacy_ros1_transport_and_speed_defaults(tmp_path):
    root = export_config_templates(tmp_path, ros_version=1)
    raw = yaml.safe_load((root / 'cfg.yaml').read_text())
    del raw['ros']['version']
    del raw['ros']['topics']['iccp_status']['speed_field']
    del raw['ros']['topics']['iccp_status']['speed_unit']
    (root / 'cfg.yaml').write_text(yaml.safe_dump(raw))
    config = load_app_config(root / 'cfg.yaml')
    assert config.ros_version == 1
    assert config.topics['iccp_status'].speed_field == 'Current_Speed'


@pytest.mark.parametrize('stamp', [SimpleNamespace(secs=1, nsecs=123), SimpleNamespace(sec=1, nanosec=123)])
def test_both_timestamp_layouts_preserve_nanoseconds(stamp):
    assert require_positive_stamp_ns(SimpleNamespace(header=SimpleNamespace(stamp=stamp))) == 1000000123


def test_environment_selection_and_runtime_mismatch(monkeypatch):
    monkeypatch.setenv('ROS_VERSION', '1')
    monkeypatch.setenv('ROS_DISTRO', 'noetic')
    assert select_ros_version() == 1
    assert select_ros_version(2) == 2
    if sys.version_info[:2] != (3, 8):
        with pytest.raises(RuntimeError, match='Python 3.8'):
            validate_runtime(1)


def test_python38_source_grammar():
    root = Path(__file__).resolve().parents[2]
    for path in (root / 'src').rglob('*.py'):
        ast.parse(path.read_text(), filename=str(path), feature_version=8)


def test_ros1_recording_preflight(tmp_path, capsys, monkeypatch):
    from data_collect_dag.cli import main
    root = export_config_templates(tmp_path, ros_version=1)
    monkeypatch.setattr(sys, 'argv', ['data_collect_dag', 'tools', 'ros', 'record', '--config', str(root / 'cfg.yaml'), '--pipeline', 'x2', '--dry-run'])
    assert main() == 0
    assert 'rosbag record' in capsys.readouterr().out
    assert not (root / 'sensor_data').exists()


def test_backend_locks_preserve_existing_identity(monkeypatch):
    import hashlib
    from data_collect_dag.instance_guard import lock_path
    monkeypatch.setenv('ROS_VERSION', '1')
    node = '/vehicle/collector'
    assert lock_path(node).name == 'data_collect_dag-' + hashlib.sha256(node.encode()).hexdigest() + '.lock'
    monkeypatch.setenv('ROS_VERSION', '2')
    monkeypatch.setenv('ROS_DOMAIN_ID', '7')
    assert lock_path(node).name == 'data_collect_dag-' + hashlib.sha256(('7:' + node).encode()).hexdigest() + '.lock'


def test_ros1_latched_sample_is_delivered_without_precheck(tmp_path, monkeypatch):
    from data_collect_dag.ros_adapter import RosAdapter
    config = load_app_config(export_config_templates(tmp_path, ros_version=1) / 'cfg.yaml')
    adapter = RosAdapter(config.topics, config.ros_node_name, config.control)
    received = []
    adapter.bind_session(SimpleNamespace(wants_frame=lambda key: True, accept_frame=lambda key, frame: received.append(frame)))
    monkeypatch.setattr('data_collect_dag.ros1_adapter.frame_from_ros_message', lambda *args: args[4])
    message = SimpleNamespace(_connection_header={'callerid': '/camera', 'latching': '1'})
    adapter._make_topic_callback('front_camera', config.topics['front_camera'])(message)
    assert received == [message]


def test_ros1_deserialization_does_not_use_cdr(monkeypatch):
    from data_collect_dag import ros1_messages, ros_messages
    class Message:
        def deserialize(self, data):
            self.payload = data
    monkeypatch.setattr(ros1_messages, 'resolve_message_class', lambda name: Message)
    assert ros_messages.deserialize_message('test/Message', b'ros1').payload == b'ros1'
