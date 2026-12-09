from data_collect_dag.ros_control_client import format_status


def test_format_status_keeps_cli_labels():
    text = format_status({"tool_state": "RUNNING", "current_pipeline_name": "fps", "disk_free_gb": 10.5})
    assert "State:       RUNNING" in text
    assert "Pipeline:    fps" in text
    assert "Disk Free:   10.5 GB" in text
