"""Deterministic develop/test/review/correct workflow."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .agents.developer import DeveloperAgent, DeveloperRun, validate_target_project
from .agents.reviewer import ReviewerAgent, ReviewerRun
from .checkpoints import CheckpointManager, CheckpointReport, CheckpointStatus
from .models import CodexUsage, RunStatus
from .run_state import RunPaths, RunStateStore, WorkflowStatus
from .tasks import DevelopmentTask, load_task
from .test_runner import TestReport, TestRunner, TestStatus, project_fingerprint
from .workspace import WorkspaceInfo, WorkspaceManager


class DeveloperWorkflowAgent(Protocol):
    def implement(self, task: DevelopmentTask, project_dir: Path, *, model: str | None, timeout_seconds: float) -> DeveloperRun: ...
    def _correct_controlled(self, task: DevelopmentTask, problems: tuple[str, ...], project_dir: Path, *,
                            expected_head: str, expected_fingerprint: str, model: str | None,
                            timeout_seconds: float, protected_paths: tuple[str, ...]) -> DeveloperRun: ...


class ReviewerWorkflowAgent(Protocol):
    def review(self, task: DevelopmentTask, project_dir: Path, *, developer_report: object | None,
               test_report: TestReport | None, base_ref: str, model: str | None,
               timeout_seconds: float) -> ReviewerRun: ...


class TestWorkflowRunner(Protocol):
    def run_preset(self, project_dir: Path, preset: str, *, allow_local_execution: bool,
                   timeout_seconds: float) -> TestReport: ...


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    project_dir: Path
    task_path: Path
    test_preset: str
    allow_local_test_execution: bool
    max_corrections: int = 3
    agent_timeout_seconds: float = 600.0
    test_timeout_seconds: float = 300.0
    run_timeout_seconds: float = 1800.0
    developer_model: str | None = None
    reviewer_model: str | None = None
    base_ref: str = "HEAD"
    mode: str = "develop"
    workspace_mode: str = "direct"
    checkpoint: bool = False

    def __post_init__(self) -> None:
        if self.max_corrections < 0 or self.agent_timeout_seconds <= 0 or self.test_timeout_seconds <= 0 or self.run_timeout_seconds <= 0:
            raise ValueError("orchestrator limits must be positive (max_corrections may be zero)")
        if self.mode not in {"develop", "repair"}:
            raise ValueError("mode must be develop or repair")
        if self.workspace_mode not in {"direct", "worktree"}:
            raise ValueError("workspace_mode must be direct or worktree")


@dataclass(frozen=True, slots=True)
class OrchestratorResult:
    status: WorkflowStatus
    reason: str
    duration_seconds: float
    iterations: int
    corrections: int
    paths: RunPaths
    final_reviewer_status: str | None
    final_test_status: TestStatus | None
    workspace: WorkspaceInfo | None = None
    checkpoint: CheckpointReport | None = None


class ProjectLock:
    """Advisory lock held outside the target repository for one local process."""

    def __init__(self, locks_dir: Path, project: Path) -> None:
        name = hashlib.sha256(str(project).encode("utf-8")).hexdigest() + ".lock"
        self.path = locks_dir / name

    def __enter__(self) -> "ProjectLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.open("x", encoding="utf-8").close()
        except FileExistsError as exc:
            raise ValueError("another DevLoop run already holds this target project lock") from exc
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class Orchestrator:
    """Coordinates existing agents without weakening their individual sandboxes."""

    def __init__(self, developer: DeveloperWorkflowAgent, reviewer: ReviewerWorkflowAgent,
                 test_runner: TestWorkflowRunner, *, runs_dir: Path | str | None = None,
                 progress: Callable[[str], None] | None = None, workspace_manager: WorkspaceManager | None = None,
                 checkpoint_manager: CheckpointManager | None = None) -> None:
        self._developer = developer
        self._reviewer = reviewer
        self._test_runner = test_runner
        self._runs_dir = Path(runs_dir) if runs_dir is not None else Path(__file__).resolve().parents[1] / "runs"
        self._progress = progress or (lambda message: None)
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._checkpoint_manager = checkpoint_manager or CheckpointManager()
        self._workspace_context: dict[str, object] = {}

    def run(self, config: OrchestratorConfig) -> OrchestratorResult:
        started = time.monotonic()
        original_project = validate_target_project(config.project_dir)
        task_source = config.task_path.expanduser().resolve()
        task_text = _read_task(task_source)
        task = load_task(task_source)
        store = RunStateStore(self._runs_dir, task_text, _config_json(config, original_project, None))
        workspace: WorkspaceInfo | None = None
        project = original_project
        task_path = task_source
        if config.workspace_mode == "worktree":
            self._announce("worktree creation started")
            try:
                workspace = self._workspace_manager.create(original_project)
            except ValueError as exc:
                reason = f"workspace creation failed: {exc}"
                try:
                    initial_head = _git_head(original_project)
                except ValueError:
                    initial_head = ""
                fingerprint = project_fingerprint(original_project)
                self._workspace_context = _workspace_context(config.workspace_mode, original_project, None)
                store.event("workspace_failed", error=str(exc))
                store.save_state({"phase": WorkflowStatus.FAILED, "iterations": 0, "corrections": 0,
                                  "expected_head": initial_head, "expected_fingerprint": fingerprint,
                                  "history": [], **self._workspace_context})
                store.save_report(_final_report(WorkflowStatus.FAILED, reason, time.monotonic() - started, 0, 0,
                                                config.mode, config.workspace_mode, original_project, None,
                                                initial_head, initial_head, fingerprint, fingerprint, _git_status(original_project),
                                                [], None, None, None))
                return OrchestratorResult(WorkflowStatus.FAILED, reason, time.monotonic() - started, 0, 0,
                                          store.paths, None, None, None)
            project = validate_target_project(workspace.workspace_dir)
            task_path = _workspace_task_path(task_source, original_project, project)
        self._workspace_context = _workspace_context(config.workspace_mode, original_project, workspace)
        store.update_config(_config_json(config, original_project, workspace))
        initial_head, initial_fingerprint = _git_head(project), project_fingerprint(project)
        base_initial_head = initial_head
        protected_tests = _protected_test_files(project) if config.mode == "repair" else None
        iterations = corrections = 0
        history: list[dict[str, object]] = []
        final_reviewer: ReviewerRun | None = None
        final_test: TestReport | None = None
        checkpoint: CheckpointReport | None = None
        status = WorkflowStatus.FAILED
        reason = "workflow did not complete"
        self._save(store, "started", iterations, corrections, initial_head, initial_fingerprint, history)
        try:
            with ProjectLock(self._runs_dir / "locks", original_project):
                developer_run: DeveloperRun | None = None
                expected_fingerprint = initial_fingerprint
                if config.mode == "develop":
                    self._announce("implementation started")
                    developer_run = self._developer.implement(task, project, model=config.developer_model,
                                                               timeout_seconds=config.agent_timeout_seconds)
                    iterations = 1
                    _require_agent(developer_run.technical_succeeded, "Developer implementation failed")
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    history.append(_developer_event("implementation", developer_run))
                    store.event("developer_finished", iteration=iterations, logs=str(developer_run.codex_result.paths.run_dir))
                    self._save(store, "implemented", iterations, corrections, initial_head, expected_fingerprint, history)
                else:
                    store.event("repair_started", iteration=iterations, protected_tests=sorted(protected_tests))
                    self._save(store, "repair_started", iterations, corrections, initial_head, expected_fingerprint, history)
                while True:
                    self._check_timeout(started, config)
                    self._announce(f"tests started (iteration {iterations})")
                    final_test = self._test_runner.run_preset(project, config.test_preset,
                        allow_local_execution=config.allow_local_test_execution, timeout_seconds=config.test_timeout_seconds)
                    if final_test.status in {TestStatus.TIMEOUT, TestStatus.ERROR, TestStatus.UNVERIFIED}:
                        status, reason = WorkflowStatus.BLOCKED, f"TestRunner {final_test.status}"
                        history.append(_test_event(final_test))
                        break
                    if final_test.project_fingerprint != expected_fingerprint:
                        status, reason = WorkflowStatus.FAILED, "project changed while tests were running"
                        history.append(_test_event(final_test))
                        break
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    history.append(_test_event(final_test))
                    store.event("tests_finished", iteration=iterations, status=final_test.status,
                                logs=str(final_test.paths.run_dir))
                    self._save(store, "tested", iterations, corrections, initial_head, expected_fingerprint, history)
                    self._announce(f"review started (iteration {iterations})")
                    final_reviewer = self._reviewer.review(task, project,
                        developer_report=_developer_json(developer_run) if developer_run else None, test_report=final_test, base_ref=config.base_ref,
                        model=config.reviewer_model, timeout_seconds=config.agent_timeout_seconds)
                    history.append(_review_event(final_reviewer, task))
                    store.event("review_finished", iteration=iterations,
                                technical_status=final_reviewer.codex_result.status,
                                verdict=final_reviewer.report.status if final_reviewer.report else None,
                                validation_error=final_reviewer.validation_error,
                                logs=str(final_reviewer.codex_result.paths.run_dir))
                    self._save(store, "reviewed", iterations, corrections, initial_head, expected_fingerprint, history)
                    _require_agent(final_reviewer.technical_succeeded, "Reviewer failed")
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    report = final_reviewer.report
                    if report is None:
                        raise ValueError(final_reviewer.validation_error or "Reviewer returned no report")
                    if report.status == "approved" and final_test.status is TestStatus.PASSED:
                        status, reason = WorkflowStatus.SUCCEEDED, "approved with independent passing tests"
                        checkpoint = self._checkpoint(config, workspace, task, initial_head, expected_fingerprint,
                                                      corrections, final_test, report.status, store.paths.run_dir.name,
                                                      history)
                        store.event("checkpoint_finished", **_checkpoint_json(checkpoint))
                        if checkpoint.status is CheckpointStatus.FAILED:
                            status, reason = WorkflowStatus.FAILED, checkpoint.error_message or "checkpoint failed"
                        elif checkpoint.status is CheckpointStatus.CREATED:
                            initial_head = checkpoint.commit_hash or initial_head
                        self._save(store, "checkpointed", iterations, corrections, initial_head, expected_fingerprint, history)
                        break
                    if report.status == "blocked":
                        status, reason = WorkflowStatus.BLOCKED, "Reviewer blocked"
                        break
                    problems = _actionable_problems(report, final_test)
                    if not problems:
                        status, reason = WorkflowStatus.BLOCKED, "no actionable application correction"
                        break
                    if corrections >= config.max_corrections:
                        status, reason = WorkflowStatus.MAX_CORRECTIONS_REACHED, "maximum corrections reached"
                        break
                    self._check_timeout(started, config)
                    self._announce(f"correction {corrections + 1} started")
                    corrections += 1
                    history.append({"stage": "correction_requested", "problems": problems})
                    store.event("correction_requested", iteration=iterations + 1, problems=problems)
                    developer_run = self._developer._correct_controlled(task, tuple(problems), project,
                        expected_head=initial_head, expected_fingerprint=expected_fingerprint,
                        model=config.developer_model, timeout_seconds=config.agent_timeout_seconds,
                        protected_paths=tuple(sorted(protected_tests or {})))
                    iterations += 1
                    history.append(_developer_event("correction", developer_run))
                    store.event("developer_finished", iteration=iterations,
                                technical_status=developer_run.codex_result.status,
                                logs=str(developer_run.codex_result.paths.run_dir))
                    self._save(store, "corrected", iterations, corrections, initial_head, expected_fingerprint, history)
                    _require_agent(developer_run.technical_succeeded, "Developer correction failed")
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    if protected_tests is not None:
                        changed_paths = _protected_test_changes(protected_tests, _protected_test_files(project))
                        if changed_paths:
                            history.append({"stage": "protected_files_violation", "paths": changed_paths})
                            store.event("protected_files_violation", iteration=iterations, paths=changed_paths)
                            self._save(store, "integrity_failed", iterations, corrections, initial_head,
                                       expected_fingerprint, history)
                            raise ValueError("protected pre-existing tests changed during correction: " + ", ".join(changed_paths))
                    self._save(store, "corrected", iterations, corrections, initial_head, expected_fingerprint, history)
        except KeyboardInterrupt:
            status, reason = WorkflowStatus.INTERRUPTED, "interrupted by user"
        except TimeoutError as exc:
            status, reason = WorkflowStatus.TIMED_OUT, str(exc)
        except (ValueError, RuntimeError) as exc:
            status, reason = WorkflowStatus.FAILED, str(exc)
        duration = time.monotonic() - started
        final_fingerprint = project_fingerprint(project)
        report_json = _final_report(status, reason, duration, iterations, corrections, config.mode, config.workspace_mode,
                                    original_project, workspace, base_initial_head, _git_head(project),
                                    initial_fingerprint, final_fingerprint, _git_status(project), history,
                                    final_reviewer, final_test, checkpoint)
        store.save_report(report_json)
        self._save(store, status, iterations, corrections, initial_head, final_fingerprint, history)
        self._announce(f"workflow finished: {status}")
        return OrchestratorResult(status, reason, duration, iterations, corrections, store.paths,
                                  final_reviewer.report.status if final_reviewer and final_reviewer.report else None,
                                  final_test.status if final_test else None, workspace, checkpoint)

    def _verify(self, project: Path, expected_head: str, task_path: Path, task_text: str) -> str:
        if _git_head(project) != expected_head:
            raise ValueError("target HEAD changed unexpectedly")
        if _read_task(task_path) != task_text:
            raise ValueError("original task changed unexpectedly")
        return project_fingerprint(project)

    def _check_timeout(self, started: float, config: OrchestratorConfig) -> None:
        if time.monotonic() - started > config.run_timeout_seconds:
            raise TimeoutError("global run timeout reached")

    def _save(self, store: RunStateStore, phase: object, iterations: int, corrections: int, head: str,
              fingerprint: str, history: list[dict[str, object]]) -> None:
        store.save_state({"phase": str(phase), "iterations": iterations, "corrections": corrections,
                          "expected_head": head, "expected_fingerprint": fingerprint, "history": history,
                          **self._workspace_context})

    def _announce(self, message: str) -> None:
        self._progress(message)

    def _checkpoint(self, config: OrchestratorConfig, workspace: WorkspaceInfo | None, task: DevelopmentTask,
                    expected_head: str, fingerprint: str, corrections: int, tests: TestReport, reviewer_status: str,
                    workflow_id: str, history: list[dict[str, object]]) -> CheckpointReport:
        if not config.checkpoint:
            report = CheckpointReport(CheckpointStatus.SKIPPED, None, expected_head,
                                      workspace.workspace_branch if workspace else None, None, (), fingerprint, 0.0)
        elif workspace is None:
            report = CheckpointReport(CheckpointStatus.FAILED, None, expected_head, None, None, (), fingerprint, 0.0,
                                      "checkpoint requires --workspace worktree")
        else:
            protected = tuple(path for item in history if item["stage"] == "protected_files_violation"
                              for path in item["paths"])
            report = self._checkpoint_manager.create(workspace, task, expected_head=expected_head,
                approved_fingerprint=fingerprint, corrections=corrections, tests_status=tests.status,
                reviewer_status=reviewer_status, protected_files_modified=protected, workflow_id=workflow_id)
        history.append(_checkpoint_event(report))
        return report


def _read_task(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _git_head(project: Path) -> str:
    completed = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError("unable to read target HEAD")
    return completed.stdout.strip()


def _git_status(project: Path) -> list[str]:
    completed = subprocess.run(["git", "-C", str(project), "status", "--porcelain"], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    return completed.stdout.splitlines() if completed.returncode == 0 else []


def _require_agent(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _developer_json(run: DeveloperRun | None) -> dict[str, object] | None:
    if run.report is None:
        return None
    return {"status": run.report.status, "summary": run.report.summary, "files_changed": list(run.report.files_changed),
            "tests": list(run.report.tests), "known_issues": list(run.report.known_issues), "decisions": list(run.report.decisions)}


def _actionable_problems(report: object, tests: TestReport) -> list[str]:
    problems = [f"{issue.id}: {issue.description}\nCorrection attendue: {issue.suggested_fix}"
                for issue in report.issues if issue.blocking]
    if tests.status is TestStatus.FAILED:
        problems.append(f"Les tests indépendants ont échoué (code {tests.exit_code}). Consulte le rapport TestRunner.")
    return problems


def _developer_event(stage: str, run: DeveloperRun) -> dict[str, object]:
    return {"stage": stage, "technical_status": str(run.codex_result.status), "report_status": run.report.status if run.report else None,
            "logs": str(run.codex_result.paths.run_dir), "usage": _usage(run.codex_result.usage),
            "report": _developer_json(run)}


def _test_event(report: TestReport) -> dict[str, object]:
    return {"stage": "tests", "status": str(report.status), "tests_run": report.tests_run,
            "logs": str(report.paths.run_dir), "exit_code": report.exit_code}


def _checkpoint_event(report: CheckpointReport) -> dict[str, object]:
    return {"stage": "checkpoint", **_checkpoint_json(report)}


def _checkpoint_json(report: CheckpointReport | None) -> dict[str, object] | None:
    if report is None:
        return None
    return {"status": report.status, "commit_hash": report.commit_hash, "parent_commit": report.parent_commit,
            "branch": report.branch, "message": report.message, "files": list(report.files),
            "approved_fingerprint": report.approved_fingerprint, "duration_seconds": report.duration_seconds,
            "error_message": report.error_message}


def _review_event(run: ReviewerRun, task: DevelopmentTask) -> dict[str, object]:
    return {"stage": "review", "technical_status": str(run.codex_result.status), "report_status": run.report.status if run.report else None,
            "logs": str(run.codex_result.paths.run_dir), "usage": _usage(run.codex_result.usage),
            "report": _review_json(run, task), "validation_error": run.validation_error,
            "raw_response": str(run.codex_result.paths.response)}


def _usage(usage: CodexUsage) -> dict[str, int | None]:
    return {name: getattr(usage, name) for name in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")}


def _final_report(status: WorkflowStatus, reason: str, duration: float, iterations: int, corrections: int, mode: str,
                  workspace_mode: str, original_project: Path, workspace: WorkspaceInfo | None,
                  initial_head: str, final_head: str, initial_fingerprint: str, final_fingerprint: str,
                  final_status: list[str], history: list[dict[str, object]], reviewer: ReviewerRun | None,
                  tests: TestReport | None, checkpoint: CheckpointReport | None) -> dict[str, object]:
    usage_rows = [item["usage"] for item in history if "usage" in item]
    usage = {key: (sum(row[key] for row in usage_rows if row[key] is not None) if any(row[key] is not None for row in usage_rows) else None)
             for key in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")}
    return {"status": status, "reason": reason, "mode": mode, "workspace_mode": workspace_mode,
            "original_project_dir": str(original_project), "workspace_dir": str(workspace.workspace_dir) if workspace else None,
            "workspace_branch": workspace.workspace_branch if workspace else None,
            "workspace_id": workspace.workspace_id if workspace else None,
            "base_commit": workspace.base_commit if workspace else initial_head,
            "duration_seconds": duration, "iterations": iterations,
            "corrections": corrections, "steps": history, "usage": usage,
            "last_reviewer_verdict": reviewer.report.status if reviewer and reviewer.report else None,
            "last_reviewer_validation_error": reviewer.validation_error if reviewer else None,
            "last_reviewer_raw_response": str(reviewer.codex_result.paths.response) if reviewer else None,
            "last_test_status": tests.status if tests else None, "initial_head": initial_head, "final_head": final_head,
            "initial_fingerprint": initial_fingerprint, "final_fingerprint": final_fingerprint,
            "final_git_status": final_status,
            "unresolved_issues": ([issue.description for issue in reviewer.report.issues] if reviewer and reviewer.report else []),
            "resolved_issues": [],
            "protected_files_modified": [path for item in history if item["stage"] == "protected_files_violation"
                                         for path in item["paths"]],
            "checkpoint": _checkpoint_json(checkpoint)}


def _config_json(config: OrchestratorConfig, original_project: Path, workspace: WorkspaceInfo | None) -> dict[str, object]:
    return {"project": str(workspace.workspace_dir if workspace else original_project),
            "original_project_dir": str(original_project), "workspace_mode": config.workspace_mode,
            "workspace_dir": str(workspace.workspace_dir) if workspace else None,
            "workspace_branch": workspace.workspace_branch if workspace else None,
            "workspace_id": workspace.workspace_id if workspace else None,
            "base_commit": workspace.base_commit if workspace else None,
            "task": str(config.task_path.resolve()), "test_preset": config.test_preset,
            "max_corrections": config.max_corrections, "agent_timeout_seconds": config.agent_timeout_seconds,
            "test_timeout_seconds": config.test_timeout_seconds, "run_timeout_seconds": config.run_timeout_seconds,
            "developer_model": config.developer_model, "reviewer_model": config.reviewer_model, "mode": config.mode,
            "checkpoint": config.checkpoint}


def _workspace_task_path(task: Path, original: Path, workspace: Path) -> Path:
    try:
        return workspace / task.relative_to(original)
    except ValueError:
        return task


def _workspace_context(mode: str, original: Path, workspace: WorkspaceInfo | None) -> dict[str, object]:
    return {"workspace_mode": mode, "original_project_dir": str(original),
            "workspace_dir": str(workspace.workspace_dir) if workspace else None,
            "workspace_branch": workspace.workspace_branch if workspace else None,
            "workspace_id": workspace.workspace_id if workspace else None,
            "base_commit": workspace.base_commit if workspace else None}


def _protected_test_files(project: Path) -> dict[str, str]:
    """Snapshot only pre-existing test files; new test files remain permitted."""
    root = project / "tests"
    if not root.is_dir():
        return {}
    return {
        item.relative_to(project).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in root.rglob("*") if item.is_file() and "__pycache__" not in item.parts
    }


def _protected_test_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(path for path, digest in before.items() if after.get(path) != digest)


def _review_json(run: ReviewerRun, task: DevelopmentTask) -> dict[str, object] | None:
    if run.report is None:
        return None
    canonical = {criterion.id: criterion.text for criterion in task.identified_acceptance_criteria}
    return {"status": run.report.status, "summary": run.report.summary,
            "acceptance_criteria": [{"criterion_id": criterion.criterion_id,
                                      "criterion": canonical.get(criterion.criterion_id), "status": criterion.status,
                                      "evidence": criterion.evidence} for criterion in run.report.acceptance_criteria],
            "issues": [{"id": issue.id, "blocking": issue.blocking, "description": issue.description,
                        "suggested_fix": issue.suggested_fix} for issue in run.report.issues],
            "tests": [{"command": test.command, "status": test.status, "details": test.details}
                      for test in run.report.tests], "recommendations": list(run.report.recommendations),
            "limitations": list(run.report.limitations)}
