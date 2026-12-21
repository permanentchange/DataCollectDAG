from __future__ import annotations

from functools import lru_cache
import time
from typing import Any, Iterable, Optional, Tuple

import numpy as np

from data_collect_dag.models import (
    FrameMeta,
    ImageFrame,
    ImuFrame,
    LocalizationFrame,
    OdometryFrame,
    PointCloudFrame,
    TextFrame,
    VehicleStatusFrame,
)
from data_collect_dag.ros_env import import_ros_module
from data_collect_dag.opencv_compat import load_cv2
from data_collect_dag.transforms import normalize_quaternion_xyzw


POINT_FIELD_DTYPES = {
    1: np.int8,
    2: np.uint8,
    3: np.int16,
    4: np.uint16,
    5: np.int32,
    6: np.uint32,
    7: np.float32,
    8: np.float64,
}


@lru_cache(maxsize=None)
def resolve_message_class(msg_type: str):
    if "/msg/" not in msg_type:
        from data_collect_dag.ros1_messages import resolve_message_class as resolve
        return resolve(msg_type)
    utilities = import_ros_module("rosidl_runtime_py.utilities")
    type_support = import_ros_module("rclpy.type_support")
    message_class = utilities.get_message(msg_type)
    type_support.check_for_type_support(message_class)
    return message_class


def deserialize_message(msg_type: str, serialized: bytes):
    if "/msg/" not in msg_type:
        message = resolve_message_class(msg_type)()
        message.deserialize(serialized)
        return message
    serialization = import_ros_module("rclpy.serialization")
    return serialization.deserialize_message(serialized, resolve_message_class(msg_type))


def require_positive_stamp_ns(msg: Any) -> int:
    stamp = getattr(getattr(msg, "header", None), "stamp", None)
    if stamp is None:
        raise ValueError("message missing header.stamp")
    value = (int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec)
             if hasattr(stamp, "sec") else int(stamp.secs) * 1_000_000_000 + int(stamp.nsecs))
    if value <= 0:
        raise ValueError("message header.stamp must be positive")
    return value


def resolve_localization_time_ns(msg: Any) -> int:
    raw_value = getattr(msg, "timestamp", None)
    if raw_value is not None:
        value = int(raw_value)
        # Match the ROS1 localization timestamp convention: epoch s/ms/us/ns.
        if value >= 10**17:
            return value
        if value >= 10**14:
            return value * 1_000
        if value >= 10**11:
            return value * 1_000_000
        if value >= 10**8:
            return value * 1_000_000_000
    if getattr(getattr(msg, "header", None), "stamp", None) is not None:
        return require_positive_stamp_ns(msg)
    raise ValueError("localization requires a valid epoch timestamp")


def source_timestamp_ns(msg: Any, role: str) -> int:
    """Return the source time used by acquisition without converting payloads."""
    if role == "localization" and hasattr(msg, "car_pose"):
        return resolve_localization_time_ns(msg)
    return require_positive_stamp_ns(msg)


