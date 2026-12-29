import io
import json
import sys

import pytest

from data_collect_dag.export_progress import ExportProgressLogger
from data_collect_dag.nuscenes_export import export_dataset
from tests.helpers import wait_until
from tests.unit.test_lidar_export import raw_session


def _export(source, output, **kwargs):
    return export_dataset(source, output, min_scene_sec=0,
                          lidar_calibration_map={"top_lidar": "/rslidar_points"}, **kwargs)


def test_heartbeat_reports_busy_group_without_waiting_for_group_completion():
    stream = io.StringIO()
    progress = ExportProgressLogger("source", "output", interval=.02, stream=stream)
    with progress:
        progress.update({"stage": "preflight", "total": 10, "processed": 0, "valid": 0, "excluded": 0,
                         "frame_index": 0, "sensor": "top_lidar", "operation": "motion_compensation"})
        wait_until(lambda: "event=progress stage=preflight" in stream.getvalue(), timeout=1)
    assert not progress._thread.is_alive()
    heartbeat = next(line for line in stream.getvalue().splitlines() if "event=progress" in line)
    assert "groups=0/10" in heartbeat and "sensor=top_lidar" in heartbeat
    assert "operation=motion_compensation" in heartbeat and "operation_elapsed_sec=" in heartbeat
    assert "event=completed" in stream.getvalue()
    assert ExportProgressLogger("source", "output").interval == 2


@pytest.mark.parametrize("error, event", [(ValueError, "failed"), (KeyboardInterrupt, "interrupted")])
def test_error_and_interrupt_stop_progress_thread(error, event):
    stream = io.StringIO()
    progress = ExportProgressLogger("source", "output", stream=stream)
    with pytest.raises(error):
        with progress:
            progress.update({"stage": "write", "frame_index": 3})
            raise error("test failure")
    assert f"event={event} stage=write" in stream.getvalue()
    assert not progress._thread.is_alive()


def test_unwritable_stderr_does_not_fail_export():
    class BrokenStream:
        def write(self, text):
            raise OSError("closed pipe")

    with ExportProgressLogger("source", "output", stream=BrokenStream()) as progress:
        progress.update({"stage": "write"})
    assert not progress._thread.is_alive()


def test_progress_tracks_prepare_and_cache_publish_and_keeps_library_silent(raw_session, tmp_path, capsys):
    expected = _export(raw_session, tmp_path / "dry", dry_run=True)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    assert not (tmp_path / "dry").exists() and not (tmp_path / "dry.report.json").exists()
    events = []
    result = _export(raw_session, tmp_path / "delivery", progress=events.append)
    assert result == expected
    state, snapshots = {}, []
    for event in events:
        state.update(event)
        snapshots.append(dict(state))
    stages = [event["stage"] for event in events if "stage" in event]
    assert stages == ["prepare", "index", "preflight", "index", "preflight", "select",
                      "write", "write", "publish"]
    completed = [row for row, event in zip(snapshots, events) if event.get("event") == "recording_completed"]
    assert len(completed) == 4
    assert all(row["processed"] == row["total"] == row["valid"] == 1 for row in completed)
    assert all(row["excluded"] == 0 for row in completed)
    assert any(row.get("sensor") == "top_lidar" and row.get("operation") == "static_fusion" for row in events)
    assert any(row.get("operation") == "write_cached_pcd" for row in events)
    assert any(row.get("operation") == "publish_cached_pcd" for row in events)
    assert not (tmp_path / "delivery/.prepared").exists()
    assert json.loads((tmp_path / "delivery.report.json").read_text()) == expected
    events = []
    recording = next(path.parent for path in raw_session.glob("*/recording_meta.json"))
    single = _export(recording, tmp_path / "single", dry_run=True, progress=events.append)
    assert single["saved"] == 1 and single["source_mode"] == "recording"
    assert [row["stage"] for row in events if "stage" in row] == ["prepare", "index", "preflight", "select"]
    assert next(row for row in events if row.get("stage") == "index")["recordings_total"] == 1


