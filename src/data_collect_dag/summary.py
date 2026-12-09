from __future__ import annotations

import json
from pathlib import Path

from data_collect_dag.io_utils import write_json
from data_collect_dag.models import SessionSummary


class SummaryWriter:
    def write(self, path: Path, summary: SessionSummary) -> None:
        document = {key: value for key, value in vars(summary).items() if key != "save_outputs_log"}
        log = summary.save_outputs_log
        if log is None or not log.is_file():
            write_json(path, document)
            return
        document.pop("save_outputs")
        header = json.dumps(document, ensure_ascii=False, indent=2)
        temporary = path.with_suffix(".tmp")
        with log.open(encoding="utf-8") as source, temporary.open("w", encoding="utf-8") as stream:
            stream.write(header[:-2] + ',\n  "save_outputs": [')
            for index, line in enumerate(source):
                stream.write(",\n" if index else "\n")
                stream.write("    " + line.rstrip("\n"))
            stream.write("\n  ]\n}\n")
        temporary.replace(path)
        log.unlink()