def frame_from_ros_message(
    topic_key: str, ros_topic: str, role: str, sensor_name: str, msg: Any,
    speed_field: Optional[str] = None, speed_unit: Optional[str] = None,
) -> Any:
    receive_ns = time.time_ns()
    source_ns = source_timestamp_ns(msg, role)
    if role == "image":
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, getattr(msg.header, "frame_id", ""))
        return ImageFrame(
            meta=meta,
            image_bgr=None,
            encoding=str(msg.encoding),
            width=int(msg.width),
            height=int(msg.height),
            raw_msg_ref=msg,
        )
    if role == "pointcloud":
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, getattr(msg.header, "frame_id", ""))
        return PointCloudFrame(meta=meta, points_xyz=None, point_timestamps_ns=None, frame_name=topic_key, raw_msg_ref=msg)
    if role == "imu":
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, getattr(msg.header, "frame_id", ""))
        return ImuFrame(
            meta=meta,
            linear_acceleration_xyz=np.array([msg.linear_acceleration.x, msg.linear_acceleration.y, msg.linear_acceleration.z], dtype=np.float64),
            angular_velocity_xyz=np.array([msg.angular_velocity.x, msg.angular_velocity.y, msg.angular_velocity.z], dtype=np.float64),
            quaternion_xyzw=np.array([msg.orientation.x, msg.orientation.y, msg.orientation.z, msg.orientation.w], dtype=np.float64),
            raw_msg_ref=msg,
        )
    if role == "localization" and hasattr(msg, "car_pose"):
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns,
                         getattr(getattr(msg, "header", None), "frame_id", ""))
        pose = msg.car_pose
        return LocalizationFrame(
            meta=meta,
            position_xyz=np.array([pose.position.x, pose.position.y, pose.position.z], dtype=np.float64),
            quaternion_xyzw=normalize_quaternion_xyzw(
                np.array([pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w], dtype=np.float64)
            ),
            linear_velocity_xyz=np.array([msg.vel.x, msg.vel.y, msg.vel.z], dtype=np.float64),
            angular_velocity_xyz=np.array([msg.gyr.x, msg.gyr.y, msg.gyr.z], dtype=np.float64),
            status=int(getattr(msg, "status", 0)),
            state=str(getattr(msg, "state", "")),
            raw_msg_ref=msg,
        )
    if role in ("odometry", "localization"):
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, msg.header.frame_id)
        pose = msg.pose.pose
        twist = msg.twist.twist
        quaternion = np.array([pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w], dtype=np.float64)
        frame_type = OdometryFrame if role == "odometry" else LocalizationFrame
        return frame_type(
            meta=meta,
            position_xyz=np.array([pose.position.x, pose.position.y, pose.position.z], dtype=np.float64),
            quaternion_xyzw=normalize_quaternion_xyzw(quaternion) if role == "localization" else quaternion,
            linear_velocity_xyz=np.array([twist.linear.x, twist.linear.y, twist.linear.z], dtype=np.float64),
            angular_velocity_xyz=np.array([twist.angular.x, twist.angular.y, twist.angular.z], dtype=np.float64),
            raw_msg_ref=msg,
        )
    if role == "vehicle_status":
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, msg.header.frame_id)
        if speed_field is None:
            raise ValueError("vehicle_status requires speed_field")
        value = msg
        for component in speed_field.split("."):
            value = getattr(value, component)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{speed_field} must contain a numeric speed")
        return VehicleStatusFrame(meta=meta, speed_mps=float(value) / (3.6 if speed_unit == "km/h" else 1), raw_msg_ref=msg)
    if role == "nmea":
        meta = FrameMeta(topic_key, ros_topic, sensor_name, role, source_ns, receive_ns, getattr(msg.header, "frame_id", ""))
        text = getattr(msg, "sentence", None)
        if text is None:
            text = getattr(msg, "data", "")
        return TextFrame(meta=meta, text=str(text), raw_msg_ref=msg)
    raise ValueError(f"unsupported topic role: {role}")


def _parse_ros_image_message(msg: Any) -> np.ndarray:
    cv2 = load_cv2()

    channels = {"bgr8": 3, "rgb8": 3, "bgra8": 4, "rgba8": 4, "mono8": 1, "bayer_rggb8": 1}
    if msg.encoding not in channels:
        raise ValueError(f"unsupported image encoding: {msg.encoding}")
    count = channels[msg.encoding]
    rows = np.ndarray((int(msg.height), int(msg.width) * count), dtype=np.uint8,
                      buffer=memoryview(msg.data),
                      strides=(int(getattr(msg, "step", msg.width * count)), 1))
    raw = np.ascontiguousarray(rows)
    if msg.encoding == "bgr8":
        return raw.reshape(msg.height, msg.width, 3).copy()
    if msg.encoding == "rgb8":
        return cv2.cvtColor(raw.reshape(msg.height, msg.width, 3), cv2.COLOR_RGB2BGR)
    if msg.encoding == "bgra8":
        return cv2.cvtColor(raw.reshape(msg.height, msg.width, 4), cv2.COLOR_BGRA2BGR)
    if msg.encoding == "rgba8":
        return cv2.cvtColor(raw.reshape(msg.height, msg.width, 4), cv2.COLOR_RGBA2BGR)
    if msg.encoding == "mono8":
        return cv2.cvtColor(raw.reshape(msg.height, msg.width), cv2.COLOR_GRAY2BGR)
    if msg.encoding == "bayer_rggb8":
        return cv2.cvtColor(raw.reshape(msg.height, msg.width), cv2.COLOR_BayerBG2BGR)
    raise ValueError(f"unsupported image encoding: {msg.encoding}")


