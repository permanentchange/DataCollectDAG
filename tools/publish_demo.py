#!/usr/bin/env python3
"""Publish reproducible Humble sensor data for the bundled demo configurations."""

import argparse
from math import gcd
from pathlib import Path
import sys
import time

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
    message.header.stamp.sec, message.header.stamp.nanosec = divmod(stamp_ns, 1_000_000_000)
    message.header.frame_id = "demo_world" if role in {"localization", "odometry"} else "demo_sensor"
    if role == "image":
        message.width, message.height = image_size
        message.encoding = "bgr8"
        message.step = message.width * 3
        message.data = bytes([25, 80, 180]) * (message.width * message.height)
    elif role == "pointcloud":
        import struct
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
    elif role == "vehicle_status" and hasattr(message, "current_speed"):
        message.current_speed = 1.0
    elif role in {"localization", "odometry", "vehicle_status"}:
        message.header.frame_id = "demo_world"
        message.child_frame_id = "base_link"
        message.pose.pose.position.x = elapsed
        message.pose.pose.orientation.w = 1.0
        message.twist.twist.linear.x = 1.0
    elif role == "imu":
        message.orientation.w = 1.0
    elif role == "nmea":
        message.sentence = "$GNGGA"
    return message


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "demo/cfg.yaml")
    args = parser.parse_args()

    from data_collect_dag.app import load_calibration
    from data_collect_dag.config import load_app_config
    from data_collect_dag.ros_env import qos_profile, ros_node
    from data_collect_dag.ros_messages import resolve_message_class

    config = load_app_config(args.config)
    calibration = load_calibration(config.calibration_path)
    with ros_node("dcd_demo_source") as node:
        publishers = []
        for topic in config.topics.values():
            msg_type = resolve_message_class(topic.msg_type)
            qos = topic.qos
            publisher = node.create_publisher(msg_type, topic.topic, qos_profile(qos.depth, qos.reliability, qos.durability))
            width, height = calibration["images"].get(topic.topic, {}).get("resolution", (640, 480))
            # Keep the aspect ratio exact and keep simultaneous demo images small.
            common = gcd(width, height)
            scale = max(1, common * 160 // width)
            image_size = (width // common * scale, height // common * scale)
            publishers.append((topic.role, msg_type, publisher, image_size))
        started = time.monotonic()
        while node.context.ok():
            stamp_ns = time.time_ns()
            elapsed = time.monotonic() - started
            for role, msg_type, publisher, image_size in publishers:
                publisher.publish(sensor_message(role, msg_type, stamp_ns, elapsed, image_size))
                if role == "image":
                    time.sleep(0.008)
            time.sleep(max(0, started + elapsed + 0.1 - time.monotonic()))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
