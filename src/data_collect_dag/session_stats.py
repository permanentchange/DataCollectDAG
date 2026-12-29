"""Offline statistics for a DataCollectDAG RAW session."""
from __future__ import annotations

import csv
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_catalog(path: Path, warnings: List[str]) -> Dict[str, dict]:
    rows = {}
    if not path.is_file():
        warnings.append("recordings.jsonl is missing")
        return rows
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("record must be a JSON object")
                token = str(row.get("token") or "")
                if not token:
                    raise ValueError("missing recording token")
                rows[token] = row
            except (ValueError, TypeError) as exc:
                warnings.append(f"recordings.jsonl line {line_number}: {exc}")
    return rows


def _percentile(values: List[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile / 100.0
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


def _interval_report(timestamps: List[int], threshold_ms: Optional[float] = None) -> Tuple[dict, List[float]]:
    positive = []
    duplicate = 0
    backwards = 0
    gaps = 0
    for previous, current in zip(timestamps, timestamps[1:]):
        delta_ms = (current - previous) / 1e6
        if delta_ms == 0:
            duplicate += 1
        elif delta_ms < 0:
            backwards += 1
        else:
            positive.append(delta_ms)
            if threshold_ms is not None and delta_ms > threshold_ms:
                gaps += 1
    report = {
        "interval_count": len(timestamps) - 1 if timestamps else 0,
        "positive_interval_count": len(positive),
        "min_ms": min(positive) if positive else None,
        "mean_ms": sum(positive) / len(positive) if positive else None,
        "median_ms": _percentile(positive, 50),
        "p95_ms": _percentile(positive, 95),
        "p99_ms": _percentile(positive, 99),
        "max_ms": max(positive) if positive else None,
        "duplicates": duplicate,
        "out_of_order": backwards,
    }
    if threshold_ms is not None:
        report["gap_threshold_ms"] = threshold_ms
        report["gaps_over_threshold"] = gaps
    return report, positive


def _read_index(path: Path, warnings: List[str], token: str) -> Tuple[List[int], int]:
    timestamps = []
    count = 0
    if not path.is_file():
        warnings.append(f"{token}: index.jsonl is missing")
        return timestamps, count
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                timestamps.append(int(row["reference_timestamp_ns"]))
                count += 1
            except (ValueError, TypeError, KeyError) as exc:
                warnings.append(f"{token}: index.jsonl line {line_number}: {exc}")
    return timestamps, count


def _read_poses(path: Path, warnings: List[str], token: str) -> Tuple[List[int], int]:
    timestamps = []
    segment_changes = 0
    previous_segment = None
    if not path.is_file():
        warnings.append(f"{token}: odom.csv is missing")
        return timestamps, segment_changes
    with path.open(newline="", encoding="utf-8") as stream:
        for line_number, row in enumerate(csv.DictReader(stream), 2):
            try:
                timestamps.append(int(row["timestamp_ns"]))
                segment = int(row["pose_segment"]) if row.get("pose_segment") not in (None, "") else None
                if previous_segment is not None and segment is not None and segment != previous_segment:
                    segment_changes += 1
                if segment is not None:
                    previous_segment = segment
            except (ValueError, TypeError, KeyError) as exc:
                warnings.append(f"{token}: odom.csv line {line_number}: {exc}")
    return timestamps, segment_changes


def _load_recording(directory: Path, catalog: Dict[str, dict], warnings: List[str],
                    frame_gap_ms: Optional[float], pose_gap_ms: Optional[float]) -> dict:
    token = directory.name
    meta_path = directory / "recording_meta.json"
    meta = {}
    if meta_path.is_file():
        try:
            meta = _read_json(meta_path)
            if not isinstance(meta, dict):
                raise ValueError("recording metadata must be a JSON object")
            token = str(meta.get("token") or token)
        except (OSError, ValueError, TypeError) as exc:
            warnings.append(f"{directory.name}: cannot read recording_meta.json: {exc}")
    if not meta and token in catalog:
        meta = catalog[token]
    elif token in catalog and meta:
        # The catalog is written only after a recording is finalized. Prefer
        # the catalog snapshot if a crash left the per-recording metadata stale.
        if catalog[token].get("closed") is True:
            meta = catalog[token]

    frame_timestamps, index_count = _read_index(directory / "index.jsonl", warnings, token)
    pose_timestamps, segment_changes = _read_poses(directory / "odom.csv", warnings, token)
    frame_intervals, frame_positive = _interval_report(frame_timestamps, frame_gap_ms)
    pose_intervals, pose_positive = _interval_report(pose_timestamps, pose_gap_ms)

    start_ns = meta.get("start_timestamp_ns")
    end_ns = meta.get("end_timestamp_ns")
    try:
        start_ns = int(start_ns) if start_ns not in (None, "") else (frame_timestamps[0] if frame_timestamps else None)
        end_ns = int(end_ns) if end_ns not in (None, "") else (frame_timestamps[-1] if frame_timestamps else None)
    except (ValueError, TypeError):
        warnings.append(f"{token}: invalid start/end timestamp in recording metadata")
        start_ns = frame_timestamps[0] if frame_timestamps else None
        end_ns = frame_timestamps[-1] if frame_timestamps else None
    duration = meta.get("duration_sec")
    if duration is None and start_ns is not None and end_ns is not None:
        duration = max(0.0, (end_ns - start_ns) / 1e9)
    try:
        duration = float(duration) if duration is not None else 0.0
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("invalid duration")
    except (ValueError, TypeError):
        warnings.append(f"{token}: invalid duration_sec")
        duration = 0.0

    saved_meta = meta.get("saved")
    poses_meta = meta.get("poses")
    try:
        saved = int(saved_meta) if saved_meta is not None else index_count
    except (ValueError, TypeError):
        warnings.append(f"{token}: invalid saved count in recording metadata")
        saved = index_count
    try:
        poses = int(poses_meta) if poses_meta is not None else len(pose_timestamps)
    except (ValueError, TypeError):
        warnings.append(f"{token}: invalid poses count in recording metadata")
        poses = len(pose_timestamps)
    if saved != index_count:
        warnings.append(f"{token}: saved count {saved} differs from index count {index_count}")
    if poses != len(pose_timestamps):
        warnings.append(f"{token}: poses count {poses} differs from odom.csv rows {len(pose_timestamps)}")
    if not meta_path.is_file() and token not in catalog:
        warnings.append(f"{token}: recording_meta.json is missing")

    return {
        "token": token,
        "directory": str(directory),
        "closed": meta.get("closed"),
        "end_reason": meta.get("end_reason"),
        "error": meta.get("error"),
        "meets_target": meta.get("meets_target"),
        "saved": saved,
        "index_frames": index_count,
        "poses": poses,
        "odom_rows": len(pose_timestamps),
        "start_timestamp_ns": str(start_ns) if start_ns is not None else None,
        "end_timestamp_ns": str(end_ns) if end_ns is not None else None,
        "duration_sec": duration,
        "frame_intervals_ms": frame_intervals,
        "pose_intervals_ms": pose_intervals,
        "pose_segment_changes": segment_changes,
        "_frame_intervals_ms": frame_positive,
        "_pose_intervals_ms": pose_positive,
    }


def _combine_intervals(rows: Iterable[dict], field: str, threshold_ms: Optional[float]) -> dict:
    positive = []
    duplicates = 0
    backwards = 0
    gaps = 0
    for row in rows:
        stats = row[field]
        duplicates += stats["duplicates"]
        backwards += stats["out_of_order"]
        gaps += stats.get("gaps_over_threshold", 0)
        positive.extend(row.get("_" + field, []))
    result = {
        "interval_count": sum(row[field]["interval_count"] for row in rows),
        "positive_interval_count": len(positive),
        "min_ms": min(positive) if positive else None,
        "mean_ms": sum(positive) / len(positive) if positive else None,
        "median_ms": _percentile(positive, 50),
        "p95_ms": _percentile(positive, 95),
        "p99_ms": _percentile(positive, 99),
        "max_ms": max(positive) if positive else None,
        "duplicates": duplicates,
        "out_of_order": backwards,
    }
    if threshold_ms is not None:
        result["gap_threshold_ms"] = threshold_ms
        result["gaps_over_threshold"] = gaps
    return result


def analyze_session(source: Path, frame_gap_ms: Optional[float] = None,
                    pose_gap_ms: Optional[float] = None) -> dict:
    """Analyze every recording in a session without modifying its files."""
    source = source.expanduser().resolve()
    root = source / "raw_recordings" if (source / "raw_recordings").is_dir() else source
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"RAW session manifest not found: {manifest_path}")
    try:
        manifest = _read_json(manifest_path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read RAW manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("RAW manifest must be a JSON object")
    if manifest.get("format_version") != 2:
        raise ValueError(f"unsupported RAW manifest format_version: {manifest.get('format_version')!r}")
    recording_config = manifest.get("recording")
    if not isinstance(recording_config, dict):
        raise ValueError("RAW manifest is missing its recording description")

    warnings: List[str] = []
    catalog = _read_catalog(root / "recordings.jsonl", warnings)
    directories = sorted(
        path for path in root.iterdir()
        if path.is_dir() and path.name != ".pending"
        and ((path / "recording_meta.json").is_file() or (path / "index.jsonl").is_file())
    )
    # Include catalog entries whose directory exists even if its metadata file
    # was lost; do not synthesize recordings for directories with no raw data.
    known = {path.name for path in directories}
    for token in catalog:
        candidate = root / token
        if token not in known and candidate.is_dir():
            directories.append(candidate)
    directories.sort()

    recordings = []
    for directory in directories:
        recordings.append(_load_recording(
            directory, catalog, warnings, frame_gap_ms, pose_gap_ms
        ))
    for token in catalog:
        if not (root / token).is_dir():
            warnings.append(f"{token}: catalog entry has no recording directory")

    recordings.sort(key=lambda row: (
        int(row["start_timestamp_ns"]) if row["start_timestamp_ns"] is not None else 2**63,
        row["token"],
    ))
    starts = [int(row["start_timestamp_ns"]) for row in recordings if row["start_timestamp_ns"] is not None]
    ends = [int(row["end_timestamp_ns"]) for row in recordings if row["end_timestamp_ns"] is not None]
    durations = [row["duration_sec"] for row in recordings]
    total_duration = sum(durations)
    wall_span = (max(ends) - min(starts)) / 1e9 if starts and ends else 0.0

    gap_values = []
    overlaps = 0
    previous_end = None
    for row in recordings:
        if row["start_timestamp_ns"] is None or row["end_timestamp_ns"] is None:
            continue
        start = int(row["start_timestamp_ns"])
        end = int(row["end_timestamp_ns"])
        if previous_end is not None:
            gap = (start - previous_end) / 1e9
            if gap > 0:
                gap_values.append(gap)
            elif gap < 0:
                overlaps += 1
        previous_end = max(previous_end or end, end)

    end_reasons = Counter(row["end_reason"] or "unknown" for row in recordings)
    frame_rows = []
    pose_rows = []
    total_saved = total_index = total_poses = total_odom = 0
    total_pose_segment_changes = 0
    closed_count = target_count = error_count = incomplete_count = 0
    for row in recordings:
        total_saved += row["saved"]
        total_index += row["index_frames"]
        total_poses += row["poses"]
        total_odom += row["odom_rows"]
        total_pose_segment_changes += row["pose_segment_changes"]
        closed_count += row["closed"] is True
        target_count += row["meets_target"] is True
        error_count += bool(row["error"])
        incomplete_count += row["closed"] is False
        frame_rows.append({
            "frame_intervals_ms": row["frame_intervals_ms"],
            "_frame_intervals_ms": row["_frame_intervals_ms"],
        })
        pose_rows.append({
            "pose_intervals_ms": row["pose_intervals_ms"],
            "_pose_intervals_ms": row["_pose_intervals_ms"],
        })

    frame_intervals = _combine_intervals(frame_rows, "frame_intervals_ms", frame_gap_ms)
    pose_intervals = _combine_intervals(pose_rows, "pose_intervals_ms", pose_gap_ms)
    frame_rate_hz = 1000.0 / frame_intervals["mean_ms"] if frame_intervals["mean_ms"] else None
    pose_rate_hz = 1000.0 / pose_intervals["mean_ms"] if pose_intervals["mean_ms"] else None
    duration_stats = {
        "min_sec": min(durations) if durations else None,
        "mean_sec": total_duration / len(durations) if durations else None,
        "median_sec": _percentile(durations, 50),
        "p95_sec": _percentile(durations, 95),
        "max_sec": max(durations) if durations else None,
    }
    # Keep the JSON report compact and deterministic; private aggregation
    # arrays are not part of the public output.
    for row in recordings:
        row.pop("_frame_intervals_ms", None)
        row.pop("_pose_intervals_ms", None)

    if recording_config.get("pose_file"):
        shared = root / recording_config["pose_file"]
        pose_timestamps, total_pose_segment_changes = _read_poses(shared, warnings, "session")
        total_poses = total_odom = len(pose_timestamps)
        pose_intervals, _ = _interval_report(pose_timestamps, pose_gap_ms)
        pose_rate_hz = 1000.0 / pose_intervals["mean_ms"] if pose_intervals["mean_ms"] else None
    session_dir = root.parent if root.name == "raw_recordings" else root
    return {
        "session": str(session_dir),
        "raw_recordings": str(root),
        "pipeline": manifest.get("pipeline"),
        "main_source": manifest.get("main_source"),
        "pose_source": recording_config.get("pose_source"),
        "camera_count": len(recording_config.get("cameras", [])),
        "lidar_count": len(recording_config.get("lidars", [])),
        "recording_count": len(recordings),
        "closed_recordings": closed_count,
        "incomplete_recordings": incomplete_count,
        "target_met_recordings": target_count,
        "error_recordings": error_count,
        "catalog_entries": len(catalog),
        "samples_saved": total_saved,
        "indexed_frames": total_index,
        "poses_saved": total_poses,
        "odom_rows": total_odom,
        "pose_segment_changes": total_pose_segment_changes,
        "continuous_duration_sec": total_duration,
        "wall_clock_span_sec": wall_span,
        "inter_recording_gaps": {
            "count": len(gap_values),
            "total_sec": sum(gap_values),
            "max_sec": max(gap_values) if gap_values else None,
            "overlaps": overlaps,
        },
        "recording_duration_sec": duration_stats,
        "frame_intervals_ms": frame_intervals,
        "pose_intervals_ms": pose_intervals,
        "average_frame_rate_hz": frame_rate_hz,
        "average_pose_rate_hz": pose_rate_hz,
        "end_reasons": dict(sorted(end_reasons.items())),
        "warnings": warnings,
        "recordings": recordings,
    }


def _number(value: Optional[float], places: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def _local_time(value: Optional[str]) -> str:
    if value is None:
        return "-"
    try:
        stamp = int(value) / 1e9
        return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="milliseconds")
    except (ValueError, OverflowError, OSError):
        return "-"


def _interval_line(label: str, row: dict) -> str:
    return (
        f"{label}: n={row['positive_interval_count']} "
        f"min/mean/p50/p95/p99/max(ms)="
        f"{_number(row['min_ms'])}/{_number(row['mean_ms'])}/"
        f"{_number(row['median_ms'])}/{_number(row['p95_ms'])}/"
        f"{_number(row['p99_ms'])}/{_number(row['max_ms'])}; "
        f"duplicate={row['duplicates']} out_of_order={row['out_of_order']}"
        + (f" gaps>{row['gap_threshold_ms']:g}ms={row['gaps_over_threshold']}"
           if "gap_threshold_ms" in row else "")
    )


def format_session_report(report: dict, summary_only: bool = False) -> str:
    lines = [
        f"Session: {report['session']}",
        f"Pipeline: {report['pipeline']} | main={report['main_source']} | pose={report['pose_source']}",
        f"Sensors: cameras={report['camera_count']} lidars={report['lidar_count']}",
        (f"Recordings: {report['recording_count']} total | closed={report['closed_recordings']} "
         f"incomplete={report['incomplete_recordings']} target_met={report['target_met_recordings']} "
         f"errors={report['error_recordings']}"),
        (f"Samples: saved={report['samples_saved']} index={report['indexed_frames']} | "
         f"poses: saved={report['poses_saved']} odom.csv={report['odom_rows']}"),
        (f"Duration: continuous_sum={report['continuous_duration_sec']:.3f}s "
         f"wall_span={report['wall_clock_span_sec']:.3f}s"),
        (f"Inter-recording gaps: count={report['inter_recording_gaps']['count']} "
         f"total={report['inter_recording_gaps']['total_sec']:.3f}s "
         f"max={_number(report['inter_recording_gaps']['max_sec'])}s "
         f"overlaps={report['inter_recording_gaps']['overlaps']}"),
    ]
    stats = report["recording_duration_sec"]
    lines.append(
        "Recording duration s: "
        f"min={_number(stats['min_sec'])} mean={_number(stats['mean_sec'])} "
        f"median={_number(stats['median_sec'])} p95={_number(stats['p95_sec'])} "
        f"max={_number(stats['max_sec'])}"
    )
    lines.append(
        f"Observed rates: main={_number(report['average_frame_rate_hz'])}Hz "
        f"localization={_number(report['average_pose_rate_hz'])}Hz"
    )
    lines.append(_interval_line("Frame intervals", report["frame_intervals_ms"]))
    lines.append(_interval_line("Pose intervals", report["pose_intervals_ms"]))
    lines.append(f"Pose segment changes: {report['pose_segment_changes']}")
    if report["end_reasons"]:
        lines.append("End reasons: " + ", ".join(
            f"{key}={value}" for key, value in report["end_reasons"].items()
        ))
    if report["warnings"]:
        lines.append(f"Warnings: {len(report['warnings'])}")
        lines.extend("  - " + item for item in report["warnings"])
    if not summary_only:
        lines.append("")
        lines.append("Per-recording:")
        lines.append(
            f"{'#':>3} {'token':>10} {'saved':>7} {'poses':>7} {'duration':>9} "
            f"{'frame_max':>10} {'pose_max':>10} {'start':>29} {'end':>29} "
            f"{'closed':>8} {'target':>7} end_reason"
        )
        for index, row in enumerate(report["recordings"], 1):
            closed = "-" if row["closed"] is None else str(row["closed"])
            target = "-" if row["meets_target"] is None else str(row["meets_target"])
            lines.append(
                f"{index:3d} {row['token'][:8]:>10} {row['saved']:7d} {row['poses']:7d} {row['duration_sec']:9.3f} "
                f"{_number(row['frame_intervals_ms']['max_ms']):>10} "
                f"{_number(row['pose_intervals_ms']['max_ms']):>10} "
                f"{_local_time(row['start_timestamp_ns']):>29} "
                f"{_local_time(row['end_timestamp_ns']):>29} "
                f"{closed:>8} {target:>7} {row['end_reason'] or '-'}"
            )
            if row["error"]:
                lines.append(f"    error: {row['error']}")
            if row["saved"] != row["index_frames"] or row["poses"] != row["odom_rows"]:
                lines.append(
                    f"    consistency: saved/index={row['saved']}/{row['index_frames']} "
                    f"poses/odom={row['poses']}/{row['odom_rows']}"
                )
    return "\n".join(lines)


def write_session_report(report: dict, path: Path) -> Path:
    path = path.expanduser()
    resolved = path.resolve()
    raw_root = Path(report["raw_recordings"]).resolve()
    if resolved == raw_root or raw_root in resolved.parents:
        raise ValueError("JSON report must be written outside raw_recordings")
    if path.exists() or path.is_symlink():
        raise ValueError(f"JSON report already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")
    return path
