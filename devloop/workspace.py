"""Git worktree creation for isolated DevLoop executions."""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class WorkspaceInfo:
    workspace_id: str
    original_project_dir: Path
    workspace_dir: Path
    workspace_branch: str
    base_commit: str


class WorkspaceManager:
    """Create and retain one branch-backed Git worktree without destructive Git operations."""

    def __init__(self, *, workspaces_dir: Path | str | None = None) -> None:
        self._workspaces_dir = Path(workspaces_dir) if workspaces_dir is not None else _devloop_root() / "workspaces"

    def create(self, project_dir: Path | str, *, workspace_id: str | None = None) -> WorkspaceInfo:
        original = Path(project_dir).expanduser().resolve()
        if not original.is_dir():
            raise ValueError(f"target project is not a directory: {original}")
        top_level = Path(self._git(original, "rev-parse", "--show-toplevel")).resolve()
        if top_level != original:
            raise ValueError("worktree source must be the original repository root")
        if _common_git_dir(original) == _common_git_dir(_devloop_root()):
            raise ValueError("DevLoop itself or one of its worktrees cannot be targeted")
        if self._git(original, "status", "--porcelain"):
            raise ValueError("worktree source must have no uncommitted changes")
        base_commit = self._git(original, "rev-parse", "HEAD")
        workspace_id = workspace_id or f"{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
        workspace_dir = (self._workspaces_dir.resolve() / workspace_id)
        if workspace_dir.exists():
            raise ValueError(f"workspace destination already exists: {workspace_dir}")
        if _is_within(workspace_dir, original):
            raise ValueError("workspace destination cannot be inside the original project")
        branch = f"devloop/{workspace_id}"
        if self._branch_exists(original, branch):
            raise ValueError(f"workspace branch already exists: {branch}")
        workspace_dir.parent.mkdir(parents=True, exist_ok=True)
        self._run(["git", "-C", str(original), "worktree", "add", "-b", branch, str(workspace_dir), base_commit])
        info = WorkspaceInfo(workspace_id, original, workspace_dir, branch, base_commit)
        self._verify(info)
        return info

    def _verify(self, info: WorkspaceInfo) -> None:
        if not info.workspace_dir.is_dir() or not (info.workspace_dir / ".git").exists():
            raise ValueError("created workspace is not initialized")
        if self._git(info.workspace_dir, "rev-parse", "HEAD") != info.base_commit:
            raise ValueError("workspace was not initialized at the expected commit")
        branch = self._git(info.workspace_dir, "branch", "--show-current")
        if branch != info.workspace_branch:
            raise ValueError("workspace is not on its dedicated branch")

    def _branch_exists(self, project: Path, branch: str) -> bool:
        completed = self._run(["git", "-C", str(project), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
        return completed.returncode == 0

    def _git(self, project: Path, *arguments: str) -> str:
        return self._run(["git", "-C", str(project), *arguments]).stdout.strip()

    @staticmethod
    def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(command, text=True, encoding="utf-8", errors="replace", capture_output=True,
                                   check=False)
        if check and completed.returncode != 0:
            raise ValueError(f"Git command failed: {completed.stderr.strip() or ' '.join(command)}")
        return completed


def _common_git_dir(project: Path) -> Path:
    completed = subprocess.run(["git", "-C", str(project), "rev-parse", "--git-common-dir"], text=True,
                               encoding="utf-8", errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError(f"not a Git repository: {project}")
    common = Path(completed.stdout.strip())
    return common.resolve() if common.is_absolute() else (project / common).resolve()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _devloop_root() -> Path:
    return Path(__file__).resolve().parents[1]
