"""Shared ROS1/ROS2 CLI rendering of a remotely supplied status snapshot."""
from typing import Any, Dict


def format_status(snapshot: Dict[str, Any]) -> str:
    def gigabytes(key: str) -> str:
        value = snapshot.get(key)
        return f"{value:g} GB" if value is not None else "N/A"

    rows = [
        ("State", snapshot["tool_state"]),
        ("Version", snapshot.get("version")),
        ("Config", snapshot.get("config_path")),
        ("Calibration", snapshot.get("calibration_path")),
        ("Pipeline", snapshot.get("current_pipeline_name")),
        ("Session", snapshot.get("current_session_id")),
        ("Start Time", snapshot.get("start_time")),
        ("Output Root", snapshot.get("output_root_dir")),
        ("Session Dir", snapshot.get("current_session_root")),
        ("Recent State", snapshot.get("recent_session_status")),
        ("Recent Pipeline", snapshot.get("recent_pipeline_name")),
        ("Recent Session", snapshot.get("recent_session_id")),
        ("Recent Dir", snapshot.get("recent_session_root")),
        ("Saved", snapshot.get("samples_saved", 0)),
        ("Skipped", snapshot.get("samples_skipped", 0)),
        ("Failed", snapshot.get("samples_failed", 0)),
        ("Canceled", snapshot.get("samples_canceled", 0)),
        ("Warnings", snapshot.get("warnings", 0)),
        ("Disk Free", gigabytes("disk_free_gb")),
        ("Output Size", gigabytes("output_size_gb")),
        ("Disk Limit", gigabytes("disk_storage_limit_gb")),
        ("Disk Need", gigabytes("disk_storage_need_gb")),
        ("Last Error", snapshot.get("last_error")),
    ]
    width = max(len(label) for label, _ in rows) + 2
    return "\n".join(f"{label + ':':<{width}}{value if value is not None else 'N/A'}" for label, value in rows)
