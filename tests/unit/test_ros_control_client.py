from data_collect_dag.ros_control_client import format_status
from data_collect_dag.ros1_control_client import format_status as ros1_format_status


def fields(text):
    return {label: value.strip() for label, _, value in (line.partition(":") for line in text.splitlines())}


def test_format_status_keeps_cli_labels():
    text = format_status({"tool_state": "RUNNING", "current_pipeline_name": "fps", "disk_free_gb": 10.5})
    rows = fields(text)
    assert rows["State"] == "RUNNING"
    assert rows["Pipeline"] == "fps"
    assert rows["Disk Free"] == "10.5 GB"
    assert rows["Config"] == rows["Session Dir"] == rows["Version"] == "N/A"
    assert ros1_format_status({"tool_state": "RUNNING", "current_pipeline_name": "fps", "disk_free_gb": 10.5}) == text


def test_full_status_uses_remote_context_and_preserves_zero_values():
    snapshot = {"tool_state": "RUNNING", "version": "remote-version", "config_path": "/remote/配置/cfg.yaml",
                "calibration_path": "/remote/calibration/sa4/cali.json", "output_root_dir": "/data/collect",
                "current_session_id": "new", "current_pipeline_name": "x2", "start_time": "2026-12-25T10:20:30",
                "current_session_root": "/data/collect/new", "recent_session_status": "STOPPED",
                "recent_session_id": "old", "recent_pipeline_name": "init", "recent_session_root": "/data/collect/old",
                "samples_saved": 0, "samples_skipped": 2, "samples_failed": 3, "samples_canceled": 4,
                "warnings": 5, "output_size_gb": 0, "disk_storage_limit_gb": 100, "disk_storage_need_gb": None}
    rows = fields(format_status(snapshot))
    assert rows["Version"] == "remote-version"
    assert rows["Config"] == snapshot["config_path"]
    assert rows["Calibration"] == snapshot["calibration_path"]
    assert rows["Output Root"] == "/data/collect"
    assert rows["Session Dir"] == "/data/collect/new"
    assert rows["Recent State"] == "STOPPED" and rows["Recent Dir"] == "/data/collect/old"
    assert rows["Recent Pipeline"] == "init" and rows["Recent Session"] == "old"
    assert rows["Start Time"] == snapshot["start_time"]
    assert rows["Saved"] == "0" and rows["Canceled"] == "4" and rows["Warnings"] == "5"
    assert rows["Output Size"] == "0 GB" and rows["Disk Limit"] == "100 GB" and rows["Disk Need"] == "N/A"
    assert format_status(snapshot) == ros1_format_status(snapshot)
