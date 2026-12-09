"""Track source clock epochs for independent sensor streams."""
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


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
