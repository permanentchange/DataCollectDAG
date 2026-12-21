"""Noetic transport for the shared timing and synchronization reports."""
from pathlib import Path
import time
from uuid import uuid4

from data_collect_dag.ros_observe import Capture, Stream, append_observation
from data_collect_dag.ros1_messages import import_rospy, resolve_message_class


def read_live(topics, duration, requested):
    from data_collect_dag.ros_env import validate_runtime
    validate_runtime(1)
    rospy = import_rospy()
    if not rospy.core.is_initialized():
        rospy.init_node('dcd_observe_' + uuid4().hex, anonymous=True, disable_signals=True)
    capture = Capture({spec.topic_key: Stream(spec) for spec in topics}, 'live')
    subscriptions = []
    started = time.monotonic()
    try:
        for stream in capture.streams.values():
            spec = stream.topic
            def receive(message, stream=stream):
                append_observation(stream, message, time.monotonic_ns(), time.time_ns())
            subscriptions.append(rospy.Subscriber(spec.topic, resolve_message_class(spec.msg_type), receive,
                                 queue_size=spec.subscriber_queue_size, buff_size=spec.subscriber_buff_size_bytes))
        while not requested and not rospy.is_shutdown() and time.monotonic() - started < duration:
            time.sleep(min(.05, max(0, started + duration - time.monotonic())))
        if rospy.is_shutdown() and not requested:
            raise RuntimeError('ROS1 shut down during diagnostics')
    finally:
        for subscription in subscriptions:
            subscription.unregister()
    capture.elapsed_sec = time.monotonic() - started
    capture.interrupted_by = requested[0] if requested else None
    return capture


def read_bag(path, topics, requested):
    from data_collect_dag.ros_env import ensure_ros_python_path
    ensure_ros_python_path()
    import rosbag
    import re
    path = Path(path)
    def order(value):
        return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', value.name)]
    paths = sorted(path.glob('*.bag'), key=order) if path.is_dir() else [path]
    if not paths or any(not item.is_file() for item in paths):
        raise ValueError(f'expected a ROS1 .bag file or recording directory: {path}')
    capture = Capture({spec.topic_key: Stream(spec) for spec in topics}, 'bag')
    by_name = {}
    for stream in capture.streams.values():
        by_name.setdefault(stream.topic.topic, []).append(stream)
    for item in paths:
        with rosbag.Bag(str(item)) as bag:
            for name, message, stamp in bag.read_messages(topics=list(by_name)):
                if requested:
                    break
                for stream in by_name[name]:
                    if message._type != stream.topic.msg_type:
                        raise ValueError(f'bag topic {name}: expected {stream.topic.msg_type}, found {message._type}')
                    append_observation(stream, message, stamp.to_nsec(), stamp.to_nsec())
        if requested:
            break
    capture.interrupted_by = requested[0] if requested else None
    return capture


def record_command(output, duration, topics):
    return ['rosbag', 'record', '--split', '--duration=' + str(duration), '-O', str(output / 'recording.bag'), *topics]


def verify_bag(output):
    import rosbag
    paths = list(output.glob('*.bag'))
    if not paths:
        raise RuntimeError(f'no completed ROS1 bag files: {output}')
    count = 0
    for path in paths:
        with rosbag.Bag(str(path)) as bag:
            count += bag.get_message_count()
    if not count:
        raise RuntimeError(f'recording contains no messages: {output}')
