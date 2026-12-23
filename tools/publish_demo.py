#!/usr/bin/env python3
"""Publish reproducible Humble sensor data for the bundled demo configurations."""

import argparse
from math import gcd
from pathlib import Path
import struct
import sys
import time
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def sensor_message(role, message_type, stamp_ns, elapsed, image_size):
    message = message_type()
    if role == "localization" and hasattr(message, "car_pose"):
        message.timestamp = stamp_ns
        message.status = 1
        message.state = "ok"
        message.car_pose.position.x = elapsed
        message.car_pose.orientation.w = 1.0
        message.vel.x = 1.0
        return message
    seconds, nanos = divmod(stamp_ns, 1_000_000_000)
    stamp = message.header.stamp
    if hasattr(stamp, "sec"):
        stamp.sec, stamp.nanosec = seconds, nanos
    else:
        stamp.secs, stamp.nsecs = seconds, nanos
    message.header.frame_id = "demo_world" if role in {"localization", "odometry"} else "demo_sensor"
    if role == "image":
        message.width, message.height = image_size
        message.encoding = "bgr8"
        message.step = message.width * 3
        message.data = bytes([25, 80, 180]) * (message.width * message.height)
    elif role == "pointcloud":
        from sensor_msgs.msg import PointField

        message.fields = [
            PointField(name=name, offset=offset, datatype=datatype, count=1)
            for name, offset, datatype in (
                ("x", 0, PointField.FLOAT32), ("y", 4, PointField.FLOAT32),
                ("z", 8, PointField.FLOAT32), ("timestamp", 12, PointField.FLOAT64),
            )
        ]
        message.height, message.width = 1, 3
        message.point_step, message.row_step = 20, 60
        message.data = b"".join(struct.pack("<fffd", x, y, z, stamp_ns / 1e9)
                                for x, y, z in [(5, 0, 0), (6, 0.5, 0), (7, -0.5, 0)])
        message.is_dense = True
    elif role == "vehicle_status" and (hasattr(message, "current_speed") or hasattr(message, "Current_Speed")):
        setattr(message, "current_speed" if hasattr(message, "current_speed") else "Current_Speed", 1.0)
    elif role in {"localization", "odometry", "vehicle_status"}:
        message.header.frame_id = "demo_world"
        message.child_frame_id = "base_link"
        message.pose.pose.position.x = elapsed
        message.pose.pose.orientation.w = 1.0
        message.twist.twist.linear.x = 1.0
    elif role == "imu":
        message.orientation.w = 1.0
    elif role == "nmea":
        setattr(message, "sentence" if hasattr(message, "sentence") else "data", "$GNGGA")
    return message


def serialized_media(message, point_data):
    """Serialize once, then update only timestamps in this standard test message."""
    import numpy as np
    from rclpy.serialization import serialize_message

    if point_data is not None:
        message.data = point_data.tobytes()
    packet = bytearray(serialize_message(message))
    if packet[:2] != b"\x00\x01":
        raise RuntimeError("full-size source requires little-endian ROS2 CDR")
    points = None
    if point_data is not None:
        payload = message.data
        offset = packet.find(bytes(payload[:64]))
        if offset < 12 or memoryview(packet)[offset:offset + len(payload)] != memoryview(payload):
            raise RuntimeError("cannot locate the synthetic PointCloud2 payload in CDR")
        points = np.frombuffer(packet, dtype=point_data.dtype, count=len(point_data), offset=offset)

    def update(stamp):
        struct.pack_into("<iI", packet, 4, *divmod(stamp, 1_000_000_000))
        if points is not None:
            points["t"] = stamp / 1e9
        return bytes(packet)

    return update


