"""Typed values returned by DevLoop's Codex integration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from .config import JsonValue


class RunStatus(StrEnum):
    """Outcome categories for one non-interactive Codex invocation."""

    SUCCEEDED = "succeeded"
    CODEX_ERROR = "codex_error"
    EXECUTABLE_NOT_FOUND = "executable_not_found"
    TIMED_OUT = "timed_out"
    MISSING_FINAL_RESPONSE = "missing_final_response"
    INVALID_OUTPUT_SCHEMA = "invalid_output_schema"
    MALFORMED_STRUCTURED_RESPONSE = "malformed_structured_response"
    STRUCTURED_RESPONSE_SCHEMA_VIOLATION = "structured_response_schema_violation"


@dataclass(frozen=True, slots=True)
class RunPaths:
    """Files persisted for a run."""

    run_dir: Path
    prompt: Path
    events: Path
    stderr: Path
    response: Path
    metadata: Path
    output_schema: Path | None = None


@dataclass(frozen=True, slots=True)
class CodexUsage:
    """Token counters reported by the final Codex turn, when available."""

    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class CodexEvent:
    """A sanitized observable Codex JSONL event; raw JSONL remains on disk."""
    event_type: str
    payload: dict[str, Any]
    raw: str


@dataclass(frozen=True, slots=True)
class CodexRunResult:
    """The persisted, inspectable result of a Codex CLI execution."""

    status: RunStatus
    final_response: str | None
    exit_code: int | None
    duration_seconds: float
    paths: RunPaths
    error_message: str | None = None
    structured_response: JsonValue | None = None
    usage: CodexUsage = CodexUsage()
    thread_id: str | None = None
