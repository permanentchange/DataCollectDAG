"""Installed Custom nuScenes export CLI contract."""
import sys

import pytest

from data_collect_dag.cli import build_parser, main


def test_export_arguments_are_registered_under_tools():
    args = build_parser().parse_args([
        "tools", "export", "/data/session", "-o", "/data/delivery",
        "--dry-run", "--camera-map", "front=FRONT", "--camera-map", "rear=REAR",
        "--lidar-name", "LIDAR", "--meets-target-only",
        "--lidar-calibration", "/data/cali.json",
        "--lidar-calibration-map", "top_lidar=/rslidar_points",
    ])
    assert args.command == "tools"
    assert args.tool_group == "export"
    assert args.source.as_posix() == "/data/session"
    assert args.output.as_posix() == "/data/delivery"
    assert args.dry_run is True
    assert args.camera_map == ["front=FRONT", "rear=REAR"]
    assert args.lidar_name == "LIDAR"
    assert args.meets_target_only is True
    assert args.lidar_calibration_map == ["top_lidar=/rslidar_points"]
    assert args.lidar_calibration.as_posix() == "/data/cali.json"
    defaults = build_parser().parse_args(["tools", "export", "/data/session", "-o", "/data/out"])
    assert defaults.lidar_calibration is None
    assert defaults.lidar_name is None
    assert defaults.mode == "raw"
    assert (defaults.min_scene_sec, defaults.max_scene_sec, defaults.max_frame_gap_ms) == (1, 10, 2000)
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["tools", "export", "/data/session", "-o", "/data/out", "--max-frame-gap-sec", "2"])
    assert caught.value.code == 2


def test_export_dispatches_to_shared_exporter(monkeypatch, capsys):
    from data_collect_dag import nuscenes_export

    calls = []
    monkeypatch.setattr(nuscenes_export, "run_export",
                        lambda *args, **kwargs: calls.append((args, kwargs)) or {"candidates": 3, "saved": 2, "skipped": [1]})
    monkeypatch.setattr(sys, "argv", [
        "data_collect_dag", "tools", "export", "/data/session",
        "-o", "/data/delivery", "--dry-run",
        "--lidar-calibration", "/data/cali.json",
        "--lidar-calibration-map", "top_lidar=/rslidar_points",
    ])
    assert main() == 0
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0].as_posix() == "/data/session"
    assert args[1].as_posix() == "/data/delivery"
    assert args[2] is True
    assert args[4] is None
    assert args[5] is False
    assert args[6] == ["top_lidar=/rslidar_points"]
    assert args[7].as_posix() == "/data/cali.json"
    assert callable(kwargs.pop("progress"))
    assert kwargs == {"mode": "raw", "min_scene_sec": 1, "max_scene_sec": 10, "max_frame_gap_ms": 2000,
                      "max_pose_gap_ms": 150, "pose_padding_ms": 80}
    captured = capsys.readouterr()
    assert captured.out.strip() == '{"candidates": 3, "saved": 2, "skipped": 1}'
    assert "export event=started" in captured.err and "export event=completed" in captured.err


def test_export_help_does_not_import_optional_ros_or_visualization_dependencies(monkeypatch, capsys):
    import importlib.abc

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] in {"rclpy", "rosbag2_py", "cv2", "plotly", "open3d", "torch", "ultralytics"}:
                raise AssertionError(fullname)

    monkeypatch.setattr(sys, "meta_path", [Block(), *sys.meta_path])
    monkeypatch.setattr(sys, "argv", ["data_collect_dag", "tools", "export", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "--dry-run" in output
    assert "--meets-target-only" in output
    assert "--lidar-calibration-map" in output
    assert "--lidar-calibration PATH" in output
    assert "--mode {raw,nus}" in output
    assert "--max-scene-sec" in output and "--max-frame-gap-ms" in output
    assert "--max-frame-gap-sec" not in output


def test_export_error_is_reported_under_tools_export(monkeypatch, capsys):
    from data_collect_dag import nuscenes_export

    monkeypatch.setattr(nuscenes_export, "run_export", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad source")))
    monkeypatch.setattr(sys, "argv", [
        "data_collect_dag", "tools", "export", "/missing", "-o", "/delivery",
    ])
    assert main() == 1
    assert "tools export failed: bad source" in capsys.readouterr().err
