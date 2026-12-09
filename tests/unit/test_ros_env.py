import pytest

from data_collect_dag.ros_env import import_ros_module, resolve_domain_id


@pytest.mark.parametrize("value,expected", [("", 0), ("0", 0), ("007", 7)])
def test_ros_domain_normalization(monkeypatch, value, expected):
    monkeypatch.setenv("ROS_DOMAIN_ID", value)
    assert resolve_domain_id() == expected


def test_ros_domain_requires_nonnegative_integer(monkeypatch):
    monkeypatch.setenv("ROS_DOMAIN_ID", "-1")
    with pytest.raises(ValueError, match="ROS_DOMAIN_ID"):
        resolve_domain_id()


def test_runtime_requires_sourced_humble(monkeypatch):
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    with pytest.raises(RuntimeError, match="Source /opt/ros/humble"):
        import_ros_module("rclpy")
