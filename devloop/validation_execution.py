"""Trusted local validation executors selected by technical profiles."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ValidationExecution:
    """Raw, non-agent output of a DevLoop-owned validation operation."""

    exit_code: int | None
    stdout: str
    stderr: str


class LocalValidationExecutor(Protocol):
    """A code-owned executor. It never receives commands from a target."""

    def run(self, project: Path, *, timeout_seconds: float) -> ValidationExecution: ...
