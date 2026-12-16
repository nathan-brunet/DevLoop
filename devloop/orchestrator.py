"""Deterministic develop/test/review/correct workflow."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable, Protocol

from .agents.developer import DeveloperAgent, DeveloperRun, validate_target_project
from .agents.reviewer import ReviewerAgent, ReviewerRun
from .checkpoints import CheckpointManager, CheckpointReport, CheckpointStatus
from .technical_profiles import TECHNICAL_PROFILES
from .models import CodexUsage, RunStatus
from .run_state import RunPaths, RunStateStore, WorkflowStatus
from .resume import PERSISTENCE_FORMAT_VERSION, ResumeManager, ResumePlan
from .tasks import DevelopmentTask, load_task
from .test_runner import TestReport, TestRunPaths, TestRunner, TestStatus, failure_diagnostic, project_fingerprint
from .workspace import WorkspaceInfo, WorkspaceManager
from .workflow_reports import classify_issues
from .budget import BudgetLimits, BudgetManager
from .test_policy import AgentTestPolicy, MultiComponentAgentTestPolicy
from .multicomponent_execution import (ComponentValidation, MultiComponentTaskScope, ValidationBatch,
                                       ComponentValidationEvidence, validate_changed_path)


class DeveloperWorkflowAgent(Protocol):
    def implement(self, task: DevelopmentTask, project_dir: Path, *, model: str | None, timeout_seconds: float,
                  protected_paths: tuple[str, ...] = ..., test_policy: AgentTestPolicy = ...) -> DeveloperRun: ...
    def _correct_controlled(self, task: DevelopmentTask, problems: tuple[str, ...], project_dir: Path, *,
                            expected_head: str, expected_fingerprint: str, model: str | None,
                            timeout_seconds: float, protected_paths: tuple[str, ...], test_policy: AgentTestPolicy = ...,
                            test_diagnostic: str | None = ...) -> DeveloperRun: ...


class ReviewerWorkflowAgent(Protocol):
    def review(self, task: DevelopmentTask, project_dir: Path, *, developer_report: object | None,
               test_report: TestReport | None, base_ref: str, model: str | None,
               timeout_seconds: float, test_policy: AgentTestPolicy = ...) -> ReviewerRun: ...


class TestWorkflowRunner(Protocol):
    def run_preset(self, project_dir: Path, preset: str, *, allow_local_execution: bool,
                   timeout_seconds: float, backend: str = "local", docker_options: object | None = None,
                   allow_docker_execution: bool = False) -> TestReport: ...

class BudgetExceeded(RuntimeError): pass

def _require_budget(budget: BudgetManager) -> None:
    if reason := budget.allowed(): raise BudgetExceeded(f"budget exhausted: {reason}")


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    project_dir: Path
    task_path: Path
    test_preset: str
    allow_local_test_execution: bool
    test_backend: str = "local"
    docker_image: str | None = None
    docker_memory: str = "512m"
    docker_cpus: str = "1"
    docker_pids_limit: int = 128
    allow_docker_test_execution: bool = False
    docker_image_identity: str | None = None
    max_corrections: int = 3
    agent_timeout_seconds: float = 600.0
    test_timeout_seconds: float = 300.0
    run_timeout_seconds: float = 1800.0
    developer_model: str | None = None
    reviewer_model: str | None = None
    developer_effort: str | None = None
    reviewer_effort: str | None = None
    base_ref: str = "HEAD"
    mode: str = "develop"
    workspace_mode: str = "direct"
    checkpoint: bool = False
    max_agent_calls: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    profile_name: str | None = None
    profile_source: str | None = None
    protected_test_files: tuple[tuple[str, str], ...] = ()
    protected_artifacts: tuple[tuple[str, str], ...] = ()
    shared_context: str | None = None
    on_workflow_created: Callable[[str], None] | None = None
    parent_lock: "ProjectLock | None" = None
    lock_is_inherited: bool = False
    laravel_database_engine: str = "sqlite"
    mysql_image: str | None = None
    multi_component_scope: MultiComponentTaskScope | None = None
    # These values are supplied exclusively by ProjectOrchestrator after its
    # parent preflight.  They are evidence references, never user options.
    component_image_identities: tuple[tuple[str, str], ...] = ()
    component_mysql_image_identities: tuple[tuple[str, str, str], ...] = ()
    original_project_head: str | None = None
    original_project_fingerprint: str | None = None
    prior_validation_refs: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.max_corrections < 0 or self.agent_timeout_seconds <= 0 or self.test_timeout_seconds <= 0 or self.run_timeout_seconds <= 0:
            raise ValueError("orchestrator limits must be positive (max_corrections may be zero)")
        if self.mode not in {"develop", "repair"}:
            raise ValueError("mode must be develop or repair")
        if self.workspace_mode not in {"direct", "worktree"}:
            raise ValueError("workspace_mode must be direct or worktree")
        if self.multi_component_scope is None:
            technical_profile = TECHNICAL_PROFILES.resolve(self.test_preset)
            if self.test_backend not in technical_profile.backends:
                raise ValueError("test_backend must be local or docker")
            if self.test_backend == "docker" and not self.docker_image:
                raise ValueError("docker test backend requires an explicit image")
        if self.multi_component_scope is None and self.test_preset == "laravel-api":
            if self.test_backend != "docker" or self.laravel_database_engine not in {"sqlite", "mysql"}:
                raise ValueError("laravel-api requires Docker and an explicit sqlite or mysql engine")
            if self.laravel_database_engine == "mysql" and not self.mysql_image:
                raise ValueError("laravel-api MySQL requires an explicit local MySQL image")
        BudgetLimits(self.max_agent_calls, self.max_input_tokens, self.max_output_tokens)
        if self.multi_component_scope is not None:
            if self.workspace_mode != "worktree" or not self.checkpoint:
                raise ValueError("multi-component tasks require the shared worktree and a checkpoint")
            if self.test_preset != "multi-component":
                raise ValueError("multi-component tasks must not select a single technical preset")
            if not self.lock_is_inherited or self.parent_lock is None:
                raise ValueError("multi-component tasks may only be started by ProjectOrchestrator")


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
    """Exclusive, process-visible lease keyed by Git's canonical common directory."""

    def __init__(self, locks_dir: Path, project: Path) -> None:
        self.repository = _git_common_dir(project)
        name = hashlib.sha256(str(self.repository).casefold().encode("utf-8")).hexdigest() + ".lock"
        self.path = locks_dir / name
        self._token = hashlib.sha256(f"{id(self)}:{time.monotonic_ns()}".encode()).hexdigest()
        self._held = False

    def __enter__(self) -> "ProjectLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open("x", encoding="utf-8") as handle:
                handle.write(self._token)
        except FileExistsError as exc:
            raise ValueError("another DevLoop run already holds this target project lock") from exc
        self._held = True
        return self

    def require_for(self, project: Path) -> None:
        if not self._held or _git_common_dir(project) != self.repository:
            raise ValueError("inherited project lock does not cover this repository")
        try:
            if self.path.read_text(encoding="utf-8") != self._token:
                raise ValueError("inherited project lock is no longer held")
        except OSError as exc:
            raise ValueError("inherited project lock is no longer held") from exc

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if not self._held:
            return
        try:
            if self.path.read_text(encoding="utf-8") == self._token:
                self.path.unlink()
        except FileNotFoundError:
            pass
        self._held = False


class _HeldProjectLock:
    """Internal child-workflow guard; it verifies but never reacquires a lease."""

    def __init__(self, lock: ProjectLock, project: Path) -> None:
        self._lock, self._project = lock, project

    def __enter__(self) -> None:
        self._lock.require_for(self._project)

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        return None


