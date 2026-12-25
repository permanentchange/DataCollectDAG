from types import SimpleNamespace

from data_collect_dag import __version__
from data_collect_dag.models import RecentSessionStatus, SessionSummary, SessionMetrics
from data_collect_dag.status import StatusManager
from data_collect_dag.summary import SummaryWriter


def test_status_manager_snapshot_updates():
    manager = StatusManager()
    manager.set_running("sid", "pipe", "t0")
    metrics = SessionMetrics()
    metrics.main_frame_events = 3
    metrics.samples_saved = 2
    manager.update_metrics(metrics)
    snapshot = manager.snapshot()
    assert snapshot.current_session_id == "sid"
    assert snapshot.main_frame_events == 3
    manager.set_paused()
    assert manager.snapshot().tool_state.value == "PAUSED"
    manager.set_resumed()
    assert manager.snapshot().tool_state.value == "RUNNING"
    manager.set_idle(RecentSessionStatus.STOPPED)
    assert manager.snapshot().tool_state.value == "IDLE"


def test_set_idle_clears_all_current_session_fields():
    manager = StatusManager()
    manager.set_running("sid", "pipe", "t0")

    manager.set_idle(RecentSessionStatus.STOPPED)

    snapshot = manager.snapshot()
    assert snapshot.current_session_id is None
    assert snapshot.current_pipeline_name is None
    assert snapshot.start_time is None
    assert snapshot.current_session_root is None


def test_context_and_recent_paths_survive_lifecycle_without_creating_directories(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager = StatusManager(disk_usage_path=tmp_path / "data", config_path=tmp_path / "cfg.yaml",
                            calibration_path=tmp_path / "cali.json")
    initial = manager.snapshot().to_dict()
    assert initial["version"] == __version__
    assert initial["config_path"] == str(tmp_path / "cfg.yaml")
    assert initial["calibration_path"] == str(tmp_path / "cali.json")
    assert initial["output_root_dir"] == str(tmp_path / "data")
    assert initial["current_session_root"] is initial["recent_session_root"] is None
    assert not list(tmp_path.iterdir())
    root = tmp_path / "data/first"
    manager.set_running("first", "init", "t0", session_root=root)
    for transition in (manager.set_paused, manager.set_resumed):
        transition()
        assert manager.snapshot().current_session_root == str(root)
    manager.set_idle(RecentSessionStatus.STOPPED)
    idle = manager.snapshot()
    assert idle.current_session_root is None
    assert (idle.recent_session_id, idle.recent_pipeline_name, idle.recent_session_root) == ("first", "init", str(root))
    manager.set_running("second", "x2", "t1", session_root=tmp_path / "data/second")
    running = manager.snapshot()
    assert running.recent_session_status.value == "STOPPED"
    assert running.recent_session_root == str(root)
    assert running.current_session_root == str(tmp_path / "data/second")
    assert running.config_path == idle.config_path
    manager.set_idle(RecentSessionStatus.FAILED, session_id="failed", pipeline_name="x2")
    failed = manager.snapshot()
    assert failed.current_session_root is None and failed.recent_session_root is None
    assert failed.recent_session_id == "failed" and failed.recent_pipeline_name == "x2"
    assert failed.config_path == initial["config_path"] and failed.output_root_dir == initial["output_root_dir"]
    assert not list(tmp_path.iterdir())


def test_set_running_resets_previous_session_metrics_and_error():
    manager = StatusManager()
    metrics = SessionMetrics()
    metrics.received_messages["camera"] = 5
    metrics.main_frame_events = 4
    metrics.samples_saved = 3
    metrics.samples_skipped = 2
    metrics.samples_failed = 1
    metrics.samples_canceled = 6
    metrics.drop_reasons["queue_full"] = 7
    metrics.skip_reasons["missing"] = 8
    metrics.fail_reasons["write"] = 9
    metrics.warnings = 10
    manager.update_metrics(metrics)
    manager.set_last_error("old error")

    manager.set_running("new-sid", "new-pipe", "t1")

    snapshot = manager.snapshot()
    assert snapshot.last_error is None
    assert snapshot.warnings == 0
    assert snapshot.received_messages == {}
    assert snapshot.main_frame_events == 0
    assert snapshot.samples_saved == 0
    assert snapshot.samples_skipped == 0
    assert snapshot.samples_failed == 0
    assert snapshot.samples_canceled == 0
    assert snapshot.drop_reasons == {}
    assert snapshot.skip_reasons == {}
    assert snapshot.fail_reasons == {}


def test_status_manager_snapshot_reports_output_disk_free_gb(monkeypatch, tmp_path):
    missing_output_root = tmp_path / "missing" / "output"
    calls = []

    def fake_disk_usage(path):
        calls.append(path)
        return SimpleNamespace(free=12_345_678_901)

    monkeypatch.setattr("data_collect_dag.status.shutil.disk_usage", fake_disk_usage)
    manager = StatusManager(disk_usage_path=missing_output_root)

    payload = manager.snapshot().to_dict()

    assert payload["disk_free_gb"] == 12.35
    assert calls == [tmp_path]


def test_status_manager_snapshot_sets_disk_free_gb_to_none_when_query_fails(monkeypatch, tmp_path):
    def fake_disk_usage(_path):
        raise OSError("disk unavailable")

    monkeypatch.setattr("data_collect_dag.status.shutil.disk_usage", fake_disk_usage)
    manager = StatusManager(disk_usage_path=tmp_path)

    payload = manager.snapshot().to_dict()

    assert payload["disk_free_gb"] is None


def test_summary_writer_writes_json(tmp_path):
    writer = SummaryWriter()
    path = tmp_path / "session_summary.json"
    writer.write(
        path,
        SessionSummary(
            session_id="s",
            pipeline_name="p",
            start_time="a",
            end_time="b",
            end_status="COMPLETED",
            end_reason="max_saved_samples_reached",
            config_path="c",
            session_root="r",
            pipeline_params={},
            metrics={},
            save_outputs=[],
            last_error=None,
            warnings=[],
        ),
    )
    assert path.exists()
    assert '"session_id": "s"' in path.read_text(encoding="utf-8")
    assert '"end_reason": "max_saved_samples_reached"' in path.read_text(encoding="utf-8")