def publish_ros1(config, calibration, args):
    from data_collect_dag.ros_env import validate_runtime
    from data_collect_dag.ros1_messages import import_rospy, resolve_message_class
    validate_runtime(1)
    rospy = import_rospy()
    rospy.init_node("dcd_demo_source", anonymous=True, disable_signals=True)
    keys = config.pipelines[args.pipeline].topics if args.pipeline else config.topics
    publishers = []
    started = time.monotonic()
    try:
        for key in keys:
            spec = config.topics[key]
            cls = resolve_message_class(spec.msg_type)
            publisher = rospy.Publisher(spec.topic, cls, queue_size=spec.subscriber_queue_size)
            publishers.append((spec, cls, publisher))
        while not rospy.is_shutdown():
            stamp = time.time_ns()
            for spec, cls, publisher in publishers:
                width, height = calibration["images"].get(spec.topic, {}).get("resolution", (640, 480))
                scale = args.image_scale if args.full_size else min(1.0, 160 / width)
                message = sensor_message(spec.role, cls, stamp, time.monotonic() - started,
                                         (max(1, int(width * scale)), max(1, int(height * scale))))
                if spec.role == "vehicle_status" and spec.speed_field:
                    value = message
                    parts = spec.speed_field.split(".")
                    for name in parts[:-1]:
                        value = getattr(value, name)
                    setattr(value, parts[-1], 3.6 if spec.speed_unit == "km/h" else 1.0)
                publisher.publish(message)
            time.sleep(.01)
    except KeyboardInterrupt:
        pass
    finally:
        for _, _, publisher in publishers:
            publisher.unregister()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pipeline", help="publish only the selected pipeline topics")
    parser.add_argument("--full-size", action="store_true", help="use calibration image sizes and 80000/40000-point clouds")
    parser.add_argument("--image-scale", type=float, default=1.0, help="scale full-size images while preserving aspect ratio")
    parser.add_argument("--config", type=Path, default=ROOT / "demo/cfg.yaml")
    args = parser.parse_args()
    if not 0 < args.image_scale <= 1:
        parser.error("--image-scale must be in (0, 1]")

    from data_collect_dag.app import load_calibration
    from data_collect_dag.config import load_app_config
    from data_collect_dag.ros_env import qos_profile, ros_node
    from data_collect_dag.ros_messages import resolve_message_class

    config = load_app_config(args.config)
    calibration = load_calibration(config.calibration_path)
    import numpy as np

    if config.ros_version == 1:
        return publish_ros1(config, calibration, args)
    keys = config.pipelines[args.pipeline].topics if args.pipeline else config.topics
    with ros_node("dcd_demo_source") as node:
        media, poses = [], []
        for key in keys:
            topic = config.topics[key]
            msg_type = resolve_message_class(topic.msg_type)
            qos = topic.qos
            publisher = node.create_publisher(msg_type, topic.topic, qos_profile(qos.depth, qos.reliability, qos.durability))
            width, height = calibration["images"].get(topic.topic, {}).get("resolution", (640, 480))
            common = gcd(width, height)
            scale = max(1, round(common * args.image_scale)) if args.full_size else max(1, common * 160 // width)
            image_size = (width // common * scale, height // common * scale)
            width, height = image_size
            msg = sensor_message(topic.role, msg_type, 1_000_000_000, 0.0, image_size)
            point_data = None
            if args.full_size and topic.role == "image":
                rng = np.random.default_rng(len(media))
                # Texture at two spatial scales, with a fixed seed and realistic JPEG work.
                coarse = rng.integers(0, 256, ((height + 7) // 8, (width + 7) // 8, 3), dtype=np.uint8)
                coarse = coarse.repeat(8, axis=0).repeat(8, axis=1)[:height, :width]
                fine = rng.integers(0, 40, (height, width, 3), dtype=np.uint8)
                msg.data = (coarse // 2 + fine).tobytes()
            elif args.full_size and topic.role == "pointcloud":
                size = 80000 if topic.sensor_name == "top_lidar" else 40000
                point_data = np.zeros(size, dtype=[("xyz", "<f4", 3), ("t", "<f8")])
                point_data["xyz"] = np.random.default_rng(len(media)).uniform(-50, 50, (size, 3))
                msg.width, msg.row_step = size, size * msg.point_step
            encode = serialized_media(msg, point_data) if args.full_size and topic.role in {"image", "pointcloud"} else None
            outputs = poses if topic.role == "localization" else media
            outputs.append((publisher, msg if encode is None else None, topic.role, encode))

        if args.pipeline:
            while node.context.ok() and any(pub.get_subscription_count() == 0 for pub, *_ in media + poses):
                time.sleep(0.05)

        done = threading.Event()
        failures = []
        epoch_ns = time.time_ns()
        started = time.monotonic()

        def publish(outputs, rate):
            seq = 0
            try:
                while node.context.ok() and not done.is_set():
                    seq = max(seq, int((time.monotonic() - started) * rate))
                    elapsed = seq / rate
                    stamp_ns = epoch_ns + round(elapsed * 1e9)
                    for index, (publisher, msg, role, encode) in enumerate(outputs):
                        if rate == 10 and done.wait(max(0, started + elapsed + index * 0.005 - time.monotonic())):
                            return
                        if encode is not None:
                            publisher.publish(encode(stamp_ns))
                            continue
                        if role == "localization" and hasattr(msg, "car_pose"):
                            msg.timestamp = stamp_ns
                            msg.car_pose.position.x = elapsed
                        else:
                            msg.header.stamp.sec, msg.header.stamp.nanosec = divmod(stamp_ns, 1_000_000_000)
                            if role == "localization":
                                msg.pose.pose.position.x = elapsed
                            elif role == "pointcloud":
                                msg.data = b"".join(struct.pack("<fffd", x, y, z, stamp_ns / 1e9)
                                                    for x, y, z in [(5, 0, 0), (6, 0.5, 0), (7, -0.5, 0)])
                        publisher.publish(msg)
                    seq += 1
                    done.wait(max(0, started + seq / rate - time.monotonic()))
            except Exception as exc:
                failures.append(exc)
                done.set()

        pose_thread = threading.Thread(target=publish, args=(poses, 140), daemon=True)
        pose_thread.start()
        try:
            publish(media, 10)
        finally:
            done.set()
            pose_thread.join(2)
        if failures:
            raise failures[0]
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
