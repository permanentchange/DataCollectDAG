"""Opt-in CPU inference with a locally initialized Ultralytics model."""

import os
from types import SimpleNamespace

import numpy as np
import pytest

from data_collect_dag.models import FrameMeta, ImageFrame, NodeConfig, NodeResult
from data_collect_dag.nodes.vision import YoloGateNode
from data_collect_dag.sample_context import SampleContext


@pytest.mark.skipif(os.environ.get("DCD_TEST_YOLO_CPU") != "1", reason="requires the YOLO CPU dependencies")
def test_cpu_yolo_node_runs_a_real_prediction(tmp_path):
    import torch
    from ultralytics import YOLO

    torch.manual_seed(0)
    model_path = tmp_path / "demo_yolo.pt"
    YOLO("yolo26n.yaml").save(model_path)
    config = NodeConfig("yolo", "yolo_gate", {"image": "camera"}, {}, {
        "model_path": str(model_path), "device": "cpu", "imgsz": 64, "verbose": False,
        "class_names": ["person"], "confidence_thresholds": [0.99], "min_area_ratios": [0.0],
        "predict_conf": 0.99,
    })
    node = YoloGateNode(config, SimpleNamespace())
    node.setup()
    image = ImageFrame(FrameMeta("camera", "/camera", "camera", "image", 1, 1, "camera"),
                       np.zeros((64, 64, 3), dtype=np.uint8), "bgr8", 64, 64)
    sample = SampleContext(sample_id="test-cpu")
    sample.put("camera", image, "input")
    result = node.run(sample)
    assert result.status == NodeResult.SKIP_SAMPLE
    assert result.reason == "yolo_target_not_detected"
