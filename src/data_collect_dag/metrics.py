from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Optional
from collections import Counter
import time
from typing import Any

from data_collect_dag.models import NodeResult, SessionMetrics


class MetricsRecorder:
    def __init__(self, save_outputs_log: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._output_lock = threading.Lock()
        self.save_outputs_log = save_outputs_log
        self.metrics = SessionMetrics()
        self._start = time.monotonic()
        self._queues = {}
        self._times = {}
        self._counts = Counter()
        self._receive_windows = {}
        self._external_rates = {}

    def merge_external_report(self, report: dict, previous: dict) -> None:
        """Merge one worker's cumulative snapshot, including a final snapshot."""
        performance = report.get("performance", {})
        old = previous.get("performance", {})
        with self._lock:
            for key, value in report.get("received_messages", {}).items():
                self.metrics.received_messages[key] += value - previous.get("received_messages", {}).get(key, 0)
            self.metrics.errors += report.get("errors", 0) - previous.get("errors", 0)
            for key, value in performance.get("counts", {}).items():
                self._counts[key] += value - old.get("counts", {}).get(key, 0)
            for key, value in performance.get("timings", {}).items():
                row = self._times.setdefault(key, {"count": 0, "total_sec": 0.0, "max_sec": 0.0})
                before = old.get("timings", {}).get(key, {})
                for field in ("count", "total_sec"):
                    row[field] += value[field] - before.get(field, 0)
                row["max_sec"] = max(row["max_sec"], value["max_sec"])
            for key, value in performance.get("queues", {}).items():
                row = self._queues.setdefault(key, {"current": 0, "peak": 0})
                row.update(current=value["current"], peak=max(row["peak"], value["peak"]))
            self._external_rates.update(performance.get("rates_hz", {}))

    def count(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._counts[key] += amount

    def _duration_locked(self, key: str, seconds: float) -> None:
        row = self._times.setdefault(key, {"count": 0, "total_sec": 0.0, "max_sec": 0.0})
        row["count"] += 1
        row["total_sec"] += seconds
        row["max_sec"] = max(row["max_sec"], seconds)

    def duration(self, key: str, seconds: float) -> None:
        with self._lock:
            self._duration_locked(key, seconds)

    def record_node_performance(self, timings: dict) -> None:
        """Aggregate per-node observations without retaining individual samples."""
        names = (("queue_wait_ms", "node_queue_wait"),
                 ("execution_ms", "node_execution"),
                 ("sync_wait_ms", "sync_wait"))
        with self._lock:
            for node_id, row in timings.items():
                for field, name in names:
                    if field in row:
                        seconds = row[field] / 1000.0
                        self._duration_locked(name, seconds)
                        self._duration_locked(f"{name}/{node_id}", seconds)

    def queue_size(self, key: str, size: int) -> None:
        with self._lock:
            row = self._queues.setdefault(key, {"current": 0, "peak": 0})
            row["current"] = size
            row["peak"] = max(row["peak"], size)

    def report(self) -> dict:
        with self._lock:
            elapsed = max(time.monotonic() - self._start, 1e-6)
            return {
                **self.metrics.to_dict(),
                "performance": {
                    "elapsed_sec": elapsed,
                    "rates_hz": {
                        **{
                            key: round((self.metrics.received_messages[key] - 1) / (last - first), 3)
                            if last > first else 0.0 for key, (first, last) in self._receive_windows.items()
                        }, **self._external_rates,
                    },
                    "saved_per_sec": self.metrics.samples_saved / elapsed,
                    "dag_per_sec": self._times.get("dag", {}).get("count", 0) / elapsed,
                    "queues": {key: dict(row) for key, row in self._queues.items()},
                    "timings": {key: dict(row) for key, row in self._times.items()},
                    "counts": dict(self._counts),
                },
            }

    def received_message(self, topic_key: str, received_at: float) -> None:
        with self._lock:
            self.metrics.received_messages[topic_key] += 1
            first, _ = self._receive_windows.get(topic_key, (received_at, received_at))
            self._receive_windows[topic_key] = first, received_at

    def cache_dropped(self, topic_key: str, reason: str) -> None:
        with self._lock:
            self.metrics.cache_dropped_messages[topic_key] += 1
            self.metrics.drop_reasons[reason] += 1

    def main_frame_event(self) -> None:
        with self._lock:
            self.metrics.main_frame_events += 1

    def main_frame_event_dropped(self, reason: str) -> None:
        with self._lock:
            self.metrics.main_frame_events_dropped += 1
            self.metrics.drop_reasons[reason] += 1

    def sample_started(self) -> None:
        with self._lock:
            self.metrics.samples_started += 1

    def sample_finished(self, result: NodeResult, reason: str = "") -> None:
        with self._lock:
            if result == NodeResult.OK:
                return
            if result == NodeResult.SKIP_SAMPLE:
                self.metrics.samples_skipped += 1
                if reason:
                    self.metrics.skip_reasons[reason] += 1
            elif result == NodeResult.FAIL_SAMPLE:
                self.metrics.samples_failed += 1
                if reason:
                    self.metrics.fail_reasons[reason] += 1
            elif result == NodeResult.CANCEL_SESSION:
                self.metrics.samples_canceled += 1
            elif result == NodeResult.FAIL_SESSION:
                self.metrics.samples_failed += 1
                if reason:
                    self.metrics.fail_reasons[reason] += 1

    def sample_saved(self) -> None:
        with self._lock:
            self.metrics.samples_saved += 1

    def warning(self) -> None:
        with self._lock:
            self.metrics.warnings += 1

    def error(self) -> None:
        with self._lock:
            self.metrics.errors += 1

    def save_output(self, path: str) -> None:
        with self._output_lock:
            if self.save_outputs_log is None:
                self.metrics.save_outputs.append(path)
            else:
                with self.save_outputs_log.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(path, ensure_ascii=False) + "\n")

