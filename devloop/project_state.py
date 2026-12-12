"""Versioned, atomically persisted evidence for one Project Run."""
from __future__ import annotations
import json, os
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1

class ProjectStateStore:
    def __init__(self, directory: Path) -> None:
        self.path = directory / "project-state.json"

    def save(self, state: dict[str, Any]) -> None:
        value = {**state, "format_version": FORMAT_VERSION}
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, self.path)

    def load(self) -> dict[str, Any]:
        try: value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc: raise ValueError("project state is unavailable") from exc
        if not isinstance(value, dict) or value.get("format_version") != FORMAT_VERSION: raise ValueError("project state format is invalid")
        return value
