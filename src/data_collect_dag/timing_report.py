"""Timing statistics calculated from observations in receive order."""

from __future__ import annotations

from dataclasses import asdict
import heapq
import math
import statistics
from typing import Iterable, List, NamedTuple, Optional, Tuple

from data_collect_dag.models import PipelineDefinition
from data_collect_dag.ros_observe import Capture, Observation, Stream


class Continuity(NamedTuple):
    intervals: List[Tuple[int, int, int]]
    duplicates: int
    reordered: int
    resets: int


def source_continuity(observations: Iterable[Observation], reset_ns: int) -> Continuity:
    intervals = []
    duplicates = reordered = resets = 0
    anchor = previous = None
    interrupted = False
    for row in observations:
        stamp = row.source_ns
        if stamp is None:
            interrupted = True
        elif anchor is None:
            anchor, interrupted = stamp, False
        elif stamp == previous or stamp == anchor:
            duplicates += 1
        elif anchor - stamp >= reset_ns:
            resets += 1
            anchor, interrupted = stamp, False
        elif stamp < anchor:
            reordered += 1
        else:
            if not interrupted:
                intervals.append((stamp - anchor, anchor, stamp))
            anchor, interrupted = stamp, False
        previous = stamp
    return Continuity(intervals, duplicates, reordered, resets)


def interval_stats_ns(values: Iterable[int]) -> dict:
    ordered = sorted(values)
    if not ordered:
        return dict.fromkeys(("min", "mean", "p50", "p95", "p99", "max"))
    count = len(ordered)
    return {
        "min": ordered[0] / 1e6, "mean": (sum(ordered) / count) / 1e6,
        "p50": statistics.median(ordered) / 1e6,
        "p95": ordered[math.ceil(count * .95) - 1] / 1e6,
        "p99": ordered[math.ceil(count * .99) - 1] / 1e6,
        "max": ordered[-1] / 1e6,
    }


def threshold_counts(intervals: List[int], thresholds: List[float]) -> list:
    return [
        {"threshold_ms": limit, "count": count, "ratio": count / len(intervals) if intervals else None}
        for limit in thresholds
        for count in [sum(delta > limit * 1e6 for delta in intervals)]
    ]


def pipeline_thresholds(pipeline: Optional[PipelineDefinition], key: str) -> List[float]:
    if pipeline is None:
        return []
    recorders = [node for node in pipeline.nodes_by_id.values() if node.node_type == "record_group"]
    limits = []
    if pipeline.continuity and (key == pipeline.main_source or any(key in node.config["sources"] for node in recorders)):
        limits.append(pipeline.continuity.max_gap_ms)
    limits.extend(float(node.config.get("pose_max_gap_ms", 30)) for node in recorders
                  if node.config.get("pose_source") == key)
    return limits


def describe_capture(capture: Capture) -> dict:
    return {
        "mode": capture.mode, "elapsed_sec": capture.elapsed_sec,
        "receive_time_basis": "callback_wall_clock" if capture.mode == "live" else "bag_record_timestamp",
        "receive_interval_basis": "callback_monotonic_clock" if capture.mode == "live" else "bag_record_timestamp",
        "interrupted_by": capture.interrupted_by,
    }


def describe_stream(stream: Stream) -> dict:
    return {
        "topic_key": stream.topic.topic_key, "topic": stream.topic.topic, "msg_type": stream.topic.msg_type,
        "configured_qos": asdict(stream.topic.qos), "status": stream.status,
        "messages": len(stream.observations),
        "valid_source_timestamps": sum(row.source_ns is not None for row in stream.observations),
        "timestamp_errors": dict(stream.timestamp_errors),
    }


def report_timing(capture: Capture, pipeline: Optional[PipelineDefinition], thresholds: List[float],
                  reset_ms: float, compare_clock: bool) -> dict:
    topics = {}
    for key, stream in capture.streams.items():
        samples = stream.observations
        valid = [row.source_ns for row in samples if row.source_ns is not None]
        continuity = source_continuity(samples, math.ceil(reset_ms * 1e6))
        source_intervals = [item[0] for item in continuity.intervals]
        receive_deltas = [b.interval_clock_ns - a.interval_clock_ns for a, b in zip(samples, samples[1:])]
        receive_intervals = [delta for delta in receive_deltas if delta >= 0]
        limits = sorted(set(thresholds + pipeline_thresholds(pipeline, key)))
        source_gaps = threshold_counts(source_intervals, limits)
        receive_gaps = threshold_counts(receive_intervals, limits)
        offset = None
        if compare_clock:
            # Epoch magnitude only rules out obvious incompatibility. The caller
            # asserts the clocks share a time basis.
            epoch_floor_ns = 946_684_800 * 10**9
            pairs = [row.receive_ns - row.source_ns for row in samples
                     if row.source_ns is not None and min(row.receive_ns, row.source_ns) >= epoch_floor_ns]
            offset = {"count": len(pairs), "skipped_incompatible": len(valid) - len(pairs),
                      "stats_ms": interval_stats_ns(pairs)}
        attention = (not source_intervals or len(valid) != len(samples) or continuity.duplicates or continuity.reordered
                     or continuity.resets or len(receive_intervals) != len(receive_deltas)
                     or any(row["count"] for row in source_gaps + receive_gaps)
                     or (offset is not None and (not offset["count"] or offset["skipped_incompatible"])))
        topics[key] = {
            **describe_stream(stream), "result": "attention" if attention else "ok",
            "invalid_source_timestamps": len(samples) - len(valid),
            "first_source_ns": valid[0] if valid else None, "last_source_ns": valid[-1] if valid else None,
            "observed_sec": (samples[-1].interval_clock_ns - samples[0].interval_clock_ns) / 1e9 if samples else None,
            "source_hz": 1e9 * len(source_intervals) / sum(source_intervals) if source_intervals else None,
            "receive_hz": 1e9 * len(receive_intervals) / sum(receive_intervals) if sum(receive_intervals) else None,
            "source_interval_count": len(source_intervals), "receive_interval_count": len(receive_intervals),
            "source_interval_ms": interval_stats_ns(source_intervals),
            "receive_interval_ms": interval_stats_ns(receive_intervals),
            "duplicates": continuity.duplicates, "out_of_order": continuity.reordered, "resets": continuity.resets,
            "receive_clock_backwards": len(receive_deltas) - len(receive_intervals),
            "source_thresholds": source_gaps, "receive_thresholds": receive_gaps,
            "largest_source_intervals": [
                {"before_ns": before, "after_ns": after, "gap_ms": gap / 1e6}
                for gap, before, after in heapq.nlargest(5, continuity.intervals)
            ],
            "receive_minus_source": offset,
        }
    return {
        **describe_capture(capture), "pipeline": pipeline.name if pipeline else None,
        "reset_threshold_ms": reset_ms, "topics": topics,
        "status": "attention" if any(row["result"] == "attention" for row in topics.values()) else "ok",
    }
