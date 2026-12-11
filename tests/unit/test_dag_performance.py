import concurrent.futures
import threading
import time

import pytest

from data_collect_dag.cache import SessionInputCache
from data_collect_dag.dag import DagExecutor
from data_collect_dag.metrics import MetricsRecorder
from data_collect_dag.models import CachePolicy, NodeConfig, NodeOutcome, NodeResult, PipelineDefinition
from data_collect_dag.sample_context import SampleContext


class _Node:
    def __init__(self, run):
        self.run = run


def _dag(executor, runs):
    ids = list(runs)
    configs = {key: NodeConfig(key, "test", {}, {}, {}) for key in ids}
    pipeline = PipelineDefinition(
        name="test", main_source="main", nodes_by_id=configs,
        predecessors={key: ids[max(0, i - 1):i] for i, key in enumerate(ids)},
        successors={key: ids[i + 1:i + 2] for i, key in enumerate(ids)},
        start_node_id=ids[0], end_node_id=ids[-1],
    )
    return DagExecutor(pipeline, {key: _Node(run) for key, run in runs.items()}, executor)


def _ok(sample):
    return NodeOutcome(status=NodeResult.OK)


def test_node_queue_wait_is_measured_separately():
    busy = threading.Event()
    release = threading.Event()
    queued = threading.Event()

    def blocker():
        busy.set()
        release.wait(3)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(blocker)
        assert busy.wait(2)

        class _NotifyingExecutor:
            def submit(self, *args, **kwargs):
                future = pool.submit(*args, **kwargs)
                queued.set()
                return future

        dag = _dag(_NotifyingExecutor(), {"start": _ok})
        sample = SampleContext("test")
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as driver:
                result = driver.submit(dag.run_sample, sample)
                try:
                    assert queued.wait(2)
                    time.sleep(0.02)
                finally:
                    release.set()
                assert result.result(timeout=2).status == NodeResult.OK
        finally:
            release.set()

    timing = sample.metadata["node_performance_ms"]["start"]
    assert timing["queue_wait_ms"] >= 10
    assert timing["execution_ms"] >= 0
    assert "sync_wait_ms" not in timing
    assert sample.metadata["node_timings_ms"]["start"] >= timing["queue_wait_ms"]


def test_cache_wait_and_immediate_query_are_aggregated_without_leaking():
    cache = SessionInputCache({"sensor": CachePolicy(5, 1.0)})

    def waiting(sample):
        assert cache.wait_nearest("sensor", 1, 1.0, 100) is None
        return _ok(sample)

    def immediate(sample):
        assert cache.query_range("sensor", 0, 2) == []
        return _ok(sample)

    def failing(sample):
        raise RuntimeError("deliberate failure")

    sample = SampleContext("test")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        result = _dag(executor, {"waiting": waiting, "immediate": immediate, "failing": failing}).run_sample(sample)
    assert result.status == NodeResult.FAIL_SAMPLE
    rows = sample.metadata["node_performance_ms"]
    assert rows["waiting"]["sync_wait_ms"] > 0
    assert rows["waiting"]["execution_ms"] >= rows["waiting"]["sync_wait_ms"]
    assert rows["immediate"]["sync_wait_ms"] == 0
    assert "sync_wait_ms" not in rows["failing"]
    assert rows["failing"]["execution_ms"] >= 0

    metrics = MetricsRecorder()
    metrics.record_node_performance(rows)
    metrics.record_node_performance(rows)
    timings = metrics.report()["performance"]["timings"]
    assert timings["node_execution"]["count"] == 6
    assert timings["node_queue_wait/failing"]["count"] == 2
    assert timings["sync_wait"]["count"] == 4
    assert timings["sync_wait/immediate"] == {"count": 2, "total_sec": 0.0, "max_sec": 0.0}
    assert "sync_wait/failing" not in timings
    assert timings["sync_wait/waiting"]["total_sec"] == pytest.approx(2 * rows["waiting"]["sync_wait_ms"] / 1000)
    assert timings["sync_wait/waiting"]["max_sec"] == pytest.approx(rows["waiting"]["sync_wait_ms"] / 1000)


def test_window_and_span_timeouts_record_waits():
    cache = SessionInputCache({"sensor": CachePolicy(5, 1.0)})

    def window(sample):
        assert cache.wait_window("sensor", 10, -5, 5, time.monotonic() + 0.1, cache.generation) == (None, "no_messages")
        return _ok(sample)

    def span(sample):
        assert cache.wait_span("sensor", 10, 20, 5, time.monotonic() + 0.1, cache.generation) == ((), "pose_timeout")
        return _ok(sample)

    sample = SampleContext("test")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        assert _dag(executor, {"window": window, "span": span}).run_sample(sample).status == NodeResult.OK
    for row in sample.metadata["node_performance_ms"].values():
        assert 0 < row["sync_wait_ms"] <= row["execution_ms"]
