"""ROS2 recording and synchronization diagnostics; imports are lazy."""
import argparse
import bisect
import json
import math
from pathlib import Path
import signal
import statistics
import subprocess
import time

DEFAULT_CONFIG = Path(__file__).resolve().parents[2]/'demo/cfg.yaml'


def topics_from_config(path):
    from data_collect_dag.config import load_app_config
    return load_app_config(path).topics


def offsets(reference: list, sensor: list, units_per_second: int = 1) -> list:
    sensor = sorted(sensor)
    result = []
    for stamp in sorted(reference):
        i = bisect.bisect_left(sensor, stamp)
        candidates = sensor[max(0, i-1):i+1]
        if candidates:
            result.append((min(candidates, key=lambda x: abs(x-stamp))-stamp)*1000 / units_per_second)
    return result


def summarize(base: str, reference: list, sensors: dict, units_per_second: int = 1) -> dict:
    result = {}
    for name, stamps in sensors.items():
        diffs = offsets(reference, stamps, units_per_second)
        absolute = sorted(abs(x) for x in diffs)
        rate = (len(stamps)-1)*units_per_second/(max(stamps)-min(stamps)) if stamps and max(stamps) > min(stamps) else None
        result[name] = {'count': len(stamps), 'rate_hz': rate,
                        'abs_min_ms': min(absolute) if absolute else None,
                        'abs_median_ms': statistics.median(absolute) if absolute else None,
                        'abs_p95_ms': absolute[max(0, math.ceil(len(absolute)*.95)-1)] if absolute else None,
                        'abs_max_ms': max(absolute) if absolute else None,
                        'signed_mean_ms': statistics.mean(diffs) if diffs else None}
    return {'main': base, 'main_count': len(reference), 'topics': result}


def main(base, reference, sensors, units_per_second=1):
    """Compatibility text formatter, also useful without ROS."""
    report = summarize(base, reference, sensors, units_per_second)
    print(f"Main: {base} ({len(reference)} msgs)")
    for name, row in report['topics'].items():
        if not reference or not sensors[name]:
            print(f"{name}: n/a ({'main' if not reference else 'sensor'} topic has no messages)")
        else:
            print(name+': '+ ' '.join(f'{key}={value:.3f}' for key, value in row.items() if value is not None))
    return report


def read_bag(path: str, topics: list) -> dict:
    from data_collect_dag.ros_env import import_ros_module
    from data_collect_dag.ros_messages import deserialize_message, require_positive_stamp_ns

    directory = Path(path)
    if not (directory / "metadata.yaml").is_file():
        raise ValueError(f"expected a rosbag2 directory with metadata.yaml: {directory}")
    rosbag = import_ros_module("rosbag2_py")
    reader = rosbag.SequentialReader()
    reader.open(rosbag.StorageOptions(uri=str(directory), storage_id="sqlite3"), rosbag.ConverterOptions("", ""))
    types = {item.name: item for item in reader.get_all_topics_and_types()}
    for name in topics:
        if name in types and types[name].serialization_format != "cdr":
            raise ValueError(f"expected CDR serialization for {name}")
    reader.set_filter(rosbag.StorageFilter(topics=topics))
    data = {topic: [] for topic in topics}
    while reader.has_next():
        topic, serialized, _ = reader.read_next()
        try:
            message = deserialize_message(types[topic].type, serialized)
            data[topic].append(require_positive_stamp_ns(message))
        except Exception as exc:
            raise RuntimeError(f"cannot read source timestamp for {topic} ({types[topic].type}): {exc}") from exc
    return data


def read_live(configured: dict, images: list, topics: list, duration: float) -> dict:
    from uuid import uuid4

    from data_collect_dag.models import TopicQoS
    from data_collect_dag.ros_env import qos_profile, ros_node
    from data_collect_dag.ros_messages import require_positive_stamp_ns, resolve_message_class

    by_name = {topic.topic: topic for topic in configured.values()}
    data = {topic: [] for topic in topics}
    with ros_node(f"dcd_sync_{uuid4().hex}") as node:
        from rclpy.executors import SingleThreadedExecutor

        def receive(message, topic):
            data[topic].append(require_positive_stamp_ns(message))

        for topic in topics:
            config = by_name.get(topic)
            msg_type = config.msg_type if config else ("sensor_msgs/msg/Image" if topic in images else "sensor_msgs/msg/PointCloud2")
            qos = config.qos if config else TopicQoS()
            node.create_subscription(
                resolve_message_class(msg_type), topic, lambda msg, name=topic: receive(msg, name),
                qos_profile(qos.depth, qos.reliability, qos.durability),
            )
        executor = SingleThreadedExecutor(context=node.context)
        executor.add_node(node)
        try:
            deadline = time.monotonic() + duration
            while node.context.ok() and time.monotonic() < deadline:
                executor.spin_once(timeout_sec=max(0.0, deadline - time.monotonic()))
        finally:
            executor.shutdown(timeout_sec=1.0)
    return data


def sync():
    p = argparse.ArgumentParser(description='Timestamp synchronization report')
    p.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    p.add_argument('--img-topics', nargs='+'); p.add_argument('--pcd-topics', nargs='+')
    p.add_argument('--main-topic', default='/rslidar_points'); p.add_argument('--bag')
    p.add_argument('--duration', type=float, default=5); p.add_argument('--json', type=Path)
    p.add_argument('--max-offset-ms', type=float)
    a = p.parse_args()
    if not math.isfinite(a.duration) or a.duration <= 0 or (a.max_offset_ms is not None and (not math.isfinite(a.max_offset_ms) or a.max_offset_ms < 0)):
        p.error('positive finite duration and nonnegative finite offset required')
    configured = topics_from_config(a.config)
    images = a.img_topics or [x.topic for x in configured.values() if x.role == 'image']
    clouds = a.pcd_topics or [x.topic for x in configured.values() if x.role == 'pointcloud']
    topics = list(dict.fromkeys(images+clouds+[a.main_topic]))
    data = read_bag(a.bag, topics) if a.bag else read_live(configured, images, topics, a.duration)
    reference = data.pop(a.main_topic)
    report = main(a.main_topic, reference, data, units_per_second=1_000_000_000)
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(report, indent=2))
    return int(a.max_offset_ms is not None and any(row['abs_max_ms'] is None or row['abs_max_ms'] > a.max_offset_ms for row in report['topics'].values()))


def run_child(command):
    received = []

    def stop(signum, _frame):
        received.append(signum)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    child = None
    try:
        child = subprocess.Popen(command, start_new_session=True)
        while not received:
            try:
                return child.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
        try:
            return child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
            raise RuntimeError("ros2 bag record did not shut down cleanly")
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=2)


def record():
    p = argparse.ArgumentParser(description="Record configured ROS2 topics")
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p.add_argument("--topics", nargs="+")
    p.add_argument("-o", "--output", default="sensor_data")
    p.add_argument("--split-duration", type=int, default=60)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    if a.split_duration <= 0:
        p.error("split duration must be a positive integer in seconds")
    topics = a.topics or [topic.topic for topic in topics_from_config(a.config).values()]
    command = ["ros2", "bag", "record", "--storage", "sqlite3", "--output", a.output,
               "--max-bag-duration", str(a.split_duration), *dict.fromkeys(topics)]
    print(command, flush=True)
    if a.dry_run:
        return 0
    from data_collect_dag.ros_env import import_ros_module

    import_ros_module("rosbag2_py")
    code = run_child(command)
    if code == 0 and not (Path(a.output) / "metadata.yaml").is_file():
        raise RuntimeError(f"recording did not write metadata.yaml: {a.output}")
    return code
