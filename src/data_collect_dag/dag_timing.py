"""Worker-local timing for DAG nodes and their input-cache waits."""
from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional


@dataclass
class NodeTiming:
    submitted_at: float
    started_at: float = 0.0
    finished_at: float = 0.0
    cache_queried: bool = False
    cache_wait_sec: float = 0.0

    def as_milliseconds(self) -> dict:
        result = {
            "queue_wait_ms": max(0.0, self.started_at - self.submitted_at) * 1000,
            "execution_ms": max(0.0, self.finished_at - self.started_at) * 1000,
        }
        if self.cache_queried:
            result["sync_wait_ms"] = self.cache_wait_sec * 1000
        return result


_active_timing: ContextVar[Optional[NodeTiming]] = ContextVar("dag_node_timing", default=None)


def run_timed_node(run, sample, timing: NodeTiming):
    timing.started_at = time.monotonic()
    token = _active_timing.set(timing)
    try:
        return run(sample)
    finally:
        timing.finished_at = time.monotonic()
        _active_timing.reset(token)


def note_cache_query() -> None:
    timing = _active_timing.get()
    if timing is not None:
        timing.cache_queried = True


def wait_for_input(condition, timeout):
    """Measure only condition waits, not cache scans or the entire node run."""
    timing = _active_timing.get()
    if timing is None:
        return condition.wait(timeout)
    timing.cache_queried = True
    started = time.monotonic()
    try:
        return condition.wait(timeout)
    finally:
        timing.cache_wait_sec += max(0.0, time.monotonic() - started)
