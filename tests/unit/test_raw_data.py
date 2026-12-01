from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.raw_data import interpolate_pose, load_raw_cloud, rotation_quaternion, save_raw_cloud
from data_collect_dag.ros_messages import _parse_pointcloud_message, _parse_ros_image_message
from data_collect_dag.transforms import quaternion_to_rotation_matrix


def test_raw_cloud_preserves_fields_padding_and_big_endian(tmp_path):
    dtype = np.dtype({"names": ["x", "y", "z", "timestamp", "ring", "extra"],
                      "formats": [">f4", ">f4", ">f4", ">f8", ">u2", (">u4", 2)],
                      "offsets": [0, 4, 8, 12, 20, 22], "itemsize": 32})
    points = np.zeros(2, dtype=dtype)
    points["x"] = [1, 2]
    points["timestamp"] = [1782380245.0, 1782380245.1]
    points["ring"] = [16, 32]
    points["extra"] = [[7, 8], [9, 10]]
    fields = [SimpleNamespace(name=name, offset=offset, datatype=kind, count=count)
              for name, offset, kind, count in [("x", 0, 7, 1), ("y", 4, 7, 1),
                  ("z", 8, 7, 1), ("timestamp", 12, 8, 1), ("ring", 20, 4, 1), ("extra", 22, 6, 2)]]
    message = SimpleNamespace(fields=fields, width=1, height=2, point_step=32, row_step=40,
                              is_bigendian=True, is_dense=False,
                              data=points[:1].tobytes()+b"padding!"+points[1:].tobytes()+b"padding!")
    path = tmp_path / "raw.npz"
    save_raw_cloud(path, message)
    restored = load_raw_cloud(path)
    assert restored.data == message.data
    assert restored.row_step == 40 and restored.is_bigendian is True
    assert [vars(f) for f in restored.fields] == [vars(f) for f in fields]
    xyz, times, _, _ = _parse_pointcloud_message(restored)
    np.testing.assert_array_equal(xyz[:, 0], [1, 2])
    assert times[1]-times[0] == pytest.approx(100_000_000, abs=256)


@pytest.mark.parametrize("q", [[0, 0, 0, 1], [1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [.2, -.3, .4, .5]])
def test_rotation_quaternion_round_trip(q):
    rotation = quaternion_to_rotation_matrix(q)
    np.testing.assert_allclose(quaternion_to_rotation_matrix(rotation_quaternion(rotation)), rotation, atol=1e-12)


def test_pose_interpolation_preserves_epoch_nanosecond_offsets():
    start = 1_782_380_245_000_000_000
    times = np.array([start, start+100], dtype=np.int64)
    position, quaternion = interpolate_pose(times, np.array([[0., 0, 0], [10., 0, 0]]),
        np.array([[0., 0, 0, 1], [0, 0, 1, 0]]), np.array([start+25]))
    np.testing.assert_allclose(position, [[2.5, 0, 0]])
    np.testing.assert_allclose(quaternion, [[0, 0, np.sin(np.pi/8), np.cos(np.pi/8)]])


def test_image_decode_preserves_pixels_with_row_padding():
    row = bytes([10, 20, 30, 255, 40, 50, 60, 255]) + b"pad!"
    message = SimpleNamespace(width=2, height=2, step=12, encoding="bgra8", data=row*2)
    image = _parse_ros_image_message(message)
    np.testing.assert_array_equal(image, [[[10, 20, 30], [40, 50, 60]]]*2)


def test_deskew_rotates_points_to_camera_reference_time():
    from tools.nuscenes.export import _compensate
    start = 1_782_380_245_000_000_000
    dtype = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("timestamp", "<f8")])
    data = np.array([(10, 0, 0, start/1e9), (0, -10, 0, start/1e9+1),
                     (float("nan"), 0, 0, start/1e9)], dtype=dtype)
    fields = [SimpleNamespace(name=name, offset=dtype.fields[name][1], datatype=kind, count=1)
              for name, kind in [("x", 7), ("y", 7), ("z", 7), ("timestamp", 8)]]
    message = SimpleNamespace(data=data.tobytes(), fields=fields, width=3, height=1,
                              point_step=dtype.itemsize, row_step=3*dtype.itemsize)
    trajectory = (np.array([start, start+1_000_000_000]), np.zeros((2, 3)),
                  np.array([[0, 0, 0, 1], [0, 0, np.sqrt(.5), np.sqrt(.5)]]), np.array([0, 0]))
    result, segment = _compensate(message, np.eye(4), trajectory, start+1_000_000_000)
    np.testing.assert_allclose(result, [[0, -10, 0], [0, -10, 0]], atol=1e-12)
    assert segment == 0
