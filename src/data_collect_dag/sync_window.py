"""Source-time window rules shared by acquisition and retrospective diagnostics."""

import math
from typing import Optional, Tuple


def offset_bounds(config: dict) -> Tuple[int, int]:
    if "min_offset_ms" in config:
        return math.ceil(config["min_offset_ms"] * 1e6), math.floor(config["max_offset_ms"] * 1e6)
    limit_ms = float(config.get("max_time_diff_ms", 50.0))
    if config.get("strategy") == "latest_before":
        return -math.floor(limit_ms / 1000.0 * 1e9), 0
    limit_ns = int(limit_ms * 1e6)
    return -limit_ns, limit_ns


def offset_distance(offset_ns: int, low_ns: int, high_ns: int) -> Optional[int]:
    return abs(offset_ns) if low_ns <= offset_ns <= high_ns else None
