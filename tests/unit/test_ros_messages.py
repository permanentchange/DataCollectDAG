from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.models import VehicleStatusFrame
from data_collect_dag.ros_messages import ensure_image_frame_decoded, ensure_pointcloud_frame_parsed, frame_from_ros_message


class Stamp:
    def __init__(self, ns):
        self.sec, self.nanosec = divmod(ns, 1_000_000_000)


@pytest.mark.parametrize("speed,unit,expected", [(0., "m/s", 0.), (-1.25, "m/s", -1.25), (36., "km/h", 10.)])
def test_frame_from_ros_vehicle_status_message(speed, unit, expected):
    msg = SimpleNamespace(header=SimpleNamespace(stamp=Stamp(1000), frame_id="base"), twist=SimpleNamespace(speed=speed))
    frame = frame_from_ros_message("speed", "/speed", "vehicle_status", "vcu", msg, "twist.speed", unit)
    assert isinstance(frame, VehicleStatusFrame)
    assert frame.meta.source_timestamp_ns == 1000
    assert frame.meta.frame_id == "base"
    assert frame.raw_msg_ref is msg
    assert frame.speed_mps == expected


@pytest.mark.parametrize("speed", [float("inf"), float("nan")])
def test_nonfinite_speed_reaches_the_speed_gate(speed):
    msg = SimpleNamespace(header=SimpleNamespace(stamp=Stamp(1), frame_id="base"), speed=speed)
    frame = frame_from_ros_message("speed", "/speed", "vehicle_status", "vcu", msg, "speed", "m/s")
    assert not np.isfinite(frame.speed_mps)


def test_nonnumeric_speed_is_rejected():
    msg = SimpleNamespace(header=SimpleNamespace(stamp=Stamp(1), frame_id="base"), speed=True)
    with pytest.raises(ValueError, match="numeric speed"):
        frame_from_ros_message("speed", "/speed", "vehicle_status", "vcu", msg, "speed", "m/s")


@pytest.mark.parametrize("stamp", [0, -1, None])
def test_vehicle_status_requires_positive_header_stamp(stamp):
    header = None if stamp is None else SimpleNamespace(stamp=Stamp(stamp), frame_id="")
    msg = SimpleNamespace(header=header, speed=1.0)
    with pytest.raises(ValueError, match="header.stamp"):
        frame_from_ros_message("iccp_status", "/iccp_status", "vehicle_status", "vcu", msg, "speed", "m/s")


def test_frame_from_ros_image_message():
    msg = SimpleNamespace(
        header=SimpleNamespace(stamp=Stamp(1000), frame_id="cam"),
        encoding="bgr8",
        width=2,
        height=1,
        data=bytes([1, 2, 3, 4, 5, 6]),
    )
    frame = frame_from_ros_message("front_wide_camera", "/cam", "image", "front_wide_camera", msg)
    assert frame.image_bgr is None
    assert frame.raw_msg_ref is msg
    assert frame.meta.source_timestamp_ns == 1000
    decoded = ensure_image_frame_decoded(frame)
    assert decoded.image_bgr is not None
    assert decoded.image_bgr.shape == (1, 2, 3)
    np.testing.assert_array_equal(decoded.image_bgr[0, 0], np.array([1, 2, 3], dtype=np.uint8))