def _parse_pointcloud_message(msg: Any) -> Tuple[np.ndarray, Optional[np.ndarray], Optional[np.ndarray], Optional[np.ndarray]]:
    dtype = _build_structured_dtype(msg.fields, int(msg.point_step))
    dtype = dtype.newbyteorder(">" if getattr(msg, "is_bigendian", False) else "<")
    cloud = np.ndarray(shape=(int(msg.height), int(msg.width)), dtype=dtype,
                       buffer=memoryview(msg.data),
                       strides=(int(getattr(msg, "row_step", msg.width * msg.point_step)),
                                int(msg.point_step))).reshape(-1)
    points_xyz = np.stack(
        [
            np.asarray(cloud["x"], dtype=np.float64),
            np.asarray(cloud["y"], dtype=np.float64),
            np.asarray(cloud["z"], dtype=np.float64),
        ],
        axis=1,
    )
    timestamp_ns = None
    if "timestamp" in (cloud.dtype.names or ()):
        raw_ts = np.asarray(cloud["timestamp"]).reshape(-1).astype(np.float64, copy=False)
        if raw_ts.size > 0 and np.isfinite(raw_ts).any():
            median = float(np.nanmedian(np.abs(raw_ts[np.isfinite(raw_ts)])))
            converted = np.zeros(raw_ts.shape[0], dtype=np.int64)
            finite = np.isfinite(raw_ts)
            if 1e15 <= median <= 1e20:
                original = np.asarray(cloud["timestamp"]).reshape(-1)
                converted[finite] = (original[finite].astype(np.int64) if original.dtype.kind in "iu"
                                     else np.rint(raw_ts[finite]).astype(np.int64))
                timestamp_ns = converted
            elif 1e8 <= median <= 1e11:
                converted[finite] = np.rint(raw_ts[finite] * 1_000_000_000.0).astype(np.int64)
                timestamp_ns = converted
    intensities = None
    has_intensity = None
    if "intensity" in (cloud.dtype.names or ()):
        intensities = np.asarray(cloud["intensity"], dtype=np.float64).reshape(-1)
        has_intensity = np.ones(intensities.shape[0], dtype=bool)
    return points_xyz, timestamp_ns, intensities, has_intensity


def ensure_image_frame_decoded(frame: ImageFrame) -> ImageFrame:
    if frame.image_bgr is not None:
        return frame
    if frame.raw_msg_ref is None:
        raise ValueError("image frame missing raw ROS message")
    return frame.replace(image_bgr=_parse_ros_image_message(frame.raw_msg_ref))


def ensure_pointcloud_frame_parsed(frame: PointCloudFrame) -> PointCloudFrame:
    if frame.points_xyz is not None:
        return frame
    if frame.raw_msg_ref is None:
        raise ValueError("pointcloud frame missing raw ROS message")
    points_xyz, point_timestamps_ns, intensities, has_intensity = _parse_pointcloud_message(frame.raw_msg_ref)
    return frame.replace(
        points_xyz=points_xyz,
        point_timestamps_ns=point_timestamps_ns,
        intensities=intensities,
        has_intensity=has_intensity,
    )


def _build_structured_dtype(fields: Iterable[Any], point_step: int) -> np.dtype:
    names = []
    formats = []
    offsets = []
    for field in fields:
        names.append(field.name)
        field_dtype = POINT_FIELD_DTYPES[int(field.datatype)]
        if int(field.count) == 1:
            formats.append(field_dtype)
        else:
            formats.append((field_dtype, (int(field.count),)))
        offsets.append(int(field.offset))
    return np.dtype({"names": names, "formats": formats, "offsets": offsets, "itemsize": int(point_step)})
