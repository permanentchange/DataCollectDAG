"""Keep maintained Markdown links and package metadata consistent."""

import json
import re
import shlex
import subprocess
from pathlib import Path
from urllib.parse import unquote

import yaml

from data_collect_dag import __version__
from data_collect_dag.app import build_parser
from data_collect_dag.config import load_app_config
from data_collect_dag.config_templates import available_car_ids, read_templates
from data_collect_dag.models import StatusSnapshot
from data_collect_dag.node_registry import NODE_TYPES


ROOT = Path(__file__).resolve().parents[2]
LINK_PATTERN = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]+\")?\)")


def _documents():
    files = [ROOT / "README.md", ROOT / "AGENTS.md"]
    files.extend((ROOT / "docs").rglob("*.md"))
    files.extend((ROOT / "demo").rglob("*.md"))
    files.extend((ROOT / "tools").rglob("*.md"))
    return files


def test_local_markdown_links_exist_and_code_fences_are_balanced():
    for document in _documents():
        text = document.read_text(encoding="utf-8")
        assert text.count("```") % 2 == 0, str(document)
        for link in LINK_PATTERN.findall(text):
            target = link.split("#", 1)[0]
            if not target or "://" in target or target.startswith(("mailto:", "#")):
                continue
            assert (document.parent / target).is_file(), (
                "{} links to missing file {}".format(document, link)
            )


def test_python_distribution_uses_maintained_readme():
    metadata = (ROOT / "setup.cfg").read_text(encoding="utf-8")
    assert 'long_description = file: README.md' in metadata


def test_documentation_has_no_removed_examples_or_historical_calibration_names():
    removed_names = [
        "xtreme1_demo.yaml", "person_1fps", "lidar_frontcamera_1fps",
        "is_fisheye", "distortion_model", "_cali.json", "calibration/cali.json",
    ]
    for document in _documents():
        text = document.read_text(encoding="utf-8")
        for name in removed_names:
            assert name not in text, "{} mentions removed interface {}".format(document, name)


def test_readme_pipeline_table_matches_current_demo():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    table = text.split("| `demo/cfg.yaml` 中的 pipeline", 1)[1].split("\n\n", 1)[0]
    documented = set(re.findall(r"^\| `([^`]+)` \|", table, re.MULTILINE))
    demo = yaml.safe_load((ROOT / "demo/cfg.yaml").read_text(encoding="utf-8"))
    assert documented == set(demo["pipelines"])
    for name, pipeline in demo["pipelines"].items():
        row = next(line for line in table.splitlines() if line.startswith("| `{}` |".format(name)))
        inference = any(node["type"] == "yolo_gate" for node in pipeline["nodes"])
        assert row.endswith("| YOLO |" if inference else "| 无 |")


def test_readme_cli_examples_parse_and_select_bundled_cars():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    cars = available_car_ids(read_templates())
    examples = 0
    for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
        for line in block.replace("\\\n", " ").splitlines():
            if not line.startswith("data_collect_dag "):
                continue
            try:
                args = build_parser().parse_args(shlex.split(line)[1:])
            except SystemExit as error:
                # --help is itself a valid documented command.
                assert error.code == 0
                continue
            assert args.command is not None
            if getattr(args, "pipeline", None) is not None:
                assert args.pipeline in {"init", "x2", "x2_v2", "x2_v2_lidar_only"}
            if getattr(args, "car_id", None) is not None:
                assert args.command == "init" and args.car_id.lower() in cars
            examples += 1
    assert examples >= 5


def test_architecture_node_table_matches_runtime_registration():
    text = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    table = text.split("| 类别 | 节点类型 | 功能 |", 1)[1].split("\n\n", 1)[0]
    nodes = set()
    for row in table.splitlines():
        columns = row.split("|")
        if len(columns) >= 4:
            nodes.update(re.findall(r"`([^`]+)`", columns[2]))
    assert nodes == set(NODE_TYPES)


def test_ros_status_example_matches_public_snapshot_fields():
    text = (ROOT / "docs/ros_external_system_architecture.md").read_text(encoding="utf-8")
    example = json.loads(re.search(r"```json\n(.*?)```", text, re.DOTALL).group(1))
    assert set(example) == set(StatusSnapshot().to_dict())


def test_demo_default_calibration_reference_exists():
    demo = yaml.safe_load((ROOT / "demo/cfg.yaml").read_text(encoding="utf-8"))
    path = demo["calibration"]["path"]
    assert (ROOT / path).is_file()
    assert path in (ROOT / "README.md").read_text(encoding="utf-8")


def test_architecture_yaml_example_is_valid(tmp_path):
    text = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    example = re.search(r"```yaml\n(.*?)```", text, re.DOTALL).group(1)
    path = tmp_path / "documented.yaml"
    path.write_text(example, encoding="utf-8")
    config = load_app_config(path)
    assert config.pipelines["example"].main_source == "camera"


