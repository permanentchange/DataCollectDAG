"""Source-time matching for a validated, rooted graph of media sensors."""
import math
from typing import Any, Dict, List, Tuple


def match_group(snapshot: Dict[str, List[Any]], reference: Any, sync: Dict[str, Any],
                minimum_ns: int = 0) -> Tuple[Dict[str, Any], List[str]]:
    selected = {sync["reference_key"]: reference}
    missing = []
    # Config normalization orders parents before children, independent of YAML order.
    for key, rule in sync["rules"].items():
        parent = selected.get(rule["reference_key"])
        if parent is None:
            missing.append(key)
            continue
        timestamp = parent.meta.source_timestamp_ns
        lower = math.ceil(rule["min_offset_ms"] * 1_000_000)
        upper = math.floor(rule["max_offset_ms"] * 1_000_000)
        candidates = [frame for frame in snapshot.get(key, ())
                      if frame.meta.source_timestamp_ns >= minimum_ns
                      and lower <= frame.meta.source_timestamp_ns - timestamp <= upper]
        best = min(candidates, key=lambda frame: (
            abs(frame.meta.source_timestamp_ns - timestamp), frame.meta.source_timestamp_ns,
            frame.meta.receive_timestamp_ns), default=None)
        if best is None:
            missing.append(key)
        else:
            selected[key] = best
    return selected, missing
