"""Retrospective source-time matching along configured DAG dependencies."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from data_collect_dag.topology import TopologicalSorter
import math
from typing import Dict, List, Optional, Tuple

from data_collect_dag.models import PipelineDefinition
from data_collect_dag.ros_observe import Capture
from data_collect_dag.sync_window import offset_bounds, offset_distance
from data_collect_dag.timing_report import describe_capture, describe_stream, interval_stats_ns, source_continuity


RuleKey = Tuple[str, str]


@dataclass
class SyncRule:
    node: str
    sensor: str
    reference: str
    parent: Optional[RuleKey]
    strategy: str
    low_ns: int
    high_ns: int
    required: bool

    @property
    def key(self) -> RuleKey:
        return self.node, self.sensor


def pipeline_rules(pipeline: PipelineDefinition) -> Tuple[List[SyncRule], List[str]]:
    rules: List[SyncRule] = []
    unsupported: List[str] = []
    ancestors: Dict[str, set] = {}
    producers: Dict[str, List[Tuple[str, Optional[SyncRule]]]] = {}
    dependencies = {key: pipeline.predecessors.get(key, []) for key in pipeline.nodes_by_id}
    for node_id in TopologicalSorter(dependencies).static_order():
        node = pipeline.nodes_by_id[node_id]
        parents = pipeline.predecessors.get(node_id, [])
        upstream = ancestors[node_id] = set(parents).union(*(ancestors[parent] for parent in parents))
        if node.node_type not in {"time_sync", "multi_time_sync"}:
            for output in node.outputs.values():
                producers.setdefault(output, []).append((node_id, None))
            continue

        single = node.node_type == "time_sync"
        sources = [node.config["source"]] if single else node.config.get("sources") or []
        ref_input = node.inputs.get("reference_frame")
        candidates = [rule for producer, rule in producers.get(ref_input, []) if producer in upstream]
        if ref_input == "main_frame" and not candidates:
            parent, reference = None, pipeline.main_source
        elif len(candidates) == 1 and candidates[0] is not None and ref_input != "main_frame":
            parent, reference = candidates[0].key, candidates[0].sensor
        else:
            parent, reference = None, None
            unsupported.append(f"{node_id}: cannot resolve reference_frame={ref_input!r} to one upstream sync output")
        strategy = node.config.get("strategy", "nearest")
        try:
            window = node.config if single else {
                "strategy": strategy, "max_time_diff_ms": node.config.get("max_time_diff_ms", 50.0),
            }
            bounds = offset_bounds(window)
            if strategy not in {"nearest", "latest_before"} or bounds[0] > bounds[1]:
                raise ValueError("invalid strategy or window")
        except (ValueError, TypeError, OverflowError, KeyError) as exc:
            unsupported.append(f"{node_id}: unsupported synchronization settings: {exc}")
            reference = None
        for source in sources:
            output = node.outputs.get("matched_frame") if single else node.outputs.get(source, source)
            rule = None
            if reference is not None:
                rule = SyncRule(node_id, source, reference, parent, strategy, *bounds, bool(node.config.get("required", False)))
                rules.append(rule)
            if output:
                producers.setdefault(output, []).append((node_id, rule))
    return rules, unsupported


def find_match(stamps: List[int], reference: int, rule: SyncRule) -> Optional[int]:
    low, high = reference + rule.low_ns, reference + rule.high_ns
    pos = bisect_left(stamps, max(low, min(reference, high)))
    candidates = stamps[max(0, pos - 1):pos + 1]
    eligible = [stamp for stamp in candidates if offset_distance(stamp - reference, rule.low_ns, rule.high_ns) is not None]
    if rule.strategy == "latest_before":
        # Include an exact timestamp and take the latest eligible sample.
        return max(eligible, default=None)
    return min(eligible, key=lambda stamp: (abs(stamp - reference), stamp), default=None)


def report_sync(capture: Capture, base: str, rules: List[SyncRule], unsupported: List[str],
                reset_ms: float) -> dict:
    observations = {key: stream.observations for key, stream in capture.streams.items()}
    reset_topics = {
        key for key, rows in observations.items() if source_continuity(rows, math.ceil(reset_ms * 1e6)).resets
    }
    stamps = {key: sorted(row.source_ns for row in rows if row.source_ns is not None)
              for key, rows in observations.items()}
    roots = [row.source_ns for row in observations[base] if row.source_ns is not None]
    selected: Dict[RuleKey, List[Optional[int]]] = {}
    summaries = []
    for rule in rules:
        sensor = stamps[rule.sensor]
        reference = roots if rule.parent is None else selected[rule.parent]
        comparable = not reset_topics.intersection({rule.reference, rule.sensor})
        matches = [find_match(sensor, stamp, rule) if stamp is not None and comparable else None
                   for stamp in reference]
        selected[rule.key] = matches
        offsets = [match - source for source, match in zip(reference, matches) if match is not None]
        matched = len(offsets)
        eligible = sum(stamp is not None for stamp in reference)
        outside = eligible - matched if sensor and comparable else 0
        summaries.append({
            "node": rule.node, "reference": rule.reference, "sensor": rule.sensor,
            "parent_node": rule.parent[0] if rule.parent else None, "strategy": rule.strategy, "required": rule.required,
            "window_ms": [rule.low_ns / 1e6, rule.high_ns / 1e6],
            "reference_count": eligible, "blocked_by_upstream": len(reference) - eligible,
            "matched": matched, "unmatched": eligible - matched, "match_ratio": matched / eligible if eligible else None,
            "out_of_window": outside, "out_of_window_ratio": outside / eligible if eligible and comparable and sensor else None,
            "reused_observations": sum(count - 1 for count in Counter(v for v in matches if v is not None).values()),
            "signed_offset_ms": interval_stats_ns(offsets), "absolute_offset_ms": interval_stats_ns(abs(v) for v in offsets),
            "status": "clock_reset" if not comparable else "no_sensor_source_timestamps" if not sensor else
                      "no_reference" if not eligible else "unmatched" if eligible != matched else "ok",
        })
    required = [selected[rule.key] for rule in rules if rule.required]
    complete = sum(all(value is not None for value in group) for group in zip(*required)) if required else None
    known_complete = complete is not None and bool(roots) and not unsupported
    return {
        **describe_capture(capture), "analysis": "retrospective_source_timestamps", "main_topic_key": base,
        "root_count": len(roots), "relations": summaries, "unsupported": unsupported,
        "reset_threshold_ms": reset_ms, "clock_reset_topics": sorted(reset_topics),
        "topics": {key: describe_stream(stream) for key, stream in capture.streams.items()},
        "complete_groups": complete if known_complete else None,
        "complete_group_ratio": complete / len(roots) if known_complete else None,
        "status": "attention" if (not roots or unsupported or not rules or reset_topics
                                  or any(row["status"] != "ok" for row in summaries)
                                  or any(stream.timestamp_errors for stream in capture.streams.values())) else "ok",
    }
