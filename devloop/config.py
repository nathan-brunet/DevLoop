"""Configuration values and validation for Codex runs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, TypeAlias


SANDBOXES = frozenset({"read-only", "workspace-write", "danger-full-access"})
DEFAULT_TIMEOUT_SECONDS = 300.0

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]


@dataclass(frozen=True, slots=True)
class CodexRunConfig:
    """Options supplied for a single Codex invocation.

    ``model`` deliberately defaults to ``None`` so Codex can use its own configured
    default rather than DevLoop imposing one.
    """

    prompt: str
    project_dir: Path
    sandbox: str = "workspace-write"
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    model: str | None = None
    reasoning_effort: str | None = None
    runs_dir: Path | None = None
    output_schema: Mapping[str, JsonValue] | None = None

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            raise ValueError("prompt must not be empty")
        if self.sandbox not in SANDBOXES:
            raise ValueError(f"sandbox must be one of: {', '.join(sorted(SANDBOXES))}")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