def test_frame_from_ros_pointcloud_message():
    fields = [
        SimpleNamespace(name="x", offset=0, datatype=7, count=1),
        SimpleNamespace(name="y", offset=4, datatype=7, count=1),
        SimpleNamespace(name="z", offset=8, datatype=7, count=1),
        SimpleNamespace(name="timestamp", offset=12, datatype=8, count=1),
    ]
    row = np.array([(1.0, 2.0, 3.0, 1_000_000_000.0)], dtype=[("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("timestamp", "<f8")])
    msg = SimpleNamespace(
        header=SimpleNamespace(stamp=Stamp(1000), frame_id="lidar"),
        fields=fields,
        point_step=20,
        width=1,
        height=1,
        data=row.tobytes() + b"\x00" * (20 - row.dtype.itemsize),
    )
    frame = frame_from_ros_message("top_lidar", "/lidar", "pointcloud", "top_lidar", msg)
    assert frame.points_xyz is None
    assert frame.point_timestamps_ns is None
    assert frame.raw_msg_ref is msg
    parsed = ensure_pointcloud_frame_parsed(frame)
    assert parsed.points_xyz is not None
    assert parsed.points_xyz.shape == (1, 3)
    assert parsed.point_timestamps_ns is not None
    assert parsed.point_timestamps_ns.shape == (1,)
    np.testing.assert_allclose(parsed.points_xyz[0], np.array([1.0, 2.0, 3.0], dtype=np.float64))


def test_frame_from_ros_pointcloud_message_preserves_intensity_and_availability():
    fields = [
        SimpleNamespace(name="x", offset=0, datatype=7, count=1),
        SimpleNamespace(name="y", offset=4, datatype=7, count=1),
        SimpleNamespace(name="z", offset=8, datatype=7, count=1),
        SimpleNamespace(name="intensity", offset=12, datatype=7, count=1),
    ]
    row = np.array([(1.0, 2.0, 3.0, 0.0), (4.0, 5.0, 6.0, 255.0)], dtype=[("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("intensity", "<f4")])
    msg = SimpleNamespace(
        header=SimpleNamespace(stamp=Stamp(1000), frame_id="lidar"),
        fields=fields,
        point_step=16,
        width=2,
        height=1,
        data=row.tobytes(),
    )

    frame = frame_from_ros_message("top_lidar", "/lidar", "pointcloud", "top_lidar", msg)
    parsed = ensure_pointcloud_frame_parsed(frame)

    np.testing.assert_array_equal(parsed.intensities, np.array([0.0, 255.0]))
    np.testing.assert_array_equal(parsed.has_intensity, np.array([True, True]))


def test_frame_from_ros_localization_message():
    pose = SimpleNamespace(
        position=SimpleNamespace(x=1.0, y=2.0, z=3.0),
        orientation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=2.0),
    )
    twist = SimpleNamespace(linear=SimpleNamespace(x=4.0, y=5.0, z=6.0),
                            angular=SimpleNamespace(x=7.0, y=8.0, z=9.0))
    stamp = 1_782_380_245_486_758_123
    msg = SimpleNamespace(header=SimpleNamespace(stamp=Stamp(stamp), frame_id="world"),
                          pose=SimpleNamespace(pose=pose), twist=SimpleNamespace(twist=twist))
    frame = frame_from_ros_message("localization", "/localization", "localization", "localization", msg)
    assert frame.meta.source_timestamp_ns == stamp
    np.testing.assert_allclose(frame.quaternion_xyzw, [0, 0, 0, 1])


def test_frame_from_ros_iccp_status_message():
    msg = SimpleNamespace(header=SimpleNamespace(stamp=Stamp(1000), frame_id="base"), current_speed=1.25)
    frame = frame_from_ros_message("iccp_status", "/iccp_status", "vehicle_status", "vcu", msg, "current_speed", "m/s")
    assert frame.speed_mps == 1.25
    assert frame.meta.source_timestamp_ns == 1000


@pytest.mark.parametrize("timestamp, expected_ns", [
    (1_782_380_245, 1_782_380_245_000_000_000),
    (1_782_380_245_486, 1_782_380_245_486_000_000),
    (1_782_380_245_486_758, 1_782_380_245_486_758_000),
    (1_782_380_245_486_758_123, 1_782_380_245_486_758_123),
])
def test_frame_from_ros_igv_location_message(timestamp, expected_ns):
    msg = SimpleNamespace(
        timestamp=timestamp, status=1, state="ok",
        car_pose=SimpleNamespace(
            position=SimpleNamespace(x=1.0, y=2.0, z=3.0),
            orientation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=2.0),
        ),
        vel=SimpleNamespace(x=4.0, y=5.0, z=6.0),
        gyr=SimpleNamespace(x=7.0, y=8.0, z=9.0),
    )
    frame = frame_from_ros_message("localization", "/localization", "localization", "localization", msg)
    assert frame.meta.source_timestamp_ns == expected_ns
    assert frame.meta.frame_id == ""
    assert frame.status == 1
    assert frame.state == "ok"
    assert frame.raw_msg_ref is msg
    np.testing.assert_allclose(frame.position_xyz, [1, 2, 3])
    np.testing.assert_allclose(frame.quaternion_xyzw, [0, 0, 0, 1])
    np.testing.assert_allclose(frame.linear_velocity_xyz, [4, 5, 6])
    np.testing.assert_allclose(frame.angular_velocity_xyz, [7, 8, 9])


@pytest.mark.parametrize("timestamp", [None, 0, 1, -1])
def test_headerless_location_requires_valid_epoch_timestamp(timestamp):
    msg = SimpleNamespace(timestamp=timestamp, car_pose=None)
    with pytest.raises(ValueError, match="valid epoch timestamp"):
        frame_from_ros_message("localization", "/localization", "localization", "localization", msg)


def test_frame_from_ros_nmea_message():
    msg = SimpleNamespace(
        header=SimpleNamespace(stamp=Stamp(1000), frame_id="gps"),
        sentence="$GNGGA,test",
    )
    frame = frame_from_ros_message("bdstar_nmea", "/bdstar", "nmea", "bdstar", msg)
    assert frame.text == "$GNGGA,test"