class Orchestrator:
    """Coordinates existing agents without weakening their individual sandboxes."""

    def __init__(self, developer: DeveloperWorkflowAgent, reviewer: ReviewerWorkflowAgent,
                 test_runner: TestWorkflowRunner, *, runs_dir: Path | str | None = None,
                 progress: Callable[[str], None] | None = None, workspace_manager: WorkspaceManager | None = None,
                 checkpoint_manager: CheckpointManager | None = None, locks_dir: Path | str | None = None) -> None:
        self._developer = developer
        self._reviewer = reviewer
        self._test_runner = test_runner
        self._runs_dir = Path(runs_dir) if runs_dir is not None else Path(__file__).resolve().parents[1] / "runs"
        self._progress = progress or (lambda message: None)
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._checkpoint_manager = checkpoint_manager or CheckpointManager()
        self._locks_dir = Path(locks_dir) if locks_dir is not None else Path(__file__).resolve().parents[1] / "locks"
        self._workspace_context: dict[str, object] = {}
        self._persistence_context: dict[str, object] = {}

    def run(self, config: OrchestratorConfig) -> OrchestratorResult:
        if config.parent_lock is not None:
            config.parent_lock.require_for(config.project_dir)
            return self._run_with_lock(config)
        lock = ProjectLock(self._locks_dir, config.project_dir)
        try:
            lock.__enter__()
        except ValueError as exc:
            return self._lock_refusal(config, str(exc))
        try:
            return self._run_with_lock(replace(config, parent_lock=lock))
        finally:
            lock.__exit__(None, None, None)

    def _lock_refusal(self, config: OrchestratorConfig, reason: str) -> OrchestratorResult:
        task_text = _read_task(config.task_path.expanduser().resolve())
        project = Path(config.project_dir).expanduser().resolve()
        store = RunStateStore(self._runs_dir, task_text, _config_json(config, project, None))
        store.save_state({"phase": WorkflowStatus.FAILED, "iterations": 0, "corrections": 0,
                          "expected_head": "", "expected_fingerprint": "", "history": []})
        store.save_report({"status": WorkflowStatus.FAILED, "reason": reason, "steps": [], "checkpoint": None})
        return OrchestratorResult(WorkflowStatus.FAILED, reason, 0.0, 0, 0, store.paths, None, None, None)

    def _run_with_lock(self, config: OrchestratorConfig) -> OrchestratorResult:
        config = replace(config, docker_image_identity=self._preflight_tests(config))
        started = time.monotonic()
        deadline = started + config.run_timeout_seconds
        original_project = validate_target_project(config.project_dir)
        if config.multi_component_scope is not None:
            if (config.original_project_head is not None and _git_head(original_project) != config.original_project_head):
                raise ValueError("original project HEAD changed before multi-component workflow")
            if (config.original_project_fingerprint is not None and
                    project_fingerprint(original_project) != config.original_project_fingerprint):
                raise ValueError("original project changed before multi-component workflow")
            self._seen_validation_refs = set(config.prior_validation_refs)
        task_source = config.task_path.expanduser().resolve()
        task_text = _read_task(task_source)
        task = load_task(task_source)
        store = RunStateStore(self._runs_dir, task_text, _config_json(config, original_project, None))
        self._current_workflow_id = store.paths.run_dir.name
        store.update_config({**_config_json(config, original_project, None), "workflow_id": store.paths.run_dir.name,
                             "created_at": datetime.now(UTC).isoformat()})
        # A project parent persists this identifier before the child is allowed
        # to touch its shared worktree.  Failure is deliberately fatal here.
        if config.on_workflow_created is not None:
            config.on_workflow_created(store.paths.run_dir.name)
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
        existing_config = store.load_config()
        store.update_config({**_config_json(config, original_project, workspace), "workflow_id": store.paths.run_dir.name,
                             "created_at": existing_config.get("created_at")})
        initial_head, initial_fingerprint = _git_head(project), project_fingerprint(project)
        initial_branch = (_git_text(project, "branch", "--show-current")
                          if config.multi_component_scope is not None else None)
        initial_index = (_git_index_fingerprint(project)
                         if config.multi_component_scope is not None else None)
        base_initial_head = initial_head
        technical_profile = (TECHNICAL_PROFILES.resolve(config.test_preset)
                             if config.multi_component_scope is None else None)
        protected_tests = dict(config.protected_test_files)
        if config.mode == "repair" and technical_profile is not None:
            protected_tests.update(_protected_test_files(project, technical_profile.protected_test_roots))
        protected_artifacts = dict(config.protected_artifacts)
        scope_reference = _scope_tree(project) if config.multi_component_scope is not None else None
        self._persistence_context = {
            "persistence_format": PERSISTENCE_FORMAT_VERSION,
            "workflow_id": store.paths.run_dir.name,
            "task_sha256": hashlib.sha256(task_text.encode("utf-8")).hexdigest(),
            "protected_files": protected_tests,
            "protected_artifacts": protected_artifacts,
            "resume_history": [],
            "initial_head": initial_head, "initial_fingerprint": initial_fingerprint,
            "active_duration_seconds": 0.0,
        }
        iterations = corrections = 0
        history: list[dict[str, object]] = []
        budget = BudgetManager(BudgetLimits(config.max_agent_calls, config.max_input_tokens, config.max_output_tokens), history)
        final_reviewer: ReviewerRun | None = None
        final_test: TestReport | ValidationBatch | None = None
        checkpoint: CheckpointReport | None = None
        status = WorkflowStatus.FAILED
        reason = "workflow did not complete"
        self._save(store, "started", iterations, corrections, initial_head, initial_fingerprint, history)
        def verify_protection(stage: str) -> None:
            protected_roots = (technical_profile.protected_test_roots if technical_profile is not None else
                               tuple(f"{item.path}/{root}" for item in config.multi_component_scope.validations
                                     for root in TECHNICAL_PROFILES.resolve(item.test_preset).protected_test_roots)
                               if config.multi_component_scope is not None else ())
            # The parent captured all pre-existing component tests.  A task may
            # validate only one component, but it may never make the other
            # components' protected tests look deleted merely by omitting their
            # roots from the selected validation set.
            current_tests = (_protected_test_current(project, protected_tests)
                             if config.multi_component_scope is not None
                             else _protected_test_files(project, protected_roots))
            changed = _protected_test_changes(protected_tests, current_tests)
            changed.extend(_protected_artifact_changes(protected_artifacts))
            if initial_branch is not None and _git_text(project, "branch", "--show-current") != initial_branch:
                changed.append("[git branch changed]")
            if initial_index is not None and _git_index_fingerprint(project) != initial_index:
                changed.append("[git index changed]")
            if config.multi_component_scope is not None:
                if (config.original_project_head is not None and
                        _git_head(original_project) != config.original_project_head):
                    changed.append("[original project HEAD changed]")
                if (config.original_project_fingerprint is not None and
                        project_fingerprint(original_project) != config.original_project_fingerprint):
                    changed.append("[original project changed]")
            scope_changes = (_scope_violations(project, scope_reference, config.multi_component_scope)
                             if scope_reference is not None and config.multi_component_scope is not None else [])
            changed.extend(scope_changes)
            if changed:
                changed = sorted(changed)
                history.append({"stage": "protected_files_violation", "paths": changed, "reason": stage})
                store.event("protected_files_violation", iteration=iterations, paths=changed, reason=stage)
                self._save(store, "integrity_failed", iterations, corrections, initial_head, expected_fingerprint, history)
                if stage == "correction":
                    correction_reason = _correction_violation_reason(
                        changed, scope_changes, _protected_artifact_changes(protected_artifacts)
                    )
                    if correction_reason is not None:
                        raise ValueError(correction_reason)
                raise ValueError("protected files changed during " + stage + ": " + ", ".join(changed))
        try:
            with _HeldProjectLock(_required_parent_lock(config), original_project):
                developer_run: DeveloperRun | None = None
                expected_fingerprint = initial_fingerprint
                if config.mode == "develop":
                    _require_budget(budget)
                    self._announce("implementation started")
                    self._save(store, "implementation_running", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="tests")
                    developer_run = self._developer.implement(task, project,
                        **_agent_options(config.developer_model, self._remaining_timeout(deadline, config.agent_timeout_seconds), config.developer_effort),
                        protected_paths=tuple(sorted(protected_tests)),
                        shared_context=config.shared_context,
                        test_policy=_policy(config))
                    iterations = 1
                    # The call has returned: preserve its evidence before any
                    # technical, fingerprint, or integrity validation can fail.
                    history.append(_developer_event("implementation", developer_run))
                    budget.record(str(developer_run.codex_result.paths.run_dir), "developer", developer_run.codex_result.usage)
                    store.event("developer_finished", iteration=iterations, logs=str(developer_run.codex_result.paths.run_dir))
                    self._save(store, "implementation_returned", iterations, corrections, initial_head, expected_fingerprint, history)
                    _require_agent(developer_run.technical_succeeded, "Developer implementation failed")
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    verify_protection("implementation")
                    self._save(store, "implemented", iterations, corrections, initial_head, expected_fingerprint, history)
                else:
                    store.event("repair_started", iteration=iterations, protected_tests=sorted(protected_tests))
                    self._save(store, "repair_started", iterations, corrections, initial_head, expected_fingerprint, history)
                while True:
                    self._check_timeout(deadline)
                    verify_protection("before tests")
                    validation_tree = _scope_tree(project) if config.multi_component_scope is not None else None
                    self._announce(f"tests started (iteration {iterations})")
                    self._save(store, "testing_running", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="review")
                    self._current_iteration = iterations
                    final_test = self._run_tests(project, config, self._remaining_timeout(deadline, config.test_timeout_seconds))
                    # Check all observed state even when the runner returned a
                    # technical error; the remaining components must not run
                    # after a provenance or original-target violation.
                    verify_protection("tests")
                    if validation_tree is not None and _scope_tree(project) != validation_tree:
                        status, reason = WorkflowStatus.FAILED, "project changed while tests were running"
                        history.append(_test_event(final_test))
                        break
                    if (isinstance(final_test, ValidationBatch) and
                            not final_test.provenance_coherent(config.multi_component_scope, project)):
                        status, reason = WorkflowStatus.FAILED, "multi-component validation evidence is incoherent"
                        history.append(_test_event(final_test))
                        break
                    if final_test.status in {TestStatus.TIMEOUT, TestStatus.ERROR, TestStatus.UNVERIFIED}:
                        status, reason = WorkflowStatus.BLOCKED, f"TestRunner {final_test.status}"
                        history.append(_test_event(final_test))
                        break
                    if final_test.project_fingerprint != expected_fingerprint:
                        status, reason = WorkflowStatus.FAILED, "project changed while tests were running"
                        history.append(_test_event(final_test))
                        break
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    verify_protection("tests")
                    history.append(_test_event(final_test))
                    store.event("tests_finished", iteration=iterations, status=final_test.status,
                                logs=_test_logs(final_test))
                    # Persist the resumable intention before the budget gate for review.
                    self._save(store, "tested", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="review")
                    self._announce(f"review started (iteration {iterations})")
                    _require_budget(budget)
                    self._save(store, "review_running", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="review")
                    review_tree = _scope_tree(project) if config.multi_component_scope is not None else None
                    final_reviewer = self._reviewer.review(task, project,
                        developer_report=_developer_json(developer_run) if developer_run else None, test_report=final_test, base_ref=config.base_ref,
                        **_agent_options(config.reviewer_model, self._remaining_timeout(deadline, config.agent_timeout_seconds), config.reviewer_effort),
                        shared_context=config.shared_context,
                        test_policy=_policy(config))
                    history.append(_review_event(final_reviewer, task))
                    budget.record(str(final_reviewer.codex_result.paths.run_dir), "reviewer", final_reviewer.codex_result.usage)
                    store.event("review_finished", iteration=iterations,
                                technical_status=final_reviewer.codex_result.status,
                                verdict=final_reviewer.report.status if final_reviewer.report else None,
                                validation_error=final_reviewer.validation_error,
                                logs=str(final_reviewer.codex_result.paths.run_dir))
                    self._save(store, "reviewed", iterations, corrections, initial_head, expected_fingerprint, history)
                    _require_agent(final_reviewer.technical_succeeded, "Reviewer failed")
                    if review_tree is not None and _scope_tree(project) != review_tree:
                        raise ValueError("project changed while Reviewer was running")
                    reviewed_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    if reviewed_fingerprint != expected_fingerprint:
                        raise ValueError("project changed while Reviewer was running")
                    verify_protection("review")
                    report = final_reviewer.report
                    if report is None:
                        raise ValueError(final_reviewer.validation_error or "Reviewer returned no report")
                    self._check_timeout(deadline)
                    if (report.status == "approved" and _reviewer_approval_is_complete(task, report) and
                            final_test.status is TestStatus.PASSED and
                            (not isinstance(final_test, ValidationBatch) or final_test.coherent(config.multi_component_scope, project))):
                        verify_protection("checkpoint")
                        self._check_timeout(deadline)
                        status, reason = WorkflowStatus.SUCCEEDED, "approved with independent passing tests"
                        self._save(store, "checkpoint_intent", iterations, corrections, initial_head, expected_fingerprint, history,
                                   next_step="checkpoint")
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
                    self._save(store, "reviewed", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="correction", pending_problems=problems)
                    if not problems:
                        status, reason = WorkflowStatus.BLOCKED, "no actionable application correction"
                        break
                    if corrections >= config.max_corrections:
                        status, reason = WorkflowStatus.MAX_CORRECTIONS_REACHED, "maximum corrections reached"
                        break
                    self._check_timeout(deadline)
                    _require_budget(budget)
                    self._announce(f"correction {corrections + 1} started")
                    corrections += 1
                    history.append({"stage": "correction_requested", "problems": problems})
                    store.event("correction_requested", iteration=iterations + 1, problems=problems)
                    self._save(store, "correction_running", iterations, corrections, initial_head, expected_fingerprint, history,
                               next_step="tests", pending_problems=problems)
                    developer_run = self._developer._correct_controlled(task, tuple(problems), project,
                        expected_head=initial_head, expected_fingerprint=expected_fingerprint,
                        protected_paths=tuple(sorted(protected_tests or {})),
                        shared_context=config.shared_context,
                        test_diagnostic=(_failure_diagnostic(final_test, expected_fingerprint)
                                         if final_test.status is TestStatus.FAILED else None),
                        **_agent_options(config.developer_model, self._remaining_timeout(deadline, config.agent_timeout_seconds), config.developer_effort),
                        test_policy=_policy(config))
                    iterations += 1
                    history.append(_developer_event("correction", developer_run))
                    budget.record(str(developer_run.codex_result.paths.run_dir), "developer", developer_run.codex_result.usage)
                    store.event("developer_finished", iteration=iterations,
                                technical_status=developer_run.codex_result.status,
                                logs=str(developer_run.codex_result.paths.run_dir))
                    self._save(store, "corrected", iterations, corrections, initial_head, expected_fingerprint, history)
                    _require_agent(developer_run.technical_succeeded, "Developer correction failed")
                    expected_fingerprint = self._verify(project, initial_head, task_path, task_text)
                    verify_protection("correction")
                    self._save(store, "corrected", iterations, corrections, initial_head, expected_fingerprint, history)
        except KeyboardInterrupt:
            status, reason = WorkflowStatus.INTERRUPTED, "interrupted by user"
        except TimeoutError as exc:
            status, reason = WorkflowStatus.TIMED_OUT, str(exc)
        except BudgetExceeded as exc:
            status, reason = WorkflowStatus.BUDGET_EXHAUSTED, str(exc)
            store.event("agent_refused_by_budget", reason=str(exc))
        except (ValueError, RuntimeError) as exc:
            status, reason = WorkflowStatus.FAILED, str(exc)
        duration = time.monotonic() - started
        final_fingerprint = project_fingerprint(project)
        report_json = _final_report(status, reason, duration, iterations, corrections, config.mode, config.workspace_mode,
                                    original_project, workspace, base_initial_head, _git_head(project),
                                    initial_fingerprint, final_fingerprint, _git_status(project), history,
                                    final_reviewer, final_test, checkpoint, budget.snapshot())
        report_json["attempt_duration_seconds"] = duration
        report_json["active_duration_seconds"] = duration
        report_json["calendar_duration_seconds"] = duration
        store.save_report(report_json)
        self._persistence_context["active_duration_seconds"] = duration
        previous = store.load_state()
        self._save(store, status, iterations, corrections, initial_head, final_fingerprint, history,
                   next_step=previous.get("next_step") if isinstance(previous.get("next_step"), str) else None,
                   interrupted_from=str(previous.get("phase", "")))
        self._announce(f"workflow finished: {status}")
        return OrchestratorResult(status, reason, duration, iterations, corrections, store.paths,
                                  final_reviewer.report.status if final_reviewer and final_reviewer.report else None,
                                  final_test.status if final_test else None, workspace, checkpoint)

    def resume(self, workflow_id: str, *, allow_local_test_execution: bool, allow_docker_test_execution: bool = False,
               max_agent_calls: int | None = None, max_input_tokens: int | None = None,
               max_output_tokens: int | None = None) -> OrchestratorResult:
        return self._resume(workflow_id, allow_local_test_execution=allow_local_test_execution,
                            allow_docker_test_execution=allow_docker_test_execution, max_agent_calls=max_agent_calls,
                            max_input_tokens=max_input_tokens, max_output_tokens=max_output_tokens)

    def _resume_project_child(self, workflow_id: str, *, parent_lock: ProjectLock, shared_context: str,
                              allow_local_test_execution: bool, allow_docker_test_execution: bool = False,
                              max_agent_calls: int | None = None, max_input_tokens: int | None = None,
                              max_output_tokens: int | None = None, run_timeout_seconds: float | None = None) -> OrchestratorResult:
        """Internal-only resume path for a verified Project Orchestrator child."""
        return self._resume(workflow_id, allow_local_test_execution=allow_local_test_execution,
                            allow_docker_test_execution=allow_docker_test_execution, max_agent_calls=max_agent_calls,
                            max_input_tokens=max_input_tokens, max_output_tokens=max_output_tokens,
                            parent_lock=parent_lock, shared_context=shared_context,
                            run_timeout_seconds=run_timeout_seconds)

    def _resume(self, workflow_id: str, *, allow_local_test_execution: bool, allow_docker_test_execution: bool = False,
                max_agent_calls: int | None = None, max_input_tokens: int | None = None,
                max_output_tokens: int | None = None, parent_lock: ProjectLock | None = None,
                shared_context: str | None = None, run_timeout_seconds: float | None = None) -> OrchestratorResult:
        """Continue a verified worktree workflow from its persisted next step."""
        started = time.monotonic()
        plan = ResumeManager(self._runs_dir).inspect(workflow_id)
        if plan.config.get("project_parent_lock") is True and parent_lock is None:
            raise ValueError("project child workflows cannot be resumed independently")
        if parent_lock is not None:
            parent_lock.require_for(plan.workspace.original_project_dir)
        config = _config_from_persistence(plan.config, allow_local_test_execution, allow_docker_test_execution)
        if config.test_backend == "local" and not allow_local_test_execution:
            raise ValueError("resuming requires explicit --allow-local-test-execution confirmation")
        if config.test_backend == "docker" and not allow_docker_test_execution:
            raise ValueError("resuming requires explicit --allow-docker-test-execution confirmation")
        config = replace(config, docker_image_identity=self._preflight_tests(config))
        previous_limits = BudgetLimits(config.max_agent_calls, config.max_input_tokens, config.max_output_tokens)
        proposed = BudgetLimits(max_agent_calls if max_agent_calls is not None else previous_limits.max_agent_calls,
                                max_input_tokens if max_input_tokens is not None else previous_limits.max_input_tokens,
                                max_output_tokens if max_output_tokens is not None else previous_limits.max_output_tokens)
        if str(plan.state.get("phase")) in {str(WorkflowStatus.BUDGET_EXHAUSTED), str(WorkflowStatus.FAILED)} and proposed == previous_limits:
            raise ValueError("budget-exhausted workflow requires an explicit budget increase")
        old_values=(previous_limits.max_agent_calls, previous_limits.max_input_tokens, previous_limits.max_output_tokens)
        new_values=(proposed.max_agent_calls, proposed.max_input_tokens, proposed.max_output_tokens)
        if any(new is not None and old is not None and new < old for new, old in zip(new_values, old_values)) or (
                parent_lock is None and not any(new is not None and (old is None or new > old) for new, old in zip(new_values, old_values))):
            raise ValueError("resume budget limits must explicitly increase at least one limit")
        config = OrchestratorConfig(config.project_dir, config.task_path, config.test_preset, config.allow_local_test_execution,
            test_backend=config.test_backend, docker_image=config.docker_image, docker_memory=config.docker_memory,
            docker_cpus=config.docker_cpus, docker_pids_limit=config.docker_pids_limit,
            allow_docker_test_execution=config.allow_docker_test_execution,
            docker_image_identity=config.docker_image_identity,
            max_corrections=config.max_corrections, agent_timeout_seconds=config.agent_timeout_seconds,
            test_timeout_seconds=config.test_timeout_seconds,
            run_timeout_seconds=min(config.run_timeout_seconds, run_timeout_seconds) if run_timeout_seconds is not None else config.run_timeout_seconds,
            developer_model=config.developer_model, reviewer_model=config.reviewer_model, base_ref=config.base_ref,
            developer_effort=config.developer_effort, reviewer_effort=config.reviewer_effort,
            mode=config.mode, workspace_mode=config.workspace_mode, checkpoint=config.checkpoint,
            shared_context=shared_context, parent_lock=parent_lock, lock_is_inherited=parent_lock is not None,
            max_agent_calls=proposed.max_agent_calls, max_input_tokens=proposed.max_input_tokens, max_output_tokens=proposed.max_output_tokens)
        deadline = started + config.run_timeout_seconds
        store = RunStateStore.open(plan.paths.run_dir)
        self._current_workflow_id = workflow_id
        state = plan.state
        task_text = store.paths.task.read_text(encoding="utf-8")
        task = load_task(store.paths.task)
        project, workspace = plan.workspace.workspace_dir, plan.workspace
        original = workspace.original_project_dir
        task_path = _workspace_task_path(config.task_path.expanduser().resolve(), original, project)
        expected_head = str(state["expected_head"])
        expected_fingerprint = str(state["expected_fingerprint"])
        iterations, corrections = int(state["iterations"]), int(state["corrections"])
        history = list(state.get("history", []))
        budget = BudgetManager(proposed, history)
        protected = dict(state.get("protected_files", {}))
        protected_artifacts = dict(state.get("protected_artifacts", {}))
        self._workspace_context = _workspace_context("worktree", original, workspace)
        resumes = list(state.get("resume_history", []))
        resumes.append({"at": datetime.now(UTC).isoformat(), "reason": plan.reason,
                        "previous_phase": state.get("phase"), "next_step": plan.next_step, "result": "running"})
        self._persistence_context = {"persistence_format": PERSISTENCE_FORMAT_VERSION, "workflow_id": workflow_id,
                                     "task_sha256": hashlib.sha256(task_text.encode("utf-8")).hexdigest(),
                                     "protected_files": protected, "protected_artifacts": protected_artifacts, "resume_history": resumes,
                                     "initial_head": state.get("initial_head", workspace.base_commit),
                                     "initial_fingerprint": state.get("initial_fingerprint", state.get("expected_fingerprint")),
                                     "active_duration_seconds": float(state.get("active_duration_seconds", 0.0))}
        store.event("resume_started", reason=plan.reason, previous_phase=state.get("phase"), next_step=plan.next_step)
        if proposed != previous_limits:
            store.event("budget_updated", previous=previous_limits.__dict__ if hasattr(previous_limits, '__dict__') else str(previous_limits),
                        current={"max_agent_calls": proposed.max_agent_calls, "max_input_tokens": proposed.max_input_tokens, "max_output_tokens": proposed.max_output_tokens})
        self._announce(f"workflow resumed: {workflow_id} ({plan.next_step})")
        final_test = _test_from_event(state.get("last_test_report"))
        final_reviewer: ReviewerRun | None = None
        checkpoint: CheckpointReport | None = None
        status, reason, next_step = WorkflowStatus.FAILED, "resume did not complete", plan.next_step
        try:
            lock_guard = _HeldProjectLock(parent_lock, original) if parent_lock is not None else ProjectLock(self._locks_dir, original)
            with lock_guard:
                while True:
                    self._check_timeout(deadline)
                    if next_step == "tests":
                        self._save(store, "testing_running", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="review")
                        self._current_iteration = iterations
                        final_test = self._run_tests(project, config, self._remaining_timeout(deadline, config.test_timeout_seconds))
                        history.append(_test_event(final_test))
                        if final_test.status in {TestStatus.TIMEOUT, TestStatus.ERROR, TestStatus.UNVERIFIED}:
                            status, reason = WorkflowStatus.BLOCKED, f"TestRunner {final_test.status}"
                            break
                        if final_test.project_fingerprint != expected_fingerprint:
                            status, reason = WorkflowStatus.FAILED, "project changed while tests were running"
                            break
                        expected_fingerprint = self._verify(project, expected_head, task_path, task_text)
                        store.event("tests_finished", iteration=iterations, status=final_test.status,
                                    logs=str(final_test.paths.run_dir), resumed=True)
                        self._save(store, "tested", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="review")
                        next_step = "review"
                    if next_step == "review":
                        _require_budget(budget)
                        if final_test is None:
                            raise ValueError("saved test evidence is unavailable for review resume")
                        if final_test.project_fingerprint != expected_fingerprint:
                            raise ValueError("saved test evidence is stale")
                        self._save(store, "review_running", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="review")
                        final_reviewer = self._reviewer.review(task, project,
                            developer_report=_saved_developer_report(state), test_report=final_test, base_ref=config.base_ref,
                            **_agent_options(config.reviewer_model, self._remaining_timeout(deadline, config.agent_timeout_seconds), config.reviewer_effort),
                            shared_context=config.shared_context,
                            test_policy=_policy(config))
                        history.append(_review_event(final_reviewer, task))
                        budget.record(str(final_reviewer.codex_result.paths.run_dir), "reviewer", final_reviewer.codex_result.usage)
                        store.event("review_finished", iteration=iterations, resumed=True,
                                    technical_status=final_reviewer.codex_result.status,
                                    verdict=final_reviewer.report.status if final_reviewer.report else None,
                                    validation_error=final_reviewer.validation_error,
                                    logs=str(final_reviewer.codex_result.paths.run_dir))
                        self._save(store, "reviewed", iterations, corrections, expected_head, expected_fingerprint, history,
                                   next_step="correction")
                        _require_agent(final_reviewer.technical_succeeded, "Reviewer failed")
                        expected_fingerprint = self._verify(project, expected_head, task_path, task_text)
                        changed = _protected_test_changes(
                            protected, _protected_test_files(
                                project, TECHNICAL_PROFILES.resolve(config.test_preset).protected_test_roots
                            )
                        )
                        changed.extend(_protected_artifact_changes(protected_artifacts))
                        if changed:
                            changed = sorted(changed)
                            history.append({"stage": "protected_files_violation", "paths": changed, "reason": "review"})
                            raise ValueError("protected files changed during review: " + ", ".join(changed))
                        report = final_reviewer.report
                        if report is None:
                            raise ValueError(final_reviewer.validation_error or "Reviewer returned no report")
                        if report.status == "approved" and final_test.status is TestStatus.PASSED:
                            next_step = "checkpoint"
                        elif report.status == "blocked":
                            status, reason = WorkflowStatus.BLOCKED, "Reviewer blocked"
                            break
                        else:
                            problems = _actionable_problems(report, final_test)
                            self._save(store, "reviewed", iterations, corrections, expected_head, expected_fingerprint,
                                       history, next_step="correction", pending_problems=problems)
                            if not problems:
                                status, reason = WorkflowStatus.BLOCKED, "no actionable application correction"
                                break
                            next_step = "correction"
                    if next_step == "correction":
                        problems = _persisted_problems(state)
                        if not problems:
                            raise ValueError("saved correction problems are unavailable")
                        if final_test is None or final_test.project_fingerprint != expected_fingerprint:
                            raise ValueError("saved test evidence is stale for correction resume")
                        if corrections >= config.max_corrections:
                            status, reason = WorkflowStatus.MAX_CORRECTIONS_REACHED, "maximum corrections reached"
                            break
                        _require_budget(budget)
                        corrections += 1
                        store.event("correction_requested", iteration=iterations + 1, problems=problems, resumed=True)
                        self._save(store, "correction_running", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="tests", pending_problems=problems)
                        developer_run = self._developer._correct_controlled(task, tuple(problems), project,
                            expected_head=expected_head, expected_fingerprint=expected_fingerprint,
                            protected_paths=tuple(sorted(protected)),
                            shared_context=config.shared_context,
                            test_diagnostic=(failure_diagnostic(final_test, expected_fingerprint=expected_fingerprint)
                                             if final_test.status is TestStatus.FAILED else None),
                            **_agent_options(config.developer_model, self._remaining_timeout(deadline, config.agent_timeout_seconds), config.developer_effort),
                            test_policy=_policy(config))
                        iterations += 1
                        history.append(_developer_event("correction", developer_run))
                        budget.record(str(developer_run.codex_result.paths.run_dir), "developer", developer_run.codex_result.usage)
                        _require_agent(developer_run.technical_succeeded, "Developer correction failed")
                        expected_fingerprint = self._verify(project, expected_head, task_path, task_text)
                        changed = _protected_test_changes(
                            protected, _protected_test_files(
                                project, TECHNICAL_PROFILES.resolve(config.test_preset).protected_test_roots
                            )
                        )
                        changed.extend(_protected_artifact_changes(protected_artifacts))
                        if changed:
                            history.append({"stage": "protected_files_violation", "paths": changed})
                            raise ValueError("protected pre-existing tests changed during correction: " + ", ".join(changed))
                        self._save(store, "corrected", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="tests")
                        next_step = "tests"
                        state = {**state, "pending_problems": []}
                        continue
                    if next_step == "checkpoint":
                        if final_test is None:
                            final_test = _test_from_event(state.get("last_test_report"))
                        if final_test is None:
                            raise ValueError("saved test evidence is unavailable for checkpoint")
                        self._save(store, "checkpoint_intent", iterations, corrections, expected_head, expected_fingerprint,
                                   history, next_step="checkpoint")
                        if plan.existing_checkpoint:
                            checkpoint = CheckpointReport(CheckpointStatus.CREATED, plan.existing_checkpoint, expected_head,
                                workspace.workspace_branch, None, (), expected_fingerprint, 0.0)
                            history.append(_checkpoint_event(checkpoint))
                            store.event("checkpoint_recovered", commit_hash=plan.existing_checkpoint, resumed=True)
                        else:
                            checkpoint = self._checkpoint(config, workspace, task, expected_head, expected_fingerprint,
                                                          corrections, final_test, "approved", workflow_id, history)
                        store.event("checkpoint_finished", resumed=True, **_checkpoint_json(checkpoint))
                        if checkpoint.status is CheckpointStatus.FAILED:
                            status, reason = WorkflowStatus.FAILED, checkpoint.error_message or "checkpoint failed"
                        else:
                            status, reason = WorkflowStatus.SUCCEEDED, "approved with independent passing tests"
                            expected_head = checkpoint.commit_hash or expected_head
                        self._save(store, "checkpointed", iterations, corrections, expected_head, expected_fingerprint,
                                   history)
                        break
        except KeyboardInterrupt:
            status, reason = WorkflowStatus.INTERRUPTED, "interrupted by user"
        except TimeoutError as exc:
            status, reason = WorkflowStatus.TIMED_OUT, str(exc)
        except BudgetExceeded as exc:
            status, reason = WorkflowStatus.BUDGET_EXHAUSTED, str(exc)
            store.event("agent_refused_by_budget", reason=str(exc), resumed=True)
        except (ValueError, RuntimeError) as exc:
            status, reason = WorkflowStatus.FAILED, str(exc)
        duration = time.monotonic() - started
        resumes[-1]["result"] = str(status)
        store.event("resume_finished", status=status, reason=reason)
        report = _final_report(status, reason, duration, iterations, corrections, config.mode, "worktree", original,
                               workspace, str(state.get("initial_head", workspace.base_commit)), _git_head(project), str(state.get("initial_fingerprint", state.get("expected_fingerprint"))),
                               project_fingerprint(project), _git_status(project), history, final_reviewer, final_test, checkpoint, budget.snapshot())
        report["resumes"] = resumes
        report["attempt_duration_seconds"] = duration
        report["active_duration_seconds"] = float(state.get("active_duration_seconds", 0.0)) + duration
        report["calendar_duration_seconds"] = _calendar_duration(plan.config.get("created_at"), report["active_duration_seconds"])
        self._persistence_context["active_duration_seconds"] = report["active_duration_seconds"]
        store.save_report(report)
        previous = store.load_state()
        self._save(store, status, iterations, corrections, expected_head, project_fingerprint(project), history,
                   next_step=previous.get("next_step") if isinstance(previous.get("next_step"), str) else None,
                   interrupted_from=str(previous.get("phase", "")),
                   pending_problems=list(previous.get("pending_problems", [])) if isinstance(previous.get("pending_problems"), list) else None)
        return OrchestratorResult(status, reason, duration, iterations, corrections, store.paths,
                                  final_reviewer.report.status if final_reviewer and final_reviewer.report else None,
                                  final_test.status if final_test else None, workspace, checkpoint)

    def _verify(self, project: Path, expected_head: str, task_path: Path, task_text: str) -> str:
        if _git_head(project) != expected_head:
            raise ValueError("target HEAD changed unexpectedly")
        if _read_task(task_path) != task_text:
            raise ValueError("original task changed unexpectedly")
        return project_fingerprint(project)

    def _check_timeout(self, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("global run timeout reached")

    @staticmethod
    def _remaining_timeout(deadline: float, configured: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("global run timeout reached")
        return min(configured, remaining)

    def _save(self, store: RunStateStore, phase: object, iterations: int, corrections: int, head: str,
              fingerprint: str, history: list[dict[str, object]], *, next_step: str | None = None,
              pending_problems: list[str] | None = None, interrupted_from: str | None = None) -> None:
        last_developer = next((item for item in reversed(history) if item.get("stage") in {"implementation", "correction"}), None)
        last_tests = next((item for item in reversed(history) if item.get("stage") == "tests"), None)
        last_review = next((item for item in reversed(history) if item.get("stage") == "review"), None)
        last_checkpoint = next((item for item in reversed(history) if item.get("stage") == "checkpoint"), None)
        completed = {"implemented": "developer", "repair_started": "setup", "tested": "tests", "reviewed": "review",
                     "corrected": "developer", "checkpointed": "checkpoint"}.get(str(phase))
        active = float(self._persistence_context.get("active_duration_seconds", 0.0))
        store.save_state({"phase": str(phase), "current_step": str(phase), "last_completed_step": completed or (history[-1].get("stage") if history else None),
                          "next_step": next_step, "iterations": iterations, "corrections": corrections,
                          "expected_head": head, "expected_fingerprint": fingerprint, "history": history,
                          "last_developer_report": last_developer, "last_test_report": last_tests,
                          "last_reviewer_report": last_review, "checkpoint": last_checkpoint,
                          "pending_problems": pending_problems or [], "interrupted_from": interrupted_from,
                          "resume_history": self._persistence_context.get("resume_history", []),
                          "initial_head": self._persistence_context.get("initial_head", head),
                          "initial_fingerprint": self._persistence_context.get("initial_fingerprint", fingerprint),
                          "active_duration_seconds": active,
                          **self._persistence_context,
                          **self._workspace_context})

    def _announce(self, message: str) -> None:
        self._progress(message)

    def set_progress(self, progress: Callable[[str], None]) -> None:
        """Attach a parent-owned, sanitized progress relay before execution."""
        self._progress = progress

    def _preflight_tests(self, config: OrchestratorConfig) -> str | None:
        """Reject absent authorization/Docker prerequisites before side effects."""
        if config.multi_component_scope is not None:
            identities: dict[str, str] = {}
            mysql_identities: dict[str, str] = {}
            for component in config.multi_component_scope.validations:
                if component.test_backend == "local":
                    if not config.allow_local_test_execution:
                        raise ValueError("multi-component plan requires --allow-local-test-execution")
                    continue
                if not config.allow_docker_test_execution:
                    raise ValueError("multi-component plan requires --allow-docker-test-execution")
                from .docker_runner import DockerOptions, DockerRunner
                verified = DockerRunner().verify(DockerOptions(component.docker_image or "", component.docker_memory or "512m",
                                                               component.docker_cpus or "1", component.docker_pids_limit or 128),
                                                 profile=TECHNICAL_PROFILES.resolve(component.test_preset))
                if component.test_preset == "laravel-api" and component.laravel_database_engine == "mysql":
                    from .docker_services import DockerServiceManager, MySQLServiceOptions
                    service = DockerServiceManager().verify(MySQLServiceOptions(component.mysql_image or "", component.docker_image or "",
                                                                                component.docker_memory or "768m", component.docker_cpus or "1",
                                                                                component.docker_pids_limit or 128))
                    expected_service = {key: (mysql, client) for key, mysql, client in config.component_mysql_image_identities}.get(component.identifier)
                    if expected_service is not None and expected_service != (service.mysql_image_id, service.client_image_id):
                        raise ValueError("persisted MySQL service image identity no longer matches the local image")
                    mysql_identities[component.identifier] = service.mysql_image_id
                expected = dict(config.component_image_identities).get(component.identifier)
                if expected is not None and expected != verified.image_id:
                    raise ValueError("persisted Docker image identity no longer matches the local image")
                identities[component.identifier] = verified.image_id
            expected_identities = dict(config.component_image_identities)
            if any(expected_identities.get(identifier) != image_id for identifier, image_id in identities.items()):
                raise ValueError("persisted Docker component identities are incoherent")
            self._expected_component_images = identities
            self._expected_component_mysql_images = mysql_identities
            return None
        if config.test_backend == "local":
            if not config.allow_local_test_execution:
                raise ValueError("local tests require --allow-local-test-execution")
            return None
        if not config.allow_docker_test_execution:
            raise ValueError("Docker tests require --allow-docker-test-execution")
        from .docker_runner import DockerOptions, DockerRunner
        verified = DockerRunner().verify(DockerOptions(config.docker_image or "", config.docker_memory, config.docker_cpus, config.docker_pids_limit),
                                         profile=TECHNICAL_PROFILES.resolve(config.test_preset))
        if config.test_preset == "laravel-api" and config.laravel_database_engine == "mysql":
            from .docker_services import DockerServiceManager, MySQLServiceOptions
            DockerServiceManager().verify(MySQLServiceOptions(config.mysql_image or "", config.docker_image or ""))
        expected = config.docker_image_identity
        if expected is not None and expected != verified.image_id:
            raise ValueError("persisted Docker image identity no longer matches the local image")
        return verified.image_id

    def _run_tests(self, project: Path, config: OrchestratorConfig, timeout_seconds: float | None = None) -> TestReport | ValidationBatch:
        timeout = config.test_timeout_seconds if timeout_seconds is None else timeout_seconds
        if config.multi_component_scope is not None:
            scope = config.multi_component_scope
            before = project_fingerprint(project)
            expected_head = _git_head(project)
            expected_branch = _git_text(project, "branch", "--show-current")
            deadline = time.monotonic() + timeout
            results: list[ComponentValidationEvidence] = []
            unexecuted: list[tuple[str, str]] = []
            for index, component in enumerate(scope.validations):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    unexecuted.append((component.identifier, "multi-component validation deadline reached"))
                    unexecuted.extend((item.identifier, "not executed after validation deadline")
                                      for item in scope.validations[index + 1:])
                    break
                if (_git_head(project) != expected_head or _git_text(project, "branch", "--show-current") != expected_branch or
                        project_fingerprint(project) != before):
                    unexecuted.append((component.identifier, "worktree changed during component validation"))
                    unexecuted.extend((item.identifier, "not executed after integrity failure")
                                      for item in scope.validations[index + 1:])
                    break
                target = Path(project) / component.path
                try:
                    from .project_config import resolve_component_path
                    target = resolve_component_path(project, component.path)
                    if component.test_backend == "local":
                        report = self._test_runner.run_preset(target, component.test_preset,
                            allow_local_execution=config.allow_local_test_execution, timeout_seconds=remaining)
                    else:
                        from .docker_runner import DockerOptions
                        report = self._test_runner.run_preset(target, component.test_preset,
                            allow_local_execution=False, timeout_seconds=remaining, backend="docker",
                            docker_options=DockerOptions(component.docker_image or "", component.docker_memory or "512m",
                                                         component.docker_cpus or "1", component.docker_pids_limit or 128),
                            allow_docker_execution=config.allow_docker_test_execution,
                            laravel_database_engine=component.laravel_database_engine or "sqlite",
                            mysql_image=component.mysql_image)
                    evidence = ComponentValidationEvidence(component.identifier, component.path,
                        project_fingerprint(target), report)
                    if not evidence.provenance_coherent(
                            component, project,
                            getattr(self, "_expected_component_images", {}).get(component.identifier),
                            getattr(self, "_expected_component_mysql_images", {}).get(component.identifier)):
                        raise ValueError("TestRunner validation evidence is incoherent")
                    reference = _validation_reference(evidence)
                    seen = getattr(self, "_seen_validation_refs", set(config.prior_validation_refs))
                    if reference[0] in {item[0] for item in seen} or reference[1] in {item[1] for item in seen}:
                        raise ValueError("TestRunner validation evidence was already received in this Project Run")
                    seen.add(reference)
                    self._seen_validation_refs = seen
                    results.append(evidence)
                    if report.status in {TestStatus.TIMEOUT, TestStatus.ERROR, TestStatus.UNVERIFIED}:
                        unexecuted.extend((item.identifier, "not executed after technical validation failure")
                                          for item in scope.validations[index + 1:])
                        break
                except (ValueError, OSError) as exc:
                    unexecuted.append((component.identifier, str(exc)))
                    unexecuted.extend((item.identifier, "not executed after technical validation failure")
                                      for item in scope.validations[index + 1:])
                    break
            return ValidationBatch(scope.plan_id, scope.task_id, scope.components_fingerprint, before,
                                   tuple(item.identifier for item in scope.validations), tuple(results), tuple(unexecuted),
                                   getattr(self, "_current_workflow_id", ""),
                                   getattr(self, "_current_iteration", 0), expected_head, expected_branch,
                                   tuple(sorted(getattr(self, "_expected_component_images", {}).items())))
        if config.test_backend == "local":
            return self._test_runner.run_preset(project, config.test_preset, allow_local_execution=config.allow_local_test_execution,
                                                timeout_seconds=timeout)
        from .docker_runner import DockerOptions
        return self._test_runner.run_preset(project, config.test_preset, allow_local_execution=False,
            timeout_seconds=timeout, backend="docker",
            docker_options=DockerOptions(config.docker_image or "", config.docker_memory, config.docker_cpus, config.docker_pids_limit),
            allow_docker_execution=config.allow_docker_test_execution,
            laravel_database_engine=config.laravel_database_engine, mysql_image=config.mysql_image)

    def _checkpoint(self, config: OrchestratorConfig, workspace: WorkspaceInfo | None, task: DevelopmentTask,
                    expected_head: str, fingerprint: str, corrections: int, tests: TestReport, reviewer_status: str,
                    workflow_id: str, history: list[dict[str, object]]) -> CheckpointReport:
        if config.test_backend == "docker" and (tests.backend != "docker" or not tests.image_identity or
                                                   not tests.snapshot_fingerprint or tests.cleanup != "removed"):
            report = CheckpointReport(CheckpointStatus.FAILED, None, expected_head,
                                      workspace.workspace_branch if workspace else None, None, (), fingerprint, 0.0,
                                      "checkpoint requires complete coherent Docker evidence")
        elif not config.checkpoint:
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


def _git_text(project: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError("unable to inspect target Git state")
    return completed.stdout.strip()


def _git_common_dir(project: Path) -> Path:
    completed = subprocess.run(["git", "-C", str(Path(project).resolve()), "rev-parse", "--git-common-dir"],
                               text=True, encoding="utf-8", errors="replace", capture_output=True, check=False)
    if completed.returncode != 0 or not completed.stdout.strip():
        # Validation happens immediately after acquisition; retain a deterministic
        # identity for legacy unit-test doubles until that validation rejects them.
        return Path(project).resolve()
    common = Path(completed.stdout.strip())
    return (Path(project).resolve() / common).resolve() if not common.is_absolute() else common.resolve()


def _required_parent_lock(config: OrchestratorConfig) -> ProjectLock:
    if config.parent_lock is None:
        raise ValueError("workflow lock was not established")
    return config.parent_lock


def _git_status(project: Path) -> list[str]:
    completed = subprocess.run(["git", "-C", str(project), "status", "--porcelain"], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    return completed.stdout.splitlines() if completed.returncode == 0 else []


def _git_index_fingerprint(project: Path) -> str:
    """Fingerprint staged paths/modes without parsing whitespace-delimited Git output."""
    completed = subprocess.run(["git", "-C", str(project), "ls-files", "--stage", "-z"],
                               capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError("unable to inspect target Git index")
    return hashlib.sha256(completed.stdout).hexdigest()


def _require_agent(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)

def _agent_options(model: str | None, timeout_seconds: float, effort: str | None) -> dict[str, object]:
    options: dict[str, object] = {"model": model, "timeout_seconds": timeout_seconds}
    if effort is not None: options["reasoning_effort"] = effort
    return options


def _policy(config: OrchestratorConfig) -> AgentTestPolicy | MultiComponentAgentTestPolicy:
    return (MultiComponentAgentTestPolicy(config.multi_component_scope)
            if config.multi_component_scope is not None else AgentTestPolicy(config.test_backend, config.test_preset))


def _developer_json(run: DeveloperRun | None) -> dict[str, object] | None:
    if run.report is None:
        return None
    return {"status": run.report.status, "summary": run.report.summary, "files_changed": list(run.report.files_changed),
            "tests": list(run.report.tests), "known_issues": list(run.report.known_issues), "decisions": list(run.report.decisions)}


def _actionable_problems(report: object, tests: TestReport | ValidationBatch) -> list[str]:
    problems = [f"{issue.id}: {issue.description}\nCorrection attendue: {issue.suggested_fix}"
                for issue in report.issues if issue.blocking]
    if tests.status is TestStatus.FAILED:
        if isinstance(tests, ValidationBatch):
            failed = ", ".join(item.component_id for item in tests.results if item.report.status is TestStatus.FAILED)
            problems.append(f"Les validations indépendantes ont échoué pour : {failed or 'composant inconnu'}. Consulte les rapports TestRunner.")
        else:
            problems.append(f"Les tests indépendants ont échoué (code {tests.exit_code}). Consulte le rapport TestRunner.")
    return problems


def _reviewer_approval_is_complete(task: DevelopmentTask, report: object) -> bool:
    """Do not trust an injected/simulated approved verdict without its AC proof."""
    criteria = getattr(report, "acceptance_criteria", ())
    expected = {item.id for item in task.identified_acceptance_criteria}
    if not isinstance(criteria, tuple) or len(criteria) != len(expected):
        return False
    observed = {getattr(item, "criterion_id", None): getattr(item, "status", None) for item in criteria}
    if set(observed) != expected or any(status != "passed" for status in observed.values()):
        return False
    return not any(getattr(issue, "blocking", False) for issue in getattr(report, "issues", ()))

def _persisted_problems(state: dict[str, object]) -> list[str]:
    saved = state.get("pending_problems")
    if isinstance(saved, list) and saved and all(isinstance(item, str) and item.strip() for item in saved):
        return list(saved)
    review = state.get("last_reviewer_report")
    tests = state.get("last_test_report")
    report = review.get("report") if isinstance(review, dict) else None
    if not isinstance(report, dict) or review.get("report_status") != "changes_required": return []
    issues = report.get("issues")
    if not isinstance(issues, list): return []
    problems = [f"{item.get('id')}: {item.get('description')}\nCorrection attendue: {item.get('suggested_fix')}"
                for item in issues if isinstance(item, dict) and item.get("blocking") is True
                and all(isinstance(item.get(key), str) and item[key].strip() for key in ("id", "description", "suggested_fix"))]
    if isinstance(tests, dict) and tests.get("status") == "failed":
        problems.append(f"Les tests indépendants ont échoué (code {tests.get('exit_code')}). Consulte le rapport TestRunner.")
    return problems


def _developer_event(stage: str, run: DeveloperRun) -> dict[str, object]:
    return {"stage": stage, "technical_status": str(run.codex_result.status), "report_status": run.report.status if run.report else None,
            "logs": str(run.codex_result.paths.run_dir), "usage": _usage(run.codex_result.usage),
            "report": _developer_json(run)}


def _test_event(report: TestReport | ValidationBatch) -> dict[str, object]:
    if isinstance(report, ValidationBatch):
        return {"stage": "tests", "multi_component_batch": report.as_evidence(),
                "status": str(report.status), "project_fingerprint": report.worktree_fingerprint,
                "logs": _test_logs(report)}
    return {"stage": "tests", "status": str(report.status), "tests_run": report.tests_run,
            "logs": str(report.paths.run_dir), "exit_code": report.exit_code, "command": list(report.command),
            "duration_seconds": report.duration_seconds, "error_message": report.error_message,
            "project_fingerprint": report.project_fingerprint, "backend": report.backend,
            "image_identity": report.image_identity, "snapshot_fingerprint": report.snapshot_fingerprint,
            "mysql_image_identity": report.mysql_image_identity,
            "isolation": report.isolation, "cleanup": report.cleanup,
            "snapshot_duration_seconds": report.snapshot_duration_seconds,
            "container_duration_seconds": report.container_duration_seconds,
            "cleanup_duration_seconds": report.cleanup_duration_seconds,
            "technical_profile": report.technical_profile, "evidence_kind": report.evidence_kind,
            "controls_executed": report.controls_executed}


def _test_logs(report: TestReport | ValidationBatch) -> str:
    if isinstance(report, ValidationBatch):
        return ",".join(str(item.report.paths.run_dir) for item in report.results)
    return str(report.paths.run_dir)


def _failure_diagnostic(report: TestReport | ValidationBatch, fingerprint: str) -> str:
    return report.failure_diagnostic() if isinstance(report, ValidationBatch) else failure_diagnostic(report, expected_fingerprint=fingerprint)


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
                  tests: TestReport | ValidationBatch | None, checkpoint: CheckpointReport | None, budget: object | None = None) -> dict[str, object]:
    usage_rows = [item["usage"] for item in history if "usage" in item]
    usage = {key: (sum(row[key] for row in usage_rows if row[key] is not None) if any(row[key] is not None for row in usage_rows) else None)
             for key in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")}
    resolved_issues, unresolved_issues = classify_issues(history)
    last_review_event = next((item for item in reversed(history) if item.get("stage") == "review"), None)
    reviewer_status = reviewer.report.status if reviewer and reviewer.report else (last_review_event.get("report_status") if isinstance(last_review_event, dict) else None)
    reviewer_error = reviewer.validation_error if reviewer else (last_review_event.get("validation_error") if isinstance(last_review_event, dict) else None)
    reviewer_raw = str(reviewer.codex_result.paths.response) if reviewer else (last_review_event.get("raw_response") if isinstance(last_review_event, dict) else None)
    return {"status": status, "reason": reason, "mode": mode, "workspace_mode": workspace_mode,
            "original_project_dir": str(original_project), "workspace_dir": str(workspace.workspace_dir) if workspace else None,
            "workspace_branch": workspace.workspace_branch if workspace else None,
            "workspace_id": workspace.workspace_id if workspace else None,
            "base_commit": workspace.base_commit if workspace else initial_head,
            "duration_seconds": duration, "iterations": iterations,
            "corrections": corrections, "steps": history, "usage": usage,
            "last_reviewer_verdict": reviewer_status,
            "last_reviewer_validation_error": reviewer_error,
            "last_reviewer_raw_response": reviewer_raw,
            "last_test_status": tests.status if tests else None,
            "last_validation_batch": tests.as_evidence() if isinstance(tests, ValidationBatch) else None,
            "initial_head": initial_head, "final_head": final_head,
            "initial_fingerprint": initial_fingerprint, "final_fingerprint": final_fingerprint,
            "final_git_status": final_status,
            "unresolved_issues": unresolved_issues,
            "resolved_issues": resolved_issues,
            "protected_files_modified": [path for item in history if item["stage"] == "protected_files_violation"
                                         for path in item["paths"]],
            "checkpoint": _checkpoint_json(checkpoint),
            "budget": ({"agent_calls": budget.agent_calls, "input_tokens": budget.input_tokens,
                         "cached_input_tokens": budget.cached_input_tokens, "uncached_input_tokens": budget.uncached_input_tokens,
                         "output_tokens": budget.output_tokens, "unknown_usage_calls": budget.unknown_usage_calls} if budget else None)}


def _config_json(config: OrchestratorConfig, original_project: Path, workspace: WorkspaceInfo | None) -> dict[str, object]:
    return {"persistence_format": PERSISTENCE_FORMAT_VERSION,
            "workflow_id": None,
            "project": str(workspace.workspace_dir if workspace else original_project),
            "original_project_dir": str(original_project), "workspace_mode": config.workspace_mode,
            "workspace_dir": str(workspace.workspace_dir) if workspace else None,
            "workspace_branch": workspace.workspace_branch if workspace else None,
            "workspace_id": workspace.workspace_id if workspace else None,
            "base_commit": workspace.base_commit if workspace else None,
            "task": str(config.task_path.resolve()), "test_preset": config.test_preset,
            "test_backend": config.test_backend, "docker_image": config.docker_image,
            "docker_image_identity": config.docker_image_identity,
            "docker_memory": config.docker_memory, "docker_cpus": config.docker_cpus,
            "docker_pids_limit": config.docker_pids_limit,
            "laravel_database_engine": config.laravel_database_engine, "mysql_image": config.mysql_image,
            "max_corrections": config.max_corrections, "agent_timeout_seconds": config.agent_timeout_seconds,
            "test_timeout_seconds": config.test_timeout_seconds, "run_timeout_seconds": config.run_timeout_seconds,
            "developer_model": config.developer_model, "reviewer_model": config.reviewer_model, "mode": config.mode,
            "developer_effort": config.developer_effort, "reviewer_effort": config.reviewer_effort,
            "checkpoint": config.checkpoint, "max_agent_calls": config.max_agent_calls,
            "max_input_tokens": config.max_input_tokens, "max_output_tokens": config.max_output_tokens,
            "profile_name": config.profile_name, "profile_source": config.profile_source,
            "project_parent_lock": config.lock_is_inherited,
            "multi_component_scope": config.multi_component_scope.as_json() if config.multi_component_scope else None}


def _config_from_persistence(value: dict[str, object], allow_local_test_execution: bool, allow_docker_test_execution: bool = False) -> OrchestratorConfig:
    """Recreate only the documented configuration fields; never trust extra JSON."""
    try:
        if value.get("multi_component_scope") is not None:
            raise ValueError("multi-component child workflows may only resume through the Project Orchestrator")
        return OrchestratorConfig(Path(str(value["original_project_dir"])), Path(str(value["task"])),
            str(value["test_preset"]), allow_local_test_execution, max_corrections=int(value["max_corrections"]),
            test_backend=str(value.get("test_backend", "local")), docker_image=value.get("docker_image") if isinstance(value.get("docker_image"),str) else None,
            docker_memory=str(value.get("docker_memory", "512m")), docker_cpus=str(value.get("docker_cpus", "1")),
            docker_pids_limit=int(value.get("docker_pids_limit", 128)), allow_docker_test_execution=allow_docker_test_execution,
            docker_image_identity=value.get("docker_image_identity") if isinstance(value.get("docker_image_identity"),str) else None,
            agent_timeout_seconds=float(value["agent_timeout_seconds"]),
            test_timeout_seconds=float(value["test_timeout_seconds"]), run_timeout_seconds=float(value["run_timeout_seconds"]),
            developer_model=value.get("developer_model") if isinstance(value.get("developer_model"), str) else None,
            reviewer_model=value.get("reviewer_model") if isinstance(value.get("reviewer_model"), str) else None,
            developer_effort=value.get("developer_effort") if isinstance(value.get("developer_effort"), str) else None,
            reviewer_effort=value.get("reviewer_effort") if isinstance(value.get("reviewer_effort"), str) else None,
            mode=str(value["mode"]), workspace_mode="worktree", checkpoint=bool(value.get("checkpoint", False)),
            max_agent_calls=value.get("max_agent_calls") if isinstance(value.get("max_agent_calls"), int) else None,
            max_input_tokens=value.get("max_input_tokens") if isinstance(value.get("max_input_tokens"), int) else None,
            max_output_tokens=value.get("max_output_tokens") if isinstance(value.get("max_output_tokens"), int) else None,
            laravel_database_engine=str(value.get("laravel_database_engine", "sqlite")),
            mysql_image=value.get("mysql_image") if isinstance(value.get("mysql_image"), str) else None)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("workflow configuration is incomplete or invalid") from exc


def _test_from_event(value: object) -> TestReport | None:
    if not isinstance(value, dict) or value.get("stage") != "tests":
        return None
    try:
        run_dir = Path(str(value["logs"]))
        command = tuple(str(item) for item in value.get("command", ()))
        return TestReport(TestStatus(str(value["status"])), command, value.get("exit_code"), float(value.get("duration_seconds", 0.0)),
                          value.get("tests_run"), run_dir / "stdout.log", run_dir / "stderr.log", None,
                          run_dir.name, str(value.get("project_fingerprint", "")),
                          TestRunPaths(run_dir, run_dir / "stdout.log", run_dir / "stderr.log", run_dir / "report.json"),
                          backend=str(value.get("backend", "local")), image_identity=value.get("image_identity") if isinstance(value.get("image_identity"),str) else None,
                          snapshot_fingerprint=value.get("snapshot_fingerprint") if isinstance(value.get("snapshot_fingerprint"),str) else None,
                          isolation=value.get("isolation") if isinstance(value.get("isolation"),dict) else None,
                          cleanup=value.get("cleanup") if isinstance(value.get("cleanup"),str) else None,
                          snapshot_duration_seconds=float(value["snapshot_duration_seconds"]) if isinstance(value.get("snapshot_duration_seconds"),(int,float)) else None,
                          container_duration_seconds=float(value["container_duration_seconds"]) if isinstance(value.get("container_duration_seconds"),(int,float)) else None,
                          cleanup_duration_seconds=float(value["cleanup_duration_seconds"]) if isinstance(value.get("cleanup_duration_seconds"),(int,float)) else None,
                          technical_profile=value.get("technical_profile") if isinstance(value.get("technical_profile"),str) else None,
                          evidence_kind=value.get("evidence_kind") if isinstance(value.get("evidence_kind"),str) else None,
                          controls_executed=value.get("controls_executed") if isinstance(value.get("controls_executed"),int) and not isinstance(value.get("controls_executed"),bool) else None,
                          database_engine=value.get("database_engine") if isinstance(value.get("database_engine"), str) else None,
                          mysql_image_identity=value.get("mysql_image_identity") if isinstance(value.get("mysql_image_identity"), str) else None)
    except (KeyError, TypeError, ValueError):
        return None


def _saved_developer_report(state: dict[str, object]) -> object | None:
    value = state.get("last_developer_report")
    return value.get("report") if isinstance(value, dict) else None

def _calendar_duration(value: object, fallback: float) -> float:
    if isinstance(value, str):
        try: return max(0.0, (datetime.now(UTC) - datetime.fromisoformat(value)).total_seconds())
        except ValueError: pass
    return fallback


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


def _scope_tree(project: Path) -> dict[str, str]:
    """Snapshot observed files for a v2 task-scope check.

    Git ignores are intentionally not an escape hatch: regular ignored files
    are also visible here.  Links/reparse points fail closed because a path
    scope is not meaningful when traversal can leave the worktree.
    """
    result: dict[str, str] = {}
    for path in project.rglob("*"):
        relative = path.relative_to(project)
        if relative.parts and relative.parts[0] == ".git":
            continue
        try:
            info = path.lstat()
        except OSError as exc:
            raise ValueError(f"cannot inspect multi-component task path: {path}") from exc
        if path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError(f"unsafe link or junction in multi-component task path: {path}")
        if relative.name == ".git":
            raise ValueError(f"nested Git metadata is forbidden in a multi-component task: {path}")
        relative_name = relative.as_posix()
        mode = info.st_mode & 0o7777
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[relative_name] = f"file:{mode:o}:{digest}"
        elif path.is_dir():
            result[relative_name] = f"dir:{mode:o}"
        else:
            raise ValueError(f"unsafe special file in multi-component task path: {path}")
    return result


def _scope_violations(project: Path, reference: dict[str, str], scope: MultiComponentTaskScope) -> list[str]:
    current = _scope_tree(project)
    altered = sorted(set(reference) | set(current))
    return [path for path in altered if reference.get(path) != current.get(path) and not validate_changed_path(scope, path)]


def _correction_violation_reason(changed: list[str], scope_changes: list[str],
                                 protected_artifact_changes: list[str]) -> str | None:
    """Name a correction violation precisely without changing its fail-closed outcome."""
    if scope_changes:
        return "task scope violation during correction: " + ", ".join(scope_changes)
    if changed and not protected_artifact_changes:
        return "protected pre-existing tests changed during correction: " + ", ".join(changed)
    return None


def _validation_reference(evidence: ComponentValidationEvidence) -> tuple[str, str]:
    """Return immutable run/path identities captured when evidence arrives.

    Paths are canonicalised once for equality only.  The durable report digest
    is still checked by ValidationBatch on every later consultation.
    """
    report = evidence.report
    try:
        canonical = str(report.paths.report.resolve(strict=True))
    except OSError as exc:
        raise ValueError("TestRunner durable report is unavailable") from exc
    if not report.run_id or not evidence.report_sha256:
        raise ValueError("TestRunner durable report identity is incomplete")
    return report.run_id, canonical


def _protected_test_files(project: Path, roots: tuple[str, ...]) -> dict[str, str]:
    """Snapshot only pre-existing test files; new test files remain permitted."""
    snapshot: dict[str, str] = {}
    for relative_root in roots:
        root = project / relative_root
        if not root.is_dir():
            continue
        snapshot.update({
            item.relative_to(project).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in root.rglob("*") if item.is_file() and "__pycache__" not in item.parts
        })
    return snapshot


def _protected_test_current(project: Path, expected: dict[str, str]) -> dict[str, str]:
    """Re-read precisely the already protected tests, across all components."""
    current: dict[str, str] = {}
    for relative in expected:
        candidate = project / relative
        try:
            info = candidate.lstat()
            if candidate.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400) or not candidate.is_file():
                continue
            current[relative] = hashlib.sha256(candidate.read_bytes()).hexdigest()
        except OSError:
            continue
    return current


def _protected_test_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(path for path, digest in before.items() if after.get(path) != digest)


def _protected_artifact_changes(before: dict[str, str]) -> list[str]:
    """Report changed or missing external artifacts without attempting a repair."""
    changed: list[str] = []
    for raw_path, digest in before.items():
        path = Path(raw_path)
        try:
            current = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError:
            current = None
        if current != digest:
            changed.append(raw_path)
    return changed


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
