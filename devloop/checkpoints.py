"""Deterministic Git checkpoints for approved DevLoop worktrees."""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .tasks import DevelopmentTask
from .test_runner import TestStatus, project_fingerprint
from .workspace import WorkspaceInfo


class CheckpointStatus(StrEnum):
    CREATED = "created"
    NO_CHANGES = "no_changes"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class CheckpointReport:
    status: CheckpointStatus
    commit_hash: str | None
    parent_commit: str | None
    branch: str | None
    message: str | None
    files: tuple[str, ...]
    approved_fingerprint: str
    duration_seconds: float
    error_message: str | None = None


class CheckpointManager:
    """Commit exactly an approved worktree state, without hooks or implicit file selection."""

    def create(
        self,
        workspace: WorkspaceInfo,
        task: DevelopmentTask,
        *,
        expected_head: str,
        approved_fingerprint: str,
        corrections: int,
        tests_status: TestStatus,
        reviewer_status: str,
        protected_files_modified: tuple[str, ...] = (),
        workflow_id: str | None = None,
    ) -> CheckpointReport:
        started = time.monotonic()
        message = _message(task, workflow_id, corrections, tests_status, reviewer_status)
        try:
            self._verify_workspace(workspace, expected_head)
            if tests_status is not TestStatus.PASSED or reviewer_status != "approved":
                raise ValueError("checkpoint requires passing independent tests and an approved review")
            if protected_files_modified:
                raise ValueError("checkpoint refused: protected files were modified")
            if project_fingerprint(workspace.workspace_dir) != approved_fingerprint:
                raise ValueError("checkpoint refused: approved project fingerprint is stale")
            if self._git(workspace.workspace_dir, "diff", "--cached", "--quiet", check=False).returncode != 0:
                raise ValueError("checkpoint refused: index already contains staged changes")
            files = self._changed_files(workspace.workspace_dir)
            if not files:
                return CheckpointReport(CheckpointStatus.NO_CHANGES, None, expected_head, workspace.workspace_branch,
                                        message, (), approved_fingerprint, time.monotonic() - started)
            sensitive = [path for path in files if _sensitive(path)]
            if sensitive:
                raise ValueError("checkpoint refused: sensitive or unexpected files: " + ", ".join(sensitive))
            self._git(workspace.workspace_dir, "add", "--", *files)
            if self._git(workspace.workspace_dir, "diff", "--cached", "--quiet", check=False).returncode == 0:
                raise ValueError("checkpoint refused: no staged content after file selection")
            if self._git(workspace.workspace_dir, "diff", "--quiet", check=False).returncode != 0:
                raise ValueError("checkpoint refused: staged content does not match approved worktree")
            if project_fingerprint(workspace.workspace_dir) != approved_fingerprint:
                raise ValueError("checkpoint refused: project changed before commit")
            self._commit(workspace.workspace_dir, message)
            commit_hash = self._git_text(workspace.workspace_dir, "rev-parse", "HEAD")
            parent = self._git_text(workspace.workspace_dir, "rev-parse", "HEAD^")
            if parent != expected_head or commit_hash == expected_head:
                raise ValueError("checkpoint commit did not have the expected parent")
            if self._git(workspace.workspace_dir, "diff", "--quiet", check=False).returncode != 0:
                raise ValueError("checkpoint commit left unstaged changes")
            return CheckpointReport(CheckpointStatus.CREATED, commit_hash, parent, workspace.workspace_branch,
                                    message, tuple(files), approved_fingerprint, time.monotonic() - started)
        except ValueError as exc:
            return CheckpointReport(CheckpointStatus.FAILED, None, expected_head, workspace.workspace_branch,
                                    message, (), approved_fingerprint, time.monotonic() - started, str(exc))

    def _verify_workspace(self, workspace: WorkspaceInfo, expected_head: str) -> None:
        if not workspace.workspace_dir.is_dir() or not (workspace.workspace_dir / ".git").exists():
            raise ValueError("checkpoint workspace is not initialized")
        if self._git_text(workspace.workspace_dir, "branch", "--show-current") != workspace.workspace_branch:
            raise ValueError("checkpoint workspace is on an unexpected branch")
        if workspace.workspace_branch != f"devloop/{workspace.workspace_id}":
            raise ValueError("checkpoint branch does not belong to this DevLoop workflow")
        if self._git_text(workspace.workspace_dir, "rev-parse", "HEAD") != expected_head:
            raise ValueError("checkpoint workspace HEAD changed unexpectedly")

    def _changed_files(self, project: Path) -> list[str]:
        tracked = _null_paths(self._git(project, "diff", "--name-only", "-z", "HEAD").stdout)
        untracked = _null_paths(self._git(project, "ls-files", "--others", "--exclude-standard", "-z").stdout)
        return sorted(set(tracked + untracked))

    def _commit(self, project: Path, message: str) -> None:
        hooks_path = project / ".devloop-no-hooks"
        self._git(project, "-c", f"core.hooksPath={hooks_path}", "-c", "commit.gpgSign=false", "commit", "-m", message)

    @staticmethod
    def _git(project: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                                   errors="replace", capture_output=True, check=False)
        if check and completed.returncode != 0:
            raise ValueError(f"Git command failed: {completed.stderr.strip() or ' '.join(arguments)}")
        return completed

    def _git_text(self, project: Path, *arguments: str) -> str:
        return self._git(project, *arguments).stdout.strip()


def _null_paths(value: str) -> list[str]:
    return [item for item in value.split("\0") if item]


def _sensitive(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    name = normalized.rsplit("/", 1)[-1]
    return bool(re.search(r"(^|/)(\.env|\.aws|id_rsa|credentials)(/|$)|\.(pem|key|p12|pfx)$|token|secret", normalized)) or name == ".env"


def _message(task: DevelopmentTask, workflow_id: str | None, corrections: int,
             tests_status: TestStatus, reviewer_status: str) -> str:
    lines = [f"devloop: complete {task.identifier}", "", f"Task: {task.title}"]
    if workflow_id:
        lines.append(f"Workflow: {workflow_id}")
    lines.extend([f"Corrections: {corrections}", f"Tests: {tests_status}", f"Reviewer: {reviewer_status}"])
    return "\n".join(lines)