def test_short_scenes_fail_at_selection_with_exclusion_counts(raw_session, tmp_path):
    stream = io.StringIO()
    with pytest.raises(ValueError, match="no qualifying continuous scenes") as caught:
        with ExportProgressLogger(raw_session, tmp_path / "short", stream=stream) as progress:
            export_dataset(raw_session, tmp_path / "short", min_scene_sec=1,
                           lidar_calibration_map={"top_lidar": "/rslidar_points"}, progress=progress.update)
    assert "event=failed stage=select" in stream.getvalue()
    assert "groups=2/2 valid=0 excluded=2" in stream.getvalue()
    assert json.loads(str(caught.value).partition(": ")[2])["saved"] == 0
    assert (tmp_path / "short.partial/.prepared").is_dir()
    assert not (tmp_path / "short").exists() and not (tmp_path / "short.report.json").exists()


def test_excluded_groups_are_counted_and_dry_run_stays_read_only(raw_session, tmp_path):
    cloud = next(raw_session.glob("*/lidars/*.npz"))
    cloud.unlink()
    events = []
    result = _export(raw_session, tmp_path / "dry", dry_run=True, progress=events.append)
    assert result["saved"] == 1 and len(result["skipped"]) == 1
    completed = [row for row in events if row.get("event") == "recording_completed"]
    assert sorted((row["processed"], row["valid"], row["excluded"]) for row in completed) == [(1, 0, 1), (1, 1, 0)]
    assert not (tmp_path / "dry").exists() and not (tmp_path / "dry.report.json").exists()


def test_callback_failure_is_not_treated_as_invalid_media(raw_session, tmp_path):
    def fail(event):
        if event.get("operation") == "static_fusion":
            raise ValueError("synthetic observer failure")

    with pytest.raises(RuntimeError, match="export progress callback failed: synthetic observer failure"):
        _export(raw_session, tmp_path / "callback_failure", progress=fail)
    assert (tmp_path / "callback_failure.partial").exists()
    assert not (tmp_path / "callback_failure").exists()


def test_index_failure_and_write_failure_report_stage(raw_session, tmp_path, monkeypatch):
    from data_collect_dag import nuscenes_export

    stream = io.StringIO()
    progress = ExportProgressLogger(raw_session, tmp_path / "delivery", stream=stream)

    def fail_write(*args):
        raise OSError("synthetic write failure")

    monkeypatch.setattr(nuscenes_export, "_binary_pcd", fail_write)
    with pytest.raises(OSError, match="synthetic write failure"):
        with progress:
            _export(raw_session, tmp_path / "delivery", progress=progress.update)
    assert "event=failed stage=preflight" in stream.getvalue()
    assert "operation=write_cached_pcd" in stream.getvalue()
    assert not progress._thread.is_alive() and not (tmp_path / "delivery").exists()
    monkeypatch.undo()
    index = next(raw_session.glob("*/index.jsonl"))
    index.write_text("invalid json\n")
    stream = io.StringIO()
    with pytest.raises(ValueError):
        with ExportProgressLogger(raw_session, tmp_path / "bad", stream=stream) as progress:
            _export(raw_session, tmp_path / "bad", progress=progress.update)
    assert "event=failed stage=index" in stream.getvalue()
    assert not progress._thread.is_alive() and not (tmp_path / "bad").exists()
    assert (tmp_path / "bad.partial").exists()


def test_compatibility_entry_logs_progress_to_stderr_only(raw_session, tmp_path, monkeypatch, capsys):
    from data_collect_dag import nuscenes_export

    monkeypatch.setattr(sys, "argv", ["export.py", str(raw_session), "-o", str(tmp_path / "dry"),
                                     "--dry-run", "--min-scene-sec", "0",
                                     "--lidar-calibration-map", "top_lidar=/rslidar_points"])
    assert nuscenes_export.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["saved"] == 2
    assert "stage=preflight" in captured.err and "event=completed" in captured.err
    assert not (tmp_path / "dry").exists()
