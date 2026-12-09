"""Bounded per-topic clock epochs and source-history expiry diagnostics."""
from dataclasses import dataclass
import math
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


@dataclass
class InputHead:
    timestamp_ns: Optional[int]
    received: float
    epoch: int


class InputClocks:
    def __init__(self) -> None:
        self.epoch = 0
        self.heads: Dict[str, InputHead] = {}

    def update(self, key: str, timestamp_ns: int, received: float) -> Tuple[bool, bool]:
        previous = self.heads.get(key)
        epoch = previous.epoch if previous is not None else self.epoch
        if previous is not None and previous.timestamp_ns is not None and timestamp_ns < previous.timestamp_ns:
            epoch += 1
        advanced = epoch > self.epoch
        if advanced:
            self.epoch = epoch
        self.heads[key] = InputHead(timestamp_ns, received, epoch)
        return advanced, epoch == self.epoch

    def reconnect(self, keys: Sequence[str]) -> None:
        for key in keys:
            self.heads[key] = InputHead(None, 0.0, self.epoch)


def expired_windows(snapshot: Dict[str, List[Any]], selected: Dict[str, Any],
                    sync: Dict[str, Any]) -> List[str]:
    """A monotonic stream has already advanced beyond this candidate's window."""
    expired = []
    for key, rule in sync["rules"].items():
        parent = selected.get(rule["reference_key"])
        rows = snapshot.get(key, ())
        if parent is not None and rows:
            upper = parent.meta.source_timestamp_ns + math.floor(rule["max_offset_ms"] * 1e6)
            if min(row.meta.source_timestamp_ns for row in rows) > upper:
                expired.append(key)
    return expired


def lagging_inputs(clocks: InputClocks, snapshot: Dict[str, List[Any]], sync: Dict[str, Any],
                   speed_key: Optional[str], pose_key: str, speed_age_ms: float,
                   now: float) -> Tuple[Set[str], Dict[str, Any]]:
    root = sync["reference_key"]
    needed = {root, *sync["rules"]}
    if speed_key is not None:
        needed.add(speed_key)
    freshness = max(sync["wait_timeout_ms"], speed_age_ms, sync["max_main_gap_ms"] * 2) / 1000.0
    fresh = {key: head for key, head in clocks.heads.items()
             if head.timestamp_ns is not None and 0 <= now - head.received <= freshness}
    diagnostics = {"epoch": clocks.epoch, "heads": {
        key: {"timestamp_ns": str(head.timestamp_ns), "epoch": head.epoch,
              "receive_age_ms": round((now-head.received)*1000, 1)} for key, head in fresh.items()}}
    old = {key for key in needed if key in fresh and fresh[key].epoch < clocks.epoch}
    if old:
        diagnostics["reason"] = "epoch_unaligned"
        return old, diagnostics
    root_head = fresh.get(root)
    if root_head is None or root_head.epoch != clocks.epoch:
        return set(), diagnostics
    timestamp = root_head.timestamp_ns
    # A previously unseen delayed image can first arrive from the previous loop.
    # Two agreeing small control streams identify that case without interpreting
    # a whole-period positive skew as lag in every other sensor.
    speed, pose = fresh.get(speed_key), fresh.get(pose_key)
    if (speed is not None and pose is not None and speed.epoch == pose.epoch == clocks.epoch
            and abs(speed.timestamp_ns-pose.timestamp_ns) <= speed_age_ms*1e6
            and timestamp-speed.timestamp_ns > speed_age_ms*1e6):
        diagnostics["reason"] = "reference_ahead_of_control_clock"
        return {root}, diagnostics
    bounds = {root: (0, 0)}
    lagging = set()
    for key, rule in sync["rules"].items():
        low, high = bounds[rule["reference_key"]]
        low += math.ceil(rule["min_offset_ms"]*1e6)
        high += math.floor(rule["max_offset_ms"]*1e6)
        bounds[key] = low, high
        head = fresh.get(key)
        if head is None or head.epoch != clocks.epoch:
            continue
        rows = snapshot.get(key, ())
        if rows and min(row.meta.source_timestamp_ns for row in rows) > timestamp+high:
            diagnostics["reason"] = "reference_history_expired"
            return {root}, diagnostics
        if head.timestamp_ns < timestamp+low:
            lagging.add(key)
    diagnostics["reason"] = "source_stream_behind"
    return lagging, diagnostics
