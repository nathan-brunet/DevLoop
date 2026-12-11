"""Typed values returned by DevLoop's Codex integration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class RunStatus(StrEnum):
    """Outcome categories for one non-interactive Codex invocation."""

    SUCCEEDED = "succeeded"
    CODEX_ERROR = "codex_error"
    EXECUTABLE_NOT_FOUND = "executable_not_found"
    TIMED_OUT = "timed_out"
    MISSING_FINAL_RESPONSE = "missing_final_response"


@dataclass(frozen=True, slots=True)
class RunPaths:
    """Files persisted for a run."""

    run_dir: Path
    prompt: Path
    events: Path
    stderr: Path
    response: Path
    metadata: Path


@dataclass(frozen=True, slots=True)
class CodexRunResult:
    """The persisted, inspectable result of a Codex CLI execution."""

    status: RunStatus
    final_response: str | None
    exit_code: int | None
    duration_seconds: float
    paths: RunPaths
    error_message: str | None = None
