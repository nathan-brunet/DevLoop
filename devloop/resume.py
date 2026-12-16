"""Validation of persisted worktree workflows before a deterministic resume."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .run_state import RunPaths, RunStateStore, WorkflowStatus
from .test_runner import project_fingerprint
from .workspace import WorkspaceInfo
from .test_runner import evidence_has_effective_validation

PERSISTENCE_FORMAT_VERSION = 2


@dataclass(frozen=True, slots=True)
class ResumePlan:
    workflow_id: str
    paths: RunPaths
    config: dict[str, Any]
    state: dict[str, Any]
    workspace: WorkspaceInfo
    next_step: str
    reason: str
    existing_checkpoint: str | None = None


class ResumeManager:
    """Load only a verifiable interrupted worktree workflow.

    This manager deliberately refuses ambiguous developer/correction operations: a
    process may have modified files before producing a durable report.
    """

    def __init__(self, runs_dir: Path | str) -> None:
        self._runs_dir = Path(runs_dir).resolve()

    def inspect(self, workflow_id: str) -> ResumePlan:
        if not workflow_id.startswith("workflow-") or Path(workflow_id).name != workflow_id:
            raise ValueError("invalid workflow identifier")
        store = RunStateStore.open(self._runs_dir / workflow_id)
        config, state = store.load_config(), store.load_state()
        if config.get("multi_component_scope") is not None or config.get("test_preset") == "multi-component":
            raise ValueError("multi-component child workflows may only resume through the Project Orchestrator")
        if config.get("persistence_format") != PERSISTENCE_FORMAT_VERSION or state.get("persistence_format") != PERSISTENCE_FORMAT_VERSION:
            raise ValueError("workflow persistence format is incompatible")
        if config.get("workflow_id") != workflow_id or state.get("workflow_id") != workflow_id:
            raise ValueError("workflow identifier does not match persisted state")
        if config.get("workspace_mode") != "worktree":
            raise ValueError("only worktree workflows can be resumed")
        workspace = _workspace(config)
        lock_name = hashlib.sha256(str(workspace.original_project_dir.resolve()).encode("utf-8")).hexdigest() + ".lock"
        if (self._runs_dir / "locks" / lock_name).exists():
            raise ValueError("workflow appears to be active; its project lock is still present")
        phase = str(state.get("phase", ""))
        if phase in {str(WorkflowStatus.INTERRUPTED), str(WorkflowStatus.TIMED_OUT)}:
            phase = str(state.get("interrupted_from") or phase)
        expected_head = str(state.get("expected_head", ""))
        head = _verify_workspace(workspace, expected_head, allow_checkpoint_recovery=phase == "checkpoint_intent")
        task_text = store.paths.task.read_text(encoding="utf-8")
        if _digest(task_text) != state.get("task_sha256"):
            raise ValueError("saved original task integrity check failed")
        task_source = Path(str(config.get("task", ""))).expanduser().resolve()
        try:
            task_path = workspace.workspace_dir / task_source.relative_to(workspace.original_project_dir)
        except ValueError:
            task_path = task_source
        if not task_path.is_file() or task_path.read_text(encoding="utf-8") != task_text:
            raise ValueError("original task changed outside the workflow")
        protected = state.get("protected_files", {})
        if not isinstance(protected, dict) or _protected_changed(workspace.workspace_dir, protected):
            raise ValueError("protected files changed outside the workflow")
        expected_fingerprint = state.get("expected_fingerprint")
        if not isinstance(expected_fingerprint, str) or project_fingerprint(workspace.workspace_dir) != expected_fingerprint:
            raise ValueError("workspace changed outside the workflow")
        recovery_failed = phase == str(WorkflowStatus.FAILED) and _recoverable_missing_problems(store)
        if phase in {str(WorkflowStatus.SUCCEEDED), str(WorkflowStatus.BLOCKED), str(WorkflowStatus.FAILED),
                     str(WorkflowStatus.MAX_CORRECTIONS_REACHED), "integrity_failed", "checkpointed"}:
            if not recovery_failed: raise ValueError("workflow is already terminal or cannot be safely resumed")
        if phase in {"implementation_running", "correction_running"}:
            raise ValueError("Developer operation was interrupted; its partial work requires human intervention")
        next_step = _next_step(phase, state)
        if next_step == "checkpoint":
            review = state.get("last_reviewer_report")
            tests = state.get("last_test_report")
            if not isinstance(review, dict) or review.get("report_status") != "approved":
                raise ValueError("checkpoint intent lacks a valid approved review")
            if (not isinstance(tests, dict) or tests.get("status") != "passed" or
                    tests.get("project_fingerprint") != expected_fingerprint or
                    not evidence_has_effective_validation(
                        tests, expected_profile=str(config.get("test_preset", "")), allow_legacy_status=True
                    )):
                raise ValueError("checkpoint intent lacks matching passing test evidence")
            if config.get("test_backend") == "docker" and (tests.get("backend") != "docker" or
                    not isinstance(tests.get("image_identity"), str) or not isinstance(tests.get("snapshot_fingerprint"), str) or
                    tests.get("cleanup") != "removed"):
                raise ValueError("checkpoint intent lacks coherent Docker cleanup evidence")
        if next_step == "correction" and int(state.get("corrections", -1)) >= int(config.get("max_corrections", -1)):
            raise ValueError("workflow has reached its correction limit")
        existing = head if phase == "checkpoint_intent" and head != expected_head else None
        if existing is not None:
            parent = _git(workspace.workspace_dir, "rev-parse", "HEAD^")
            message = _git(workspace.workspace_dir, "log", "-1", "--format=%B")
            dirty = _git(workspace.workspace_dir, "status", "--porcelain")
            if parent != expected_head or f"Workflow: {workflow_id}" not in message or dirty:
                raise ValueError("checkpoint state is ambiguous after interruption")
        return ResumePlan(workflow_id, store.paths, config, state, workspace, next_step,
                          f"resume after {phase or 'unknown phase'}", existing)


def _workspace(config: dict[str, Any]) -> WorkspaceInfo:
    try:
        return WorkspaceInfo(str(config["workspace_id"]), Path(str(config["original_project_dir"])),
                             Path(str(config["workspace_dir"])), str(config["workspace_branch"]),
                             str(config["base_commit"]))
    except (KeyError, TypeError) as exc:
        raise ValueError("workflow workspace metadata is incomplete") from exc


def _verify_workspace(workspace: WorkspaceInfo, expected_head: str, *, allow_checkpoint_recovery: bool = False) -> str:
    if not workspace.workspace_dir.is_dir() or not (workspace.workspace_dir / ".git").exists():
        raise ValueError("workflow worktree no longer exists")
    branch = _git(workspace.workspace_dir, "branch", "--show-current")
    head = _git(workspace.workspace_dir, "rev-parse", "HEAD")
    if branch != workspace.workspace_branch or branch != f"devloop/{workspace.workspace_id}":
        raise ValueError("workflow worktree branch changed unexpectedly")
    if head != expected_head and not allow_checkpoint_recovery:
        raise ValueError("workflow worktree HEAD changed unexpectedly")
    return head


def _git(project: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode:
        raise ValueError("unable to validate workflow Git state")
    return completed.stdout.strip()


def _protected_changed(project: Path, expected: dict[str, Any]) -> bool:
    for name, digest in expected.items():
        path = project / str(name)
        if not path.is_file() or _digest(path.read_bytes()) != digest:
            return True
    return False


def _digest(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def _next_step(phase: str, state: dict[str, Any]) -> str:
    if phase == "failed" and state.get("next_step") == "correction": return "correction"
    if phase == "budget_exhausted":
        explicit = state.get("next_step")
        if explicit in {"tests", "review", "correction", "checkpoint"}: return str(explicit)
        raise ValueError("budget-exhausted workflow has no resumable step")
    if phase == "testing_running":
        return "tests"
    if phase == "review_running":
        return "review"
    explicit = state.get("next_step")
    if explicit in {"tests", "review", "correction", "checkpoint"}:
        return str(explicit)
    if phase in {"implemented", "repair_started", "corrected", str(WorkflowStatus.INTERRUPTED), str(WorkflowStatus.TIMED_OUT)}:
        return "tests"
    if phase == "tested":
        return "review"
    if phase == "reviewed":
        return "correction"
    if phase == "checkpoint_intent":
        return "checkpoint"
    raise ValueError("workflow phase cannot be resumed safely")

def _recoverable_missing_problems(store: RunStateStore) -> bool:
    report = store._load_json(store.paths.report, "workflow report") if store.paths.report.is_file() else None
    return bool(isinstance(report, dict) and report.get("reason") == "saved correction problems are unavailable")
