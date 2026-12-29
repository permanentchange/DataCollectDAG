"""Installed data utilities and ROS timing, synchronization and recording commands."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import shlex
import signal
import subprocess
from typing import TYPE_CHECKING, Optional
from uuid import uuid4

if TYPE_CHECKING:
    from data_collect_dag.models import AppConfig, PipelineDefinition


def _milliseconds(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or not 0 <= parsed <= 1e12:
        raise argparse.ArgumentTypeError("expected a nonnegative finite value within timestamp range")
    return parsed


def _positive(value: str) -> float:
    parsed = _milliseconds(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("expected a positive value")
    return parsed


def _split_duration(value: str) -> int:
    seconds = int(value)
    if not 0 < seconds <= 2**63 - 1:
        raise argparse.ArgumentTypeError("expected positive integer seconds")
    return seconds



def export_nuscenes(args: argparse.Namespace) -> int:
    """Export RAW data or rename a delivery without a source checkout."""
    from data_collect_dag.nuscenes_export import format_export_summary, run_export
    from data_collect_dag.export_progress import ExportProgressLogger

    with ExportProgressLogger(args.source, args.output) as progress:
        report = run_export(args.source, args.output, args.dry_run,
                            args.camera_map, args.lidar_name, args.meets_target_only,
                            args.lidar_calibration_map, args.lidar_calibration, mode=args.mode,
                            min_scene_sec=args.min_scene_sec, max_scene_sec=args.max_scene_sec,
                            max_frame_gap_ms=args.max_frame_gap_ms,
                            max_pose_gap_ms=args.max_pose_gap_ms, pose_padding_ms=args.pose_padding_ms,
                            progress=progress.update)
    print(format_export_summary(report))
    return 0


def stats_session(args: argparse.Namespace) -> int:
    """Summarize every recording and its indexed frame/pose timing in a RAW session."""
    from data_collect_dag.session_stats import analyze_session, format_session_report, write_session_report

    report = analyze_session(args.source, args.frame_gap_ms, args.pose_gap_ms)
    print(format_session_report(report, args.summary_only))
    if args.json:
        path = write_session_report(report, args.json)
        print(f"JSON report: {path}")
    return 0


def add_ros_tools(parser: argparse.ArgumentParser) -> None:
    tools = parser.add_parser("tools", help="installed data and diagnostic tools")
    groups = tools.add_subparsers(dest="tool_group")
    tools.set_defaults(handler=lambda _: tools.print_help() or 0)

    export_parser = groups.add_parser("export", help="export RAW data or rename a Custom nuScenes delivery")
    export_parser.add_argument("source", type=Path, help="RAW session/recording, or delivery directory with --mode nus")
    export_parser.add_argument("--mode", choices=("raw", "nus"), default="raw", help="input format (default: raw)")
    export_parser.add_argument("-o", "--output", type=Path, required=True, help="new delivery directory")
    export_parser.add_argument("--dry-run", action="store_true",
                               help="check input and processing without creating output")
    export_parser.add_argument("--camera-map", action="append", default=[], metavar="OLD=NEW",
                               help="rename a camera directory and channel using current names; repeat as needed")
    export_parser.add_argument("--lidar-calibration", type=Path, metavar="PATH",
                               help="override lidar extrinsics from a calibration JSON; keep recorded camera calibration")
    export_parser.add_argument("--lidar-calibration-map", action="append", default=[], metavar="KEY=CALIBRATION_TOPIC",
                               help="map a captured lidar key to a calibration topic; repeat as needed")
    export_parser.add_argument("--lidar-name",
                               help="fused lidar directory and channel (raw default: LIDAR_FUSED; nus: preserve current)")
    export_parser.add_argument("--meets-target-only", action="store_true",
                               help="export only recordings with meets_target=true; default includes all closed, error-free recordings")
    add_continuity_arguments(export_parser)
    export_parser.set_defaults(handler=export_nuscenes)

    stats_parser = groups.add_parser("stats", help="summarize all recordings in a RAW session")
    stats_parser.add_argument("source", type=Path, help="session directory or its raw_recordings directory")
    stats_parser.add_argument("--json", type=Path, metavar="PATH", help="write the complete JSON report")
    stats_parser.add_argument("--frame-gap-ms", type=_positive, metavar="MS",
                              help="count main-frame intervals strictly greater than MS")
    stats_parser.add_argument("--pose-gap-ms", type=_positive, metavar="MS",
                              help="count localization intervals strictly greater than MS")
    stats_parser.add_argument("--summary-only", action="store_true", help="omit the per-recording table")
    stats_parser.set_defaults(handler=stats_session)

    ros = groups.add_parser("ros", help="ROS diagnostics and bag capture")
    commands = ros.add_subparsers(dest="ros_tool")
    ros.set_defaults(handler=lambda _: ros.print_help() or 0)
    for name, help_text in (
        ("sync", "analyze source-time synchronization"),
        ("timing", "measure per-topic timestamps, frequency and gaps"),
        ("record", "record raw messages using rosbag or rosbag2"),
    ):
        leaf = commands.add_parser(name, help=help_text, description=help_text)
        leaf.add_argument("--config", type=Path, required=True, metavar="CFG")
        selection = leaf.add_mutually_exclusive_group()
        selection.add_argument("--pipeline", metavar="NAME", help="select topics from the pipeline")
        selection.add_argument("--topic", nargs="+", metavar="TOPIC", help="topic keys or ROS topic names")
        if name == "record":
            leaf.add_argument("-o", "--output", type=Path, default=Path("sensor_data"))
            leaf.add_argument("--split-duration", type=_split_duration, default=60, metavar="SEC")
            leaf.add_argument("--dry-run", action="store_true", help="print the command without starting ROS")
            leaf.set_defaults(handler=record)
            continue
        source = leaf.add_mutually_exclusive_group()
        source.add_argument("--duration", type=_positive, metavar="SEC", help="live observation time (default: 10)")
        source.add_argument("--bag", type=Path, metavar="PATH", help="read a ROS1 bag file/directory or ROS2 bag directory")
        leaf.add_argument("--json", type=Path, metavar="PATH", help="write the complete JSON report")
        leaf.add_argument("--reset-ms", type=_positive, default=1000, metavar="MS",
                          help="minimum backward jump classified as a reset (default: 1000)")
        if name == "timing":
            leaf.add_argument("--gap-ms", type=_milliseconds, nargs="+", default=[], metavar="MS",
                              help="report source and reception gaps exceeding each threshold")
            leaf.add_argument("--compare-clock", action="store_true",
                              help="compare source and receive wall times on a verified common Unix clock")
        else:
            leaf.add_argument("--main-topic", metavar="TOPIC", help="manual reference key or ROS topic name")
            leaf.add_argument("--max-offset-ms", type=_milliseconds, metavar="MS",
                              help="manual symmetric window (default: 50); pipeline uses DAG settings")
        leaf.set_defaults(handler=diagnose)


def diagnose(args: argparse.Namespace) -> int:
    from data_collect_dag.ros_observe import interruption, load_tool_config, read_bag, read_live, select_topics, topic_key
    from data_collect_dag.sync_report import SyncRule, pipeline_rules, report_sync
    from data_collect_dag.timing_report import report_timing

    config = load_tool_config(args.config)
    pipeline = _pipeline(config, args.pipeline)
    keys = select_topics(config, pipeline, args.topic)
    if args.ros_tool == "sync":
        if pipeline:
            if args.main_topic is not None or args.max_offset_ms is not None:
                raise ValueError("--pipeline uses its DAG reference and windows; omit manual sync options")
            base = pipeline.main_source
            rules, unsupported = pipeline_rules(pipeline)
            if not rules and not unsupported:
                raise ValueError(f"pipeline {pipeline.name} has no time_sync or multi_time_sync nodes")
        else:
            if args.main_topic is None:
                raise ValueError("manual sync requires --main-topic or choose --pipeline")
            base = topic_key(config, args.main_topic)
            limit = int((50 if args.max_offset_ms is None else args.max_offset_ms) * 1e6)
            rules = [SyncRule("manual", key, base, None, "nearest", -limit, limit, True)
                     for key in keys if key != base]
            unsupported = []
            if not rules:
                raise ValueError("select at least one sensor other than the reference")
        keys = list(dict.fromkeys([base, *(rule.sensor for rule in rules)]))
    topics = [config.topics[key] for key in keys]
    with interruption() as requested:
        capture = read_bag(args.bag.expanduser(), topics, requested) if args.bag else read_live(
            topics, args.duration or 10.0, requested)
        if args.ros_tool == "timing":
            report = report_timing(capture, pipeline, args.gap_ms, args.reset_ms, args.compare_clock)
        else:
            report = report_sync(capture, base, rules, unsupported, args.reset_ms)
        report.update(config=str(config.config_path), bag=str(args.bag.expanduser()) if args.bag else None,
                      pipeline=args.pipeline, requested_live_sec=None if args.bag else args.duration or 10.0)
        print_report(report, args.ros_tool)
        if args.json:
            path = args.json.expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    return 128 + requested[0] if requested else 3 if report["status"] == "attention" else 0


def _pipeline(config: AppConfig, name: Optional[str]) -> Optional[PipelineDefinition]:
    if name is None:
        return None
    if name not in config.pipelines:
        raise ValueError(f"unknown pipeline {name!r}; available: {', '.join(config.pipelines)}")
    return config.pipelines[name]


def _number(value, places=3) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def _metrics(stats: dict) -> str:
    return " ".join(f"{key}={_number(value)}" for key, value in stats.items())


def print_report(report: dict, tool: str) -> None:
    print(f"{tool}: {report['status']} ({report['mode']}); intervals: {report['receive_interval_basis']}")
    for key, row in report["topics"].items():
        qos = row["configured_qos"]
        print(f"{key} ({row['topic']}, {row['msg_type']}; "
              f"{qos['reliability']}/{qos['durability']} depth={qos['depth']}): {row['status']}, "
              f"{row['messages']} received, {row['valid_source_timestamps']} valid")
        for reason, count in row["timestamp_errors"].items():
            print(f"  {count} invalid: {reason}")
        if tool != "timing":
            continue
        print(f"  Source ns: {row['first_source_ns']} .. {row['last_source_ns']}; "
              f"observed {_number(row['observed_sec'])} s; "
              f"source/receive Hz {_number(row['source_hz'])}/{_number(row['receive_hz'])}")
        print(f"  Source interval ms  {_metrics(row['source_interval_ms'])}")
        print(f"  Receive interval ms {_metrics(row['receive_interval_ms'])}")
        print(f"  Duplicate {row['duplicates']}, out of order {row['out_of_order']}, resets {row['resets']}, "
              f"receive clock backwards {row['receive_clock_backwards']}")
        for label, field in (("Source", "source_thresholds"), ("Receive", "receive_thresholds")):
            if row[field]:
                intervals = ", ".join(
                    f">{item['threshold_ms']:g} ms: {item['count']} ({_percent(item['ratio'])})" for item in row[field]
                )
                print(f"  {label} interval thresholds: {intervals}")
        if row["receive_minus_source"] is not None:
            offset = row["receive_minus_source"]
            print(f"  Receive minus source ms ({offset['count']} comparable, {offset['skipped_incompatible']} skipped): "
                  f"{_metrics(offset['stats_ms'])}")
    if tool == "sync":
        print("Retrospective source-time matching")
        for relation in report["relations"]:
            print(f"  {relation['reference']} -> {relation['sensor']} [{relation['node']}]"
                  f" {relation['strategy']} {'required' if relation['required'] else 'optional'}"
                  f" window={relation['window_ms']} ms: {relation['matched']}/{relation['reference_count']}"
                  f" ({_percent(relation['match_ratio'])}), {relation['unmatched']} unmatched, "
                  f"{relation['blocked_by_upstream']} blocked, {relation['out_of_window']} outside "
                  f"({_percent(relation['out_of_window_ratio'])}), {relation['reused_observations']} reused"
                  f" ({relation['status']})")
            print(f"    Signed ms   {_metrics(relation['signed_offset_ms'])}")
            print(f"    Absolute ms {_metrics(relation['absolute_offset_ms'])}")
        for problem in report["unsupported"]:
            print(f"  Unsupported: {problem}")
        if report["clock_reset_topics"]:
            print("  Matching omitted for reset clocks: " + ", ".join(report["clock_reset_topics"]))
        print(f"  Complete required groups: {report['complete_groups']}/{report['root_count']} "
              f"({_percent(report['complete_group_ratio'])})")


def _percent(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{100 * value:.1f}%"


def record(args: argparse.Namespace) -> int:
    from data_collect_dag.ros_env import import_ros_module
    from data_collect_dag.ros_observe import load_tool_config, select_topics

    config = load_tool_config(args.config)
    keys = select_topics(config, _pipeline(config, args.pipeline), args.topic)
    names = dict.fromkeys(config.topics[key].topic for key in keys)
    output = args.output.expanduser()
    command = ["ros2", "bag", "record", "--storage", "sqlite3", "--node-name", f"dcd_record_{uuid4().hex}",
               "--output", str(output), "--max-bag-duration", str(args.split_duration), *names]
    if config.ros_version == 1:
        from data_collect_dag.ros1_observe import record_command
        command = record_command(output, args.split_duration, names)
    print(shlex.join(command), flush=True)
    if args.dry_run:
        return 0
    if output.exists() or output.is_symlink():
        raise ValueError(f"bag output already exists: {output}")
    from data_collect_dag.ros_env import validate_runtime
    validate_runtime(config.ros_version)
    if config.ros_version == 1:
        from data_collect_dag.ros1_messages import import_rospy
        import_rospy()
        output.mkdir(parents=True)
    else:
        import_ros_module("ros2bag")
    code = run_child(command)
    if code != 0:
        return code if code > 0 else 128 - code
    if config.ros_version == 1:
        from data_collect_dag.ros1_observe import verify_bag
        verify_bag(output)
    else:
        _verify_bag(output)
    return 0


def _verify_bag(output: Path) -> None:
    import yaml

    path = output / "metadata.yaml"
    if not path.is_file():
        raise RuntimeError(f"recording did not write metadata.yaml: {output}")
    metadata = yaml.safe_load(path.read_text(encoding="utf-8"))["rosbag2_bagfile_information"]
    files = metadata.get("relative_file_paths", [])
    if not files or not all((output / name).is_file() for name in files):
        raise RuntimeError(f"recording is missing its indexed bag files: {output}")
    if not metadata.get("message_count"):
        raise RuntimeError(f"recording contains no messages: {output}")


def run_child(command: list[str]) -> int:
    from data_collect_dag.ros_observe import interruption

    with interruption() as received:
        child = subprocess.Popen(command, start_new_session=True)
        try:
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
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)

def add_continuity_arguments(parser):
    for name, default, description in (
        ("min-scene-sec", 1, "minimum RAW scene source-time span in seconds; 0 permits short scenes"),
        ("max-scene-sec", 10, "maximum RAW scene source-time span in seconds"),
        ("max-frame-gap-ms", 2000, "split RAW scenes when valid main-frame gaps exceed this many milliseconds"),
        ("max-pose-gap-ms", 150, "maximum RAW pose source-time gap in milliseconds"),
        ("pose-padding-ms", 80, "RAW pose coverage padding in milliseconds"),
    ):
        parser.add_argument("--" + name, type=float, default=default,
                            help=description + " (default: %(default)s)")
