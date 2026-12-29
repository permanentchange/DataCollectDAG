"""Console progress for export commands; importing this module needs only stdlib."""
from __future__ import annotations

import sys
import threading
import time
from typing import Any, Dict, Optional, TextIO


class ExportProgressLogger:
    """Keep only the latest state and emit heartbeats while a group is busy."""

    def __init__(self, source: Any, output: Any, *, interval: float = 2.0,
                 stream: Optional[TextIO] = None) -> None:
        self.source, self.output = source, output
        self.interval = interval
        self.stream = stream
        self._lock = threading.Lock()
        self._output_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._disabled = False
        self._state: Dict[str, Any] = {"stage": "prepare"}
        self._started = self._stage_started = self._operation_started = time.monotonic()

    def __enter__(self) -> "ExportProgressLogger":
        if self.stream is None:
            self.stream = sys.stderr
        self._started = self._stage_started = self._operation_started = time.monotonic()
        self._emit("started")
        self._thread = threading.Thread(target=self._heartbeat, name="export-progress", daemon=True)
        self._thread.start()
        return self

    def update(self, event: Dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            changed = event.get("stage", self._state["stage"]) != self._state["stage"]
            if changed:
                self._stage_started = now
                self._state.update(operation=None, sensor=None, frame_index=None)
            before = tuple(self._state.get(k) for k in ("operation", "sensor", "frame_index"))
            self._state.update(event)
            after = tuple(self._state.get(k) for k in ("operation", "sensor", "frame_index"))
            if changed or before != after:
                self._operation_started = now
        if changed or "event" in event:
            self._emit(event.get("event", "stage"))

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.interval):
            self._emit("progress")

    def _emit(self, event: str) -> None:
        # Progress is diagnostic: a closed stderr must not fail dataset export.
        with self._output_lock:
            if self._disabled:
                return
            now = time.monotonic()
            with self._lock:
                state = dict(self._state)
                elapsed = now - self._started
                stage_elapsed = now - self._stage_started
                operation_elapsed = now - self._operation_started
            fields = [f"event={event}", f"stage={state['stage']}",
                      f"elapsed_sec={elapsed:.1f}", f"stage_elapsed_sec={stage_elapsed:.1f}"]
            if event == "started":
                fields.extend((f"source={self.source}", f"output={self.output}"))
            if state.get("recording") is not None:
                fields.extend((f"recording={state['recording']}",
                               f"recording_number={state['recording_index']}/{state['recordings_total']}"))
            if "processed" in state:
                total = state.get("total")
                fields.append(f"groups={state['processed']}/{'?' if total is None else total}")
                fields.extend(f"{key}={state[key]}" for key in ("valid", "excluded") if key in state)
            for key in ("phase", "frame_index", "sensor", "operation"):
                if state.get(key) is not None:
                    fields.append(f"{key}={state[key]}")
            if state.get("operation") is not None:
                fields.append(f"operation_elapsed_sec={operation_elapsed:.1f}")
            try:
                self.stream.write("export " + " ".join(fields) + "\n")
                self.stream.flush()
            except (OSError, ValueError):
                self._disabled = True

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if exc_type is None:
            event = "completed"
        elif issubclass(exc_type, KeyboardInterrupt):
            event = "interrupted"
        else:
            event = "failed"
        self._emit(event)
