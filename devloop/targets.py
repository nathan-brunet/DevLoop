"""Validation shared by agents and local deterministic tools."""

from __future__ import annotations

from subprocess import run as subprocess_run
from pathlib import Path


def validate_git_target_project(project_dir: Path | str, *, require_clean: bool) -> Path:
    """Validate a distinct Git target while optionally allowing work in progress."""
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"target project is not a directory: {project}")
    if project == devloop_root():
        raise ValueError("DevLoop itself cannot be used as the target project")
    completed = subprocess_run(["git", "-C", str(project), "status", "--porcelain"], text=True,
                                encoding="utf-8", errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError(f"target project is not a Git repository: {project}")
    if require_clean and completed.stdout.strip():
        raise ValueError(f"target project has uncommitted changes: {project}")
    return project


def devloop_root() -> Path:
    return Path(__file__).resolve().parents[1]
