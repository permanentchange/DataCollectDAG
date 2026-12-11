from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional

from data_collect_dag.dag_timing import note_cache_query, wait_for_input
from data_collect_dag.models import CachePolicy, FrameLike
from data_collect_dag.sync_window import offset_distance


@dataclass
class CachedFrame:
    frame: FrameLike
    arrival_ns: int

    @property
    def source_timestamp_ns(self) -> int:
        return int(self.frame.meta.source_timestamp_ns)


class SessionInputCache:
    def __init__(self, policies: Dict[str, CachePolicy]) -> None:
        self._policies = dict(policies)
        self._buffers: Dict[str, Deque[CachedFrame]] = defaultdict(deque)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self.generation = 0
        self._evicted: Dict[str, int] = {}

    def append(self, topic_key: str, frame: FrameLike, arrival_ns: Optional[int] = None) -> List[str]:
        dropped_reasons: List[str] = []
        with self._condition:
            policy = self._policies[topic_key]
            buffer = self._buffers[topic_key]
            arrival_ns = frame.meta.receive_timestamp_ns if arrival_ns is None else arrival_ns
            cutoff_ns = arrival_ns - int(policy.max_age_sec * 1_000_000_000)
            while buffer and buffer[0].arrival_ns < cutoff_ns:
                self._evicted[topic_key] = buffer.popleft().source_timestamp_ns
                dropped_reasons.append("cache_age_expired")
            buffer.append(CachedFrame(frame, arrival_ns))
            while len(buffer) > policy.max_frames:
                self._evicted[topic_key] = buffer.popleft().source_timestamp_ns
                dropped_reasons.append("cache_max_frames")
            self._condition.notify_all()
        return dropped_reasons

    def continuous_history(self, key: str, reference_ns: int, now_ns: int,
                           min_span_ns: int, max_gap_ns: int, before_ns: int = 0):
        """Return count/span of a fresh, ordered cache suffix, or None.

        Readiness is a warmup check, not a replacement for the DAG's exact
        synchronization and pose-coverage checks. Use the same monotonic arrival
        timebase as append() for cache age and freshness.
        """
        with self._lock:
            rows = self._buffers.get(key)
            if not rows:
                return None
            latest = rows[-1]
            end = latest.source_timestamp_ns
            if end < reference_ns - max_gap_ns or now_ns - latest.arrival_ns > max_gap_ns:
                return None
            cutoff = now_ns - int(self._policies[key].max_age_sec * 1e9)
            previous = end
            count = 0
            for row in reversed(rows):
                stamp = row.source_timestamp_ns
                if row.arrival_ns < cutoff or (count and not 0 < previous - stamp <= max_gap_ns):
                    break
                count += 1
                previous = stamp
                if end - stamp >= min_span_ns and stamp <= reference_ns - before_ns:
                    return count, end - stamp
            return None

    def query_nearest(self, topic_key: str, timestamp_ns: int, max_time_diff_ms: float) -> Optional[FrameLike]:
        note_cache_query()
        with self._lock:
            best = None
            best_abs = None
            limit_ns = int(max_time_diff_ms * 1_000_000)
            for item in self._buffers.get(topic_key, ()):
                delta = offset_distance(item.source_timestamp_ns - int(timestamp_ns), -limit_ns, limit_ns)
                if delta is None:
                    continue
                if best is None or delta < best_abs:
                    best = item.frame
                    best_abs = delta
            return best

    def clear(self) -> None:
        with self._condition:
            self._buffers.clear()
            self._evicted.clear()
            self.generation += 1
            self._condition.notify_all()

    def query_latest_before(self, topic_key: str, timestamp_ns: int, max_age_sec: float) -> Optional[FrameLike]:
        note_cache_query()
        with self._lock:
            timestamp_ns = int(timestamp_ns)
            max_age_ns = max_age_sec * 1_000_000_000
            best = None
            for item in self._buffers.get(topic_key, ()):
                if (0 <= timestamp_ns - item.source_timestamp_ns <= max_age_ns
                        and (best is None or item.source_timestamp_ns >= best.meta.source_timestamp_ns)):
                    best = item.frame
            return best

    def query_range(self, topic_key: str, start_time_ns: int, end_time_ns: int) -> List[FrameLike]:
        note_cache_query()
        with self._lock:
            return [
                item.frame
                for item in self._buffers.get(topic_key, ())
                if int(start_time_ns) <= item.source_timestamp_ns <= int(end_time_ns)
            ]

    def wait_nearest(self, topic_key: str, timestamp_ns: int, max_time_diff_ms: float, timeout_ms: int) -> Optional[FrameLike]:
        note_cache_query()
        deadline = time.monotonic() + float(timeout_ms) / 1000.0
        with self._condition:
            while True:
                matched = self.query_nearest(topic_key, timestamp_ns, max_time_diff_ms)
                if matched is not None:
                    return matched
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                wait_for_input(self._condition, remaining)


    def wait_window(self, key: str, stamp: int, low_ns: int, high_ns: int,
                    deadline: float, generation: int):
        """Return the closest source observation and distinguish expired and missing data."""
        note_cache_query()
        with self._condition:
            while generation == self.generation:
                rows = self._buffers.get(key, ())
                best = None
                best_abs = float("inf")
                for row in reversed(rows):
                    distance = offset_distance(row.source_timestamp_ns - stamp, low_ns, high_ns)
                    if distance is not None and distance <= best_abs:
                        best, best_abs = row.frame, distance
                if best is not None:
                    return best, ""
                if rows and rows[-1].source_timestamp_ns >= stamp + high_ns:
                    reason = ("history_evicted" if self._evicted.get(key, -1) >= stamp + low_ns
                              else "outside_window")
                    return None, reason
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, ("stream_behind" if rows else "no_messages")
                wait_for_input(self._condition, remaining)
            return None, "input_boundary"

    def wait_span(self, key: str, start_ns: int, end_ns: int, max_gap_ns: int,
                  deadline: float, generation: int):
        note_cache_query()
        with self._condition:
            while generation == self.generation:
                rows = self._buffers.get(key, ())
                if rows and rows[0].source_timestamp_ns > start_ns and rows[-1].source_timestamp_ns >= end_ns:
                    return (), "pose_history_missing"
                if rows and rows[-1].source_timestamp_ns >= end_ns:
                    span = []
                    for row in rows:
                        if row.source_timestamp_ns <= start_ns:
                            span[:] = [row.frame]
                            continue
                        if not span:
                            break
                        if row.source_timestamp_ns - span[-1].meta.source_timestamp_ns > max_gap_ns:
                            return (), "pose_gap"
                        span.append(row.frame)
                        if row.source_timestamp_ns >= end_ns:
                            return tuple(span), ""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return (), "pose_timeout"
                wait_for_input(self._condition, remaining)
            return (), "input_boundary"
