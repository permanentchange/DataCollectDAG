"""Native Noetic smoke test; opt in on the matching Python/ROS environment."""
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
import yaml

from data_collect_dag.config_templates import export_config_templates

pytestmark = pytest.mark.skipif(os.environ.get('DCD_TEST_REAL_ROS1') != '1', reason='requires sourced Noetic and Python 3.8')


def test_ros1_status_and_shutdown(tmp_path):
    from data_collect_dag.ros_env import validate_runtime
    validate_runtime(1)
    env = dict(os.environ, ROS_MASTER_URI='http://127.0.0.1:11483', ROS_HOSTNAME='127.0.0.1')
    root = export_config_templates(tmp_path / 'config', ros_version=1)
    raw = yaml.safe_load((root / 'cfg.yaml').read_text())
    raw['ros']['node_name'] = 'dcd_ros1_smoke'
    raw['ros']['topics'] = {'camera': {'topic': '/camera', 'msg_type': 'sensor_msgs/Image', 'role': 'image'}}
    raw['pipelines'] = {'init': {'main_source': 'camera', 'nodes': [{'node_id':'start','type':'start'}, {'node_id':'end','type':'end'}], 'edges': [['start','end']]}}
    raw['output'].update(root_dir=str(tmp_path / 'output'), disk_storage_limit_GB=0, disk_storage_need_GB=0)
    config = root / 'cfg.yaml'
    config.write_text(yaml.safe_dump(raw))
    def cli(*words):
        return subprocess.run([sys.executable, '-m', 'data_collect_dag', *words], env=env, capture_output=True, text=True, timeout=8)
    with (tmp_path / 'ros.log').open('w') as log:
        master = subprocess.Popen(['roscore', '-p', '11483'], env=env, stdout=log, stderr=log)
        collector = None
        try:
            time.sleep(2)
            collector = subprocess.Popen([sys.executable, '-m', 'data_collect_dag', 'run', 'launch', '--config', str(config)], env=env, stdout=log, stderr=log)
            deadline = time.monotonic() + 15
            while True:
                result = cli('status', '--timeout', '1')
                if result.returncode == 0:
                    break
                assert time.monotonic() < deadline, result.stderr
            assert cli('shutdown').returncode == 0
            assert collector.wait(timeout=8) == 0
        finally:
            for process in [collector, master]:
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
