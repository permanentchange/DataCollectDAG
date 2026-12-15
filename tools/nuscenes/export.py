#!/usr/bin/env python3
"""Compatibility entry point for the installed Custom nuScenes exporter."""
from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    repository = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repository))
    sys.path.insert(0, str(repository / "src"))

from data_collect_dag import nuscenes_export as _implementation

# Preserve the module-level helper API used by existing scripts and tests.
for _name in dir(_implementation):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_implementation, _name)

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
