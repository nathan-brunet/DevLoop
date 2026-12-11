"""Persistent, atomically updated state for one DevLoop orchestration run."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class WorkflowStatus(StrEnum):
    SUCCEEDED = "succeeded"
    BLOCKED = "blocked"
    FAILED = "failed"
    MAX_CORRECTIONS_REACHED = "max_corrections_reached"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class RunPaths:
    run_dir: Path
    task: Path
    config: Path
    state: Path
    events: Path
    report: Path


class RunStateStore:
    """Append-only event log plus replace-atomic JSON snapshots."""

    def __init__(self, runs_dir: Path | str, task_text: str, config: dict[str, Any]) -> None:
        run_id = f"workflow-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
        run_dir = Path(runs_dir).resolve() / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        self.paths = RunPaths(run_dir, run_dir / "task.md", run_dir / "config.json", run_dir / "state.json",
                              run_dir / "events.jsonl", run_dir / "report.json")
        self.paths.task.write_text(task_text, encoding="utf-8")
        self._write_json(self.paths.config, config)
        self.paths.events.write_text("", encoding="utf-8")

    def event(self, name: str, **values: Any) -> None:
        record = {"at": datetime.now(UTC).isoformat(), "event": name, **values}
        with self.paths.events.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def save_state(self, state: dict[str, Any]) -> None:
        self._write_json(self.paths.state, state)

    def update_config(self, config: dict[str, Any]) -> None:
        self._write_json(self.paths.config, config)

    def save_report(self, report: dict[str, Any]) -> None:
        self._write_json(self.paths.report, report)

    @staticmethod
    def _write_json(path: Path, value: dict[str, Any]) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, path)