def test_documentation_local_heading_anchors_resolve():
    for document in _documents():
        for link in LINK_PATTERN.findall(document.read_text(encoding="utf-8")):
            if "://" in link or "#" not in link:
                continue
            target, anchor = link.split("#", 1)
            destination = document.parent / target if target else document
            body = re.sub(r"```.*?```", "", destination.read_text(encoding="utf-8"), flags=re.DOTALL)
            headings = re.findall(r"^#{1,6} (.+)$", body, flags=re.MULTILINE)
            slugs = {re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-") for heading in headings}
            assert unquote(anchor) in slugs, "{} has broken anchor {}".format(document, link)


def test_documented_shell_examples_have_valid_syntax():
    for document in _documents():
        for block in re.findall(r"```bash\n(.*?)```", document.read_text(encoding="utf-8"), re.DOTALL):
            result = subprocess.run(["bash", "-n"], input=block, text=True, capture_output=True, timeout=5)
            assert result.returncode == 0, "{}: {}".format(document, result.stderr)


def test_readme_version_and_wheel_examples_match_package():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "当前版本：`{}`。".format(__version__) in text
    versions = re.findall(r"data_collect_dag-([0-9]+\.[0-9]+\.[0-9]+)-py3-none-any\.whl", text)
    assert versions and set(versions) == {__version__}


def test_raw_reference_parameters_match_demo():
    """Guard the maintained raw parameter table against template drift."""
    text = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    section = text.split("#### 队列、写入和观测", 1)[1]
    table = section.split("| 配置 | x2 / x2_v2 示例 | 限制 |", 1)[1].split("\n\n", 1)[0]
    values = {}
    for line in table.splitlines():
        columns = line.split("|")
        if len(columns) >= 5 and columns[1].strip().startswith("`"):
            values[columns[1].strip().strip("`")] = columns[2].strip()

    demo = yaml.safe_load((ROOT / "demo/cfg.yaml").read_text(encoding="utf-8"))
    raw = demo["pipelines"]["x2"]
    runtime = {**demo["runtime"], **raw.get("runtime", {})}
    continuity = raw["continuity"]
    nodes = {node["node_id"]: node for node in raw["nodes"]}
    sink = next(node["config"] for node in raw["nodes"] if node["type"] == "record_group")
    gate = next(node["config"] for node in raw["nodes"] if node["type"] == "recording_gate")

    def common(items):
        unique = set(items)
        assert len(unique) == 1, unique
        return next(iter(unique))

    def qos_depth(roles):
        return common(demo["ros"]["topics"][key]["qos"]["depth"] for key in raw["topics"]
                      if demo["ros"]["topics"][key]["role"] in roles)

    def cache_value(role):
        policies = []
        for key in raw["topics"]:
            if demo["ros"]["topics"][key]["role"] != role:
                continue
            policy = {**demo["cache"]["defaults_by_role"][role],
                      **demo["cache"].get("topic_overrides", {}).get(key, {})}
            policies.append((policy["max_frames"], policy["max_age_sec"]))
        frames, age = common(policies)
        return f"{frames}/{float(age):.1f}"

    def sync_window(node_ids):
        lo, hi = common((nodes[node_id]["config"]["min_offset_ms"],
                         nodes[node_id]["config"]["max_offset_ms"]) for node_id in node_ids)
        return f"[{lo}, {hi}]"

    camera_ids = [node["node_id"] for node in raw["nodes"]
                  if node["type"] == "time_sync"
                  and demo["ros"]["topics"][node["config"]["source"]]["role"] == "image"]
    corner_ids = [node["node_id"] for node in raw["nodes"]
                  if node["type"] == "time_sync"
                  and demo["ros"]["topics"][node["config"]["source"]]["role"] == "pointcloud"
                  and node["node_id"] != "sync_top_lidar"]
    expected = {
        "ros.topics.*.qos.depth": (
            f"媒体 {qos_depth({'image', 'pointcloud'})}，"
            f"定位 {qos_depth({'localization'})}，车速 {qos_depth({'vehicle_status'})}"
        ),
        "cache.*.max_frames/max_age_sec": "，".join(
            f"{name} {cache_value(role)}" for name, role in [
                ("相机", "image"), ("雷达", "pointcloud"),
                ("定位", "localization"), ("车速", "vehicle_status"),
            ]
        ),
        "runtime.sample_workers / node_workers": f"{runtime['sample_workers']} / {runtime['node_workers']}",
        "runtime.main_frame_queue_size": str(runtime["main_frame_queue_size"]),
        "runtime.main_frame_delay_ms": str(runtime["main_frame_delay_ms"]),
        "runtime.stop_timeout_sec": str(runtime["stop_timeout_sec"]),
        "recording_gate.config.warmup_ms": str(gate["warmup_ms"]),
        "time_sync.config.min_offset_ms / max_offset_ms": " / ".join(
            sync_window(ids) for ids in [camera_ids, ["sync_top_lidar"], corner_ids]
        ),
        "speed_gate / time_sync / record_group.config.wait_timeout_ms": str(common(
            node["config"]["wait_timeout_ms"] for node in raw["nodes"]
            if node["type"] in {"speed_gate", "time_sync", "record_group"}
        )),
        "record_group.config.pose_padding_ms / pose_max_gap_ms": (
            f"{sink['pose_padding_ms']} / {sink['pose_max_gap_ms']}"
        ),
        "continuity.max_gap_ms / target_sec": f"{continuity['max_gap_ms']} / {continuity['target_sec']}",
        "continuity.recover_after_sec / recovery_interval_sec": (
            f"{continuity['recover_after_sec']} / {continuity['recovery_interval_sec']}"
        ),
    }
    for key in ("save_queue_size", "save_buffer_mib", "pose_queue_size", "media_workers"):
        expected[f"continuity.{key}"] = str(continuity[key])
    assert values == expected


def test_documented_pipeline_commands_use_current_demo_names():
    names = set(yaml.safe_load((ROOT / "demo/cfg.yaml").read_text(encoding="utf-8"))["pipelines"])
    for document in _documents():
        text = document.read_text(encoding="utf-8")
        for name in re.findall(r"(?:--pipeline|run start)\s+([a-z][a-z0-9_]*)\b", text):
            # The architecture guide also defines its own minimal custom YAML graph.
            if document == ROOT / "docs/architecture.md" and name == "example":
                continue
            assert name in names, "{} references unknown pipeline {}".format(document, name)
