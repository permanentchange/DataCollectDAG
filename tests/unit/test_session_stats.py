"""RAW session statistics include per-recording durations and source-time continuity."""
import csv
import json
import sys

import pytest

from data_collect_dag.session_stats import analyze_session, format_session_report, write_session_report


def _make_recording(root, token, frame_times, pose_times, *, reason="external_stop",
                    closed=True, meets_target=True):
    directory = root / token
    directory.mkdir()
    duration = (frame_times[-1] - frame_times[0]) / 1e9 if frame_times else 0.0
    meta = {
        "token": token,
        "closed": closed,
        "end_reason": reason,
        "start_timestamp_ns": str(frame_times[0]) if frame_times else None,
        "end_timestamp_ns": str(frame_times[-1]) if frame_times else None,
        "duration_sec": duration,
        "saved": len(frame_times),
        "poses": len(pose_times),
        "meets_target": meets_target,
        "error": None,
    }
    (directory / "recording_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    with (directory / "index.jsonl").open("w", encoding="utf-8") as stream:
        for index, stamp in enumerate(frame_times):
            stream.write(json.dumps({
                "frame_index": index,
                "reference_timestamp_ns": str(stamp),
                "filename": f"frames/frame_{index}/frame.json",
            }) + "\n")
    with (directory / "odom.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["timestamp_ns", "x", "y", "z", "qw", "qx", "qy", "qz", "pose_segment"])
        for stamp in pose_times:
            writer.writerow([stamp, 0, 0, 0, 1, 0, 0, 0, 0])
    return meta


def _make_session(tmp_path):
    root = tmp_path / "session" / "raw_recordings"
    root.mkdir(parents=True)
    manifest = {
        "format_version": 2,
        "pipeline": "raw",
        "main_source": "front_ext_camera",
        "recording": {
            "cameras": ["front_ext_camera", "front_camera"],
            "lidars": ["top_lidar"],
            "pose_source": "localization",
        },
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    first = _make_recording(
        root, "recording-one",
        [1_000_000_000, 1_100_000_000, 1_200_000_000],
        [950_000_000, 1_000_000_000, 1_050_000_000, 1_100_000_000,
         1_150_000_000, 1_200_000_000, 1_250_000_000],
        reason="pose_gap",
    )
    second = _make_recording(
        root, "recording-two",
        [2_000_000_000, 2_100_000_000],
        [1_950_000_000, 2_000_000_000, 2_050_000_000, 2_100_000_000],
        reason="external_stop",
    )
    (root / "recordings.jsonl").write_text(
        json.dumps(first) + "\n" + json.dumps(second) + "\n", encoding="utf-8"
    )
    return root.parent


def test_analyze_session_aggregates_all_recordings_and_boundaries(tmp_path):
    session = _make_session(tmp_path)
    report = analyze_session(session, frame_gap_ms=90, pose_gap_ms=40)

    assert report["recording_count"] == 2
    assert report["closed_recordings"] == 2
    assert report["target_met_recordings"] == 2
    assert report["samples_saved"] == report["indexed_frames"] == 5
    assert report["poses_saved"] == report["odom_rows"] == 11
    assert report["continuous_duration_sec"] == pytest.approx(0.3)
    assert report["wall_clock_span_sec"] == pytest.approx(1.1)
    assert report["inter_recording_gaps"]["count"] == 1
    assert report["inter_recording_gaps"]["total_sec"] == pytest.approx(0.8)
    assert report["inter_recording_gaps"]["max_sec"] == pytest.approx(0.8)
    assert report["inter_recording_gaps"]["overlaps"] == 0
    assert report["recording_duration_sec"]["min_sec"] == 0.1
    assert report["recording_duration_sec"]["max_sec"] == 0.2
    assert report["frame_intervals_ms"]["positive_interval_count"] == 3
    assert report["frame_intervals_ms"]["gaps_over_threshold"] == 3
    assert report["pose_intervals_ms"]["positive_interval_count"] == 9
    assert report["pose_intervals_ms"]["gaps_over_threshold"] == 9
    assert report["average_frame_rate_hz"] == 10.0
    assert report["average_pose_rate_hz"] == 20.0
    assert report["end_reasons"] == {"external_stop": 1, "pose_gap": 1}
    assert [row["token"] for row in report["recordings"]] == ["recording-one", "recording-two"]
    assert "_frame_intervals_ms" not in report["recordings"][0]


def test_analyze_session_accepts_raw_recordings_directory(tmp_path):
    session = _make_session(tmp_path)
    report = analyze_session(session / "raw_recordings")
    assert report["session"] == str(session)
    assert report["recording_count"] == 2


def test_analyze_session_reports_incomplete_and_count_mismatch(tmp_path):
    session = _make_session(tmp_path)
    root = session / "raw_recordings"
    meta_path = root / "recording-two" / "recording_meta.json"
    meta = json.loads(meta_path.read_text())
    meta["closed"] = False
    meta["saved"] = 99
    meta_path.write_text(json.dumps(meta))
    catalog = root / "recordings.jsonl"
    rows = [json.loads(line) for line in catalog.read_text().splitlines()]
    rows[1] = meta
    catalog.write_text("".join(json.dumps(row) + "\n" for row in rows))
    report = analyze_session(session)
    assert report["incomplete_recordings"] == 1
    assert any("saved count 99 differs from index count 2" in item for item in report["warnings"])


def test_format_session_report_includes_per_recording_and_summary_only(tmp_path):
    report = analyze_session(_make_session(tmp_path))
    detailed = format_session_report(report)
    summary = format_session_report(report, summary_only=True)
    assert "Per-recording:" in detailed
    assert "recordin" in detailed
    assert "Per-recording:" not in summary
    assert "continuous_sum=0.300s" in summary


def test_json_report_does_not_overwrite_raw_files_or_existing_output(tmp_path):
    session = _make_session(tmp_path)
    report = analyze_session(session)
    raw_root = session / "raw_recordings"
    with pytest.raises(ValueError, match="outside raw_recordings"):
        write_session_report(report, raw_root / "stats.json")
    output = tmp_path / "session_stats.json"
    assert write_session_report(report, output) == output
    assert json.loads(output.read_text())["recording_count"] == 2
    with pytest.raises(ValueError, match="already exists"):
        write_session_report(report, output)


def test_stats_cli_arguments_and_dispatch(monkeypatch, capsys, tmp_path):
    from data_collect_dag import session_stats
    from data_collect_dag.cli import main

    session = _make_session(tmp_path)
    calls = []
    monkeypatch.setattr(session_stats, "analyze_session",
                        lambda *args: calls.append(args) or analyze_session(session))
    monkeypatch.setattr(sys, "argv", [
        "data_collect_dag", "tools", "stats", str(session),
        "--frame-gap-ms", "150", "--pose-gap-ms", "100", "--summary-only",
    ])
    assert main() == 0
    assert calls == [(session, 150.0, 100.0)]
    output = capsys.readouterr().out
    assert "Recordings: 2 total" in output
    assert "Per-recording:" not in output


def test_stats_cli_help_and_error_routing(monkeypatch, capsys):
    from data_collect_dag import session_stats
    from data_collect_dag.cli import main

    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "tools", "stats", "--help"])
    try:
        main()
    except SystemExit as exc:
        assert exc.code == 0
    assert "--frame-gap-ms" in capsys.readouterr().out

    monkeypatch.setattr(session_stats, "analyze_session",
                        lambda *args: (_ for _ in ()).throw(ValueError("bad RAW session")))
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "tools", "stats", "/missing"])
    assert main() == 1
    assert "tools stats failed: bad RAW session" in capsys.readouterr().err
