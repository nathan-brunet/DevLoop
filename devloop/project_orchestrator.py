"""Sequential coordinator for validated plan tasks in one retained worktree."""
from __future__ import annotations

import json
import os
import hashlib
import copy
import time
import uuid
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

from .budget import BudgetLimits, BudgetManager
from .orchestrator import Orchestrator, OrchestratorConfig, OrchestratorResult, ProjectLock
from .planning import PlanStore, git_head, load_persisted_plan_metadata, plan_from_json, validate_plan
from .task_generator import GeneratedTaskSet, TaskGenerator
from .targets import validate_git_target_project
from .test_runner import evidence_has_effective_validation, project_fingerprint
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
from .multicomponent_execution import MultiComponentTaskScope, scope_from_persisted
from .project_config import ProjectComponent, resolve_component_path
from .workspace import WorkspaceInfo, WorkspaceManager
from .project_context import add_completed, initial as initial_context, render as render_context, save as save_context
from .project_state import ProjectStateStore
from .resume import ResumeManager

if TYPE_CHECKING:
    from .project_global_review import GlobalReviewResult
    from .project_validation import ProjectValidationResult

class ProjectFinalValidation(Protocol):
    """Contract reserved for the final project-validation milestone.

    It deliberately exposes only operations that accept the Project Run's
    already-held lease.  A future lifecycle integration therefore cannot
    accidentally acquire a second incompatible lock from a child workflow.
    """

    def validate_locked(self, run_id: str, lock: ProjectLock, *,
                        allow_local_test_execution: bool = False,
                        allow_docker_test_execution: bool = False,
                        test_timeout_seconds: float | None = None) -> "ProjectValidationResult": ...


class ProjectFinalReview(Protocol):
    """Read-only semantic review counterpart using the same inherited lease."""

    def review_locked(self, run_id: str, lock: ProjectLock, *,
                      allow_local_test_execution: bool = False,
                      allow_docker_test_execution: bool = False,
                      model: str | None = None, reasoning_effort: str | None = None,
                      timeout_seconds: float = 600.0,
                      deterministic_validation: "ProjectValidationResult | None" = None) -> "GlobalReviewResult": ...


@dataclass(frozen=True, slots=True)
class ProjectFinalValidationDependencies:
    """Explicit collaborators for a later final-validation lifecycle step.

    The orchestrator stores this bundle but does not invoke it in 7.3.1.
    Keeping it injected makes regular project runs independent from Codex
    construction and keeps tests fully simulated.
    """

    validator: ProjectFinalValidation
    reviewer: ProjectFinalReview


@dataclass(frozen=True, slots=True)
class ProjectRunConfig:
    plan_id: str
    project_dir: Path
    test_preset: str
    allow_local_test_execution: bool = False
    test_backend: str = "local"
    docker_image: str | None = None
    allow_docker_test_execution: bool = False
    max_corrections: int = 3
    agent_timeout_seconds: float = 600.0
    test_timeout_seconds: float = 300.0
    project_timeout_seconds: float = 3600.0
    max_agent_calls: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    enable_final_validation: bool = False
    laravel_database_engine: str = "sqlite"
    mysql_image: str | None = None
    tasks_only: bool = False

    def __post_init__(self) -> None:
        if self.test_preset == "multi-component":
            if self.tasks_only and self.enable_final_validation:
                raise ValueError("--tasks-only cannot enable global validation")
            if not self.tasks_only and not self.enable_final_validation:
                raise ValueError("multi-component execution requires global validation unless --tasks-only is selected")
            if (self.test_backend != "local" or self.docker_image is not None or self.mysql_image is not None or
                    self.laravel_database_engine != "sqlite"):
                raise ValueError("multi-component execution cannot override persisted technical component settings")
            return
        if self.tasks_only:
            raise ValueError("--tasks-only is reserved for multi-component plans")
        technical_profile = TECHNICAL_PROFILES.resolve(self.test_preset)
        if self.test_backend not in technical_profile.backends:
            raise ValueError("unsupported test backend")
        if self.test_preset == "laravel-api" and (self.test_backend != "docker" or not self.docker_image or
                                                   self.laravel_database_engine not in {"sqlite", "mysql"} or
                                                   (self.laravel_database_engine == "mysql" and not self.mysql_image)):
            raise ValueError("laravel-api requires Docker, a Laravel image and an explicit supported database engine")


@dataclass(frozen=True, slots=True)
class ProjectRunResult:
    run_id: str
    status: str
    reason: str
    directory: Path
    completed_tasks: tuple[str, ...]
    workspace: WorkspaceInfo | None


class SharedWorkspaceManager:
    """Expose exactly one existing workspace to each V0.2 task workflow."""

    def __init__(self, workspace: WorkspaceInfo) -> None:
        self._workspace = workspace

    def create(self, project_dir: Path) -> WorkspaceInfo:
        if Path(project_dir).resolve() != self._workspace.original_project_dir:
            raise ValueError("shared workspace received an unexpected project")
        return self._workspace


class ProjectOrchestrator:
    """Run generated tasks sequentially; plans and original repositories stay untouched."""

    def __init__(self, factory: Callable[[SharedWorkspaceManager, Path], Orchestrator], *,
                 plans_dir: Path | str | None = None, project_runs_dir: Path | str | None = None,
                 workspace_manager: WorkspaceManager | None = None, locks_dir: Path | str | None = None,
                 progress: Callable[[str], None] | None = None,
                 final_validation: ProjectFinalValidationDependencies | None = None) -> None:
        self._factory = factory
        self._plans = PlanStore(plans_dir)
        self._runs_dir = Path(project_runs_dir) if project_runs_dir else Path(__file__).resolve().parents[1] / "project-runs"
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._locks_dir = Path(locks_dir) if locks_dir is not None else Path(__file__).resolve().parents[1] / "locks"
        self._progress = progress or (lambda message: None)
        # Stored for the next milestone only: current run/resume semantics are
        # intentionally unchanged and never instantiate or call these objects.
        self._final_validation = final_validation

    @property
    def final_validation(self) -> ProjectFinalValidationDependencies | None:
        """Injected final-validation collaborators, if the caller supplied any."""
        return self._final_validation

    def run(self, config: ProjectRunConfig) -> ProjectRunResult:
        self._announce("projet : démarrage")
        with ProjectLock(self._locks_dir, config.project_dir) as lock:
            return self._run_locked(config, lock)

    def resume(self, run_id: str, *, allow_local_test_execution: bool = False,
               allow_docker_test_execution: bool = False, max_agent_calls: int | None = None,
               max_input_tokens: int | None = None, max_output_tokens: int | None = None) -> ProjectRunResult:
        """Resume only at a fully persisted boundary between project tasks."""
        self._announce(f"projet : reprise demandée ({run_id})")
        directory = (self._runs_dir / run_id).resolve()
        if directory.parent != self._runs_dir.resolve() or not run_id.startswith("project-"):
            raise ValueError("invalid project run identifier")
        saved = _load_json(directory / "config.json")
        project = Path(str(saved.get("project_dir", ""))).expanduser().resolve()
        with ProjectLock(self._locks_dir, project) as lock:
            # The lock closes the race between inspection and action: both the
            # state and effective configuration are read again under the lease.
            state = ProjectStateStore(directory).load()
            saved = _load_json(directory / "config.json")
            return self._resume_locked(directory, state, saved, lock, allow_local_test_execution,
                                       allow_docker_test_execution, max_agent_calls, max_input_tokens, max_output_tokens)

    def status(self, run_id: str) -> dict[str, object]:
        """Read a project run without launching agents, tests, or Git mutations."""
        directory = (self._runs_dir / run_id).resolve()
        if directory.parent != self._runs_dir.resolve() or not run_id.startswith("project-"):
            raise ValueError("invalid project run identifier")
        try:
            state = ProjectStateStore(directory).load()
        except ValueError:
            report = _load_json(directory / "report.json")
            return {"run_id": run_id, "status": report.get("status", "unknown"), "completed": report.get("completed", []),
                    "resume_eligible": False, "resume_reason": "durable project state is unavailable"}
        tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
        completed = state.get("completed") if isinstance(state.get("completed"), list) else []
        checkpoints = [tasks[item].get("checkpoint") for item in completed if isinstance(tasks.get(item), dict)]
        final_data = state.get("final_validation")
        final_running = (state.get("status") == "running" and isinstance(final_data, dict) and
                         final_data.get("enabled") is True)
        eligible = ((state.get("status") in {"budget_exhausted", "timed_out", "interrupted"} or final_running) and
                    state.get("safe_step") == "task_finalized" and state.get("active_task") is None and
                    state.get("active_workflow_id") is None)
        reason = None if eligible else "run is terminal, active, or not at a safe task boundary"
        child_eligible, child_reason = False, None
        reconciliation_eligible, reconciliation_reason = False, None
        if isinstance(state.get("active_workflow_id"), str):
            try:
                saved = _load_json(directory / "config.json")
                if _child_checkpoint_present(self._runs_dir, state["active_workflow_id"]):
                    self._validate_checkpoint_reconciliation(directory, state, saved, _saved_budget_limits(saved))
                    reconciliation_eligible = True
                else:
                    plan = ResumeManager(self._runs_dir / "workflows").inspect(state["active_workflow_id"])
                    if plan.next_step == "checkpoint" or plan.existing_checkpoint:
                        raise ValueError("child checkpoint reconciliation is not available")
                    child_eligible = True
            except ValueError as exc:
                child_reason = reconciliation_reason = str(exc)
        if eligible:
            try:
                saved = _load_json(directory / "config.json")
                project = validate_git_target_project(Path(str(saved.get("project_dir", ""))), require_clean=True)
                task_order, task_paths = _resume_task_paths(state)
                if _sha256(self._plans.open(str(saved["plan_id"])).plan) != state.get("plan_fingerprint"):
                    raise ValueError("project artifact fingerprint changed: plan")
                fingerprints = state.get("task_fingerprints")
                if not isinstance(fingerprints, dict) or any(_sha256(path) != fingerprints.get(str(path)) for path in task_paths.values()):
                    raise ValueError("project artifact fingerprint changed: task document")
                artifacts = state.get("protected_artifacts")
                if not isinstance(artifacts, dict) or _changed_files(artifacts):
                    raise ValueError("project artifact fingerprint changed")
                workspace = _workspace_from_state(state, project)
                if _changed_files(_worktree_artifacts_from_state(state)):
                    raise ValueError("project worktree artifact fingerprint changed")
                verified_completed = _completed_tasks(state, task_order)
                _verify_resume_workspace(state, workspace, verified_completed)
                if state.get("multi_component") is True:
                    self._validate_multicomponent_resume_history(state, verified_completed, workspace)
                context = _load_json(directory / "context.json")
                if _sha256(directory / "context.json") != state.get("context_sha256") or not _context_matches(context, verified_completed):
                    raise ValueError("persistent context is incoherent")
                self._restore_budget(state)
                if state.get("multi_component") is True:
                    config = _resume_config(saved, False, False, None, None, None)
                    self._validate_multicomponent_final_resume_evidence(
                        directory, state, saved, workspace, config, verified_completed, task_order)
                final = state.get("final_validation")
                review = final.get("review") if isinstance(final, dict) else None
                if isinstance(final, dict) and final.get("enabled") is True and isinstance(review, dict) and review.get("phase") == "intent":
                    raise ValueError("global review intent is ambiguous and cannot be resumed")
            except (KeyError, ValueError, OSError) as exc:
                eligible, reason = False, str(exc)
        if state.get("multi_component") is True:
            final = state.get("final_validation")
            if state.get("active_task") is not None or state.get("active_workflow_id") is not None:
                eligible, reason = False, "multi-component resume requires no active child workflow"
            elif not isinstance(final, dict) or final.get("phase") not in {"not_started", "deterministic_succeeded", "budget_exhausted", "review_returned"}:
                eligible, reason = False, "multi-component resume refuses an engaged final validation"
        final = state.get("final_validation")
        final_status = ({"enabled": final.get("enabled"), "phase": final.get("phase"),
                         "review_phase": final.get("review", {}).get("phase") if isinstance(final.get("review"), dict) else None}
                        if isinstance(final, dict) else None)
        return {"run_id": run_id, "status": state.get("status", "unknown"), "completed": completed,
                "active_task": state.get("active_task"), "active_workflow_id": state.get("active_workflow_id"),
                "last_checkpoint": checkpoints[-1] if checkpoints else None, "budget": state.get("budget"),
                "safe_step": state.get("safe_step"), "resume_eligible": eligible, "resume_reason": reason,
                "child_resume_eligible": child_eligible, "child_resume_reason": child_reason,
                "checkpoint_reconciliation_eligible": reconciliation_eligible,
                "checkpoint_reconciliation_reason": reconciliation_reason,
                "final_validation": final_status}

    def _resume_locked(self, directory: Path, state: dict[str, object], saved: dict[str, object], lock: ProjectLock,
                       allow_local: bool, allow_docker: bool, calls: int | None, inputs: int | None,
                       outputs: int | None) -> ProjectRunResult:
        if state.get("run_id") != directory.name:
            raise ValueError("project state identifier does not match its directory")
        final = state.get("final_validation")
        if state.get("multi_component") is True:
            active = state.get("active_workflow_id")
            if (state.get("active_task") is not None or active is not None) and not (
                    isinstance(active, str) and _child_checkpoint_present(self._runs_dir, active)):
                raise ValueError("multi-component resume requires no active child workflow")
            if not isinstance(final, dict) or final.get("phase") not in {"not_started", "deterministic_succeeded", "budget_exhausted", "review_returned"}:
                raise ValueError("multi-component resume refuses an engaged final validation")
        final_recovery = (bool(saved.get("enable_final_validation")) and isinstance(final, dict) and
                          final.get("enabled") is True and state.get("active_task") is None and
                          state.get("active_workflow_id") is None and state.get("safe_step") == "task_finalized")
        if state.get("status") not in ({"budget_exhausted", "timed_out", "interrupted", "running"} if final_recovery
                                        else {"budget_exhausted", "timed_out", "interrupted"}):
            raise ValueError("project run is not resumable")
        active_task = state.get("active_task")
        active_workflow = state.get("active_workflow_id")
        if (active_task is None) != (active_workflow is None):
            raise ValueError("active child workflow identity is incomplete")
        if active_task is None and state.get("safe_step") != "task_finalized":
            raise ValueError("project run is not at a safe task boundary")
        reconciling_checkpoint = (active_task is not None and isinstance(active_workflow, str) and
                                  _child_checkpoint_present(self._runs_dir, active_workflow))
        if active_task is not None and state.get("safe_step") not in {"child_returned", "child_reserved", "checkpoint_verified"}:
            raise ValueError("active child checkpoint reconciliation is not available")
        project = validate_git_target_project(Path(str(saved.get("project_dir", ""))), require_clean=True)
        config = _resume_config(saved, allow_local, allow_docker, calls, inputs, outputs)
        metadata = self._plan_metadata(config.plan_id)
        self._verify_plan_profile(config.plan_id, config.test_preset, metadata.config, tasks_only=config.tasks_only)
        if metadata.multi_component:
            if state.get("components") != [component.as_json() for component in metadata.components]:
                raise ValueError("persisted multi-component configuration is incoherent")
            _verify_operational_components(project, metadata.components)
            component_images, mysql_images = self._validate_authorization(config, metadata)
            stored_mysql = state.get("component_mysql_image_identities")
            normalized_mysql = ({key: tuple(value) for key, value in stored_mysql.items()
                                 if isinstance(key, str) and isinstance(value, list) and len(value) == 2 and
                                 all(isinstance(item, str) for item in value)}
                                if isinstance(stored_mysql, dict) else stored_mysql)
            if (state.get("component_image_identities") != component_images or
                    normalized_mysql != mysql_images):
                raise ValueError("persisted multi-component image configuration is incoherent")
        else:
            self._validate_authorization(config)
        limits = BudgetLimits(config.max_agent_calls, config.max_input_tokens, config.max_output_tokens)
        if reconciling_checkpoint:
            if not isinstance(active_task, str) or not isinstance(active_workflow, str):
                raise ValueError("active child workflow identity is incomplete")
            project, task_order, task_paths, completed, workspace, expected_head, context, artifacts = self._validate_checkpoint_reconciliation(
                directory, state, saved, limits)
            worktree_artifacts = _worktree_artifacts_from_state(state)
            expected_head, budget = self._reconcile_checkpoint(directory, state, active_task, active_workflow,
                task_paths[active_task], completed, workspace, expected_head, context, artifacts, limits)
            active_task = active_workflow = None
        else:
            task_order, task_paths = _resume_task_paths(state)
            if _sha256(self._plans.open(config.plan_id).plan) != state.get("plan_fingerprint"):
                raise ValueError("project artifact fingerprint changed: plan")
            expected_tasks = state.get("task_fingerprints")
            if not isinstance(expected_tasks, dict) or any(_sha256(path) != expected_tasks.get(str(path)) for path in task_paths.values()):
                raise ValueError("project artifact fingerprint changed: task document")
            artifacts = state.get("protected_artifacts")
            if not isinstance(artifacts, dict) or _changed_files(artifacts):
                raise ValueError("project artifact fingerprint changed")
            worktree_artifacts = _worktree_artifacts_from_state(state)
            if _changed_files(worktree_artifacts):
                raise ValueError("project worktree artifact fingerprint changed")
            workspace = _workspace_from_state(state, project)
            completed = _completed_tasks(state, task_order)
            expected_head = _verify_resume_workspace(state, workspace, completed, allow_active_child=active_task is not None)
            if state.get("multi_component") is True:
                self._validate_multicomponent_resume_history(state, completed, workspace)
            context = _load_json(directory / "context.json")
            if _sha256(directory / "context.json") != state.get("context_sha256") or not _context_matches(context, completed):
                raise ValueError("persistent context is incoherent")
            if isinstance(active_task, str) and isinstance(active_workflow, str):
                self._validate_active_child(active_task, active_workflow, state, task_order, task_paths, completed, workspace, expected_head)
            budget = self._restore_budget(state, limits)
        if state.get("multi_component") is True:
            self._validate_multicomponent_final_resume_evidence(
                directory, state, saved, workspace, config, completed, task_order)
        if isinstance(active_workflow, str):
            child_plan = ResumeManager(self._runs_dir / "workflows").inspect(active_workflow)
            if child_plan.config.get("project_parent_lock") is not True or (
                    not (state.get("multi_component") is True and reconciling_checkpoint) and
                    (child_plan.next_step == "checkpoint" or child_plan.existing_checkpoint)):
                raise ValueError("active child checkpoint reconciliation is not available")
        started = time.monotonic() - _duration(state)
        state["status"] = "running"; state["reason"] = None; state["terminal_status"] = None
        history = state.get("resume_history")
        state["resume_history"] = [*history, {"at": datetime.now(UTC).isoformat(), "from": state.get("safe_step"),
                                               "limits": {"max_agent_calls": config.max_agent_calls,
                                                          "max_input_tokens": config.max_input_tokens,
                                                          "max_output_tokens": config.max_output_tokens}}] if isinstance(history, list) else []
        ProjectStateStore(directory).save(state)
        self._write(directory, "config.json", {**asdict(config), "project_dir": str(project)})
        self._save(directory, state, "project_resumed", task=completed[-1] if completed else None)
        try:
            if active_task is not None:
                if not isinstance(active_task, str) or not isinstance(active_workflow, str) or active_task not in task_order[len(completed):]:
                    raise ValueError("active child workflow does not match the first unfinished task")
                task_path = task_paths[active_task]
                child = state["tasks"].get(active_task)
                if not isinstance(child, dict) or child.get("workflow_id") != active_workflow or not isinstance(child.get("reference_head"), str):
                    raise ValueError("active child workflow evidence is incoherent")
                reference_head = child["reference_head"]
                if reference_head != expected_head:
                    raise ValueError("active child workflow has an unexpected reference HEAD")
                protected_tests = child.get("protected_tests")
                if not isinstance(protected_tests, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in protected_tests.items()):
                    raise ValueError("active child protected-test evidence is incoherent")
                remaining_time = config.project_timeout_seconds - (time.monotonic() - started)
                if remaining_time <= 0:
                    raise TimeoutError("project deadline reached before child workflow resume")
                worker = self._factory(SharedWorkspaceManager(workspace), self._runs_dir / "workflows")
                self._announce(f"tâche {active_task} ({len(completed) + 1}/{len(task_order)}) : reprise enfant")
                worker.set_progress(lambda message: self._announce(f"tâche {active_task} : {message}"))
                used = budget.snapshot()
                child_usage = _workflow_usage(self._runs_dir / "workflows" / active_workflow / "report.json")
                result = worker._resume_project_child(active_workflow, parent_lock=lock, shared_context=render_context(context),
                    allow_local_test_execution=config.allow_local_test_execution,
                    allow_docker_test_execution=config.allow_docker_test_execution,
                    max_agent_calls=_child_resume_limit(config.max_agent_calls, used.agent_calls, child_usage.agent_calls),
                    max_input_tokens=_child_resume_limit(config.max_input_tokens, used.input_tokens, child_usage.input_tokens),
                    max_output_tokens=_child_resume_limit(config.max_output_tokens, used.output_tokens, child_usage.output_tokens),
                    run_timeout_seconds=remaining_time)
                checkpoint = result.checkpoint.commit_hash if result.checkpoint else None
                state["tasks"][active_task] = {"status": str(result.status), "document": str(task_path),
                    "workflow_id": active_workflow, "reference_head": reference_head, "checkpoint": checkpoint,
                    "protected_tests": protected_tests, "violations": []}
                state["safe_step"] = "child_returned"; ProjectStateStore(directory).save(state)
                self._record_usage(budget, result.paths.report)
                state["budget"] = asdict(budget.snapshot())
                state["agent_call_references"] = _merge_agent_references(state.get("agent_call_references"), _agent_references(result.paths.report, active_workflow))
                ProjectStateStore(directory).save(state)
                state["tasks"][active_task]["violations"] = _workflow_violations(result.paths.report)
                if changed := _changed_files(artifacts) + _changed_files(worktree_artifacts):
                    return self._artifact_failure(directory, state, active_task, changed, completed, workspace, budget, started)
                if str(result.status) != "succeeded" or not checkpoint:
                    status = str(result.status) if str(result.status) in {"budget_exhausted", "timed_out", "blocked", "interrupted"} else "failed"
                    return self._finish(directory, state, status, result.reason, completed, workspace, budget, started)
                self._verify_checkpoint(workspace, reference_head, checkpoint)
                expected_head = checkpoint; state["expected_head"] = checkpoint; state["safe_step"] = "checkpoint_verified"; ProjectStateStore(directory).save(state)
                add_completed(context, active_task, checkpoint, _load_json(result.paths.report)); save_context(directory, context)
                state["context_sha256"] = _sha256(directory / "context.json"); completed.append(active_task); state["completed"] = completed
                state["active_task"] = None; state["active_workflow_id"] = None; state["safe_step"] = "task_finalized"; ProjectStateStore(directory).save(state)
            for task_id in task_order[len(completed):]:
                task_path = task_paths[task_id]
                self._announce(f"tâche {task_id} ({len(completed) + 1}/{len(task_order)}) : démarrage")
                self._verify_task_boundary(project, workspace, expected_head, state["initial_fingerprint"])
                if reason := self._stop_reason(budget, started, config):
                    return self._finish(directory, state, reason, reason, completed, workspace, budget, started)
                reference_head = git_head(workspace.workspace_dir)
                state["tasks"][task_id] = {"status": "running", "document": str(task_path), "reference_head": reference_head}
                state["active_task"] = task_id; state["safe_step"] = "task_prepared"; ProjectStateStore(directory).save(state)
                roots = (tuple(f"{component.path}/{root}" for component in metadata.components
                               for root in TECHNICAL_PROFILES.resolve(component.test_preset).protected_test_roots)
                         if metadata.multi_component else TECHNICAL_PROFILES.resolve(config.test_preset).protected_test_roots)
                protected_tests = _test_snapshot(workspace.workspace_dir, roots)
                state["tasks"][task_id]["protected_tests"] = protected_tests
                def child_created(workflow_id: str) -> None:
                    state["tasks"][task_id]["workflow_id"] = workflow_id
                    state["active_workflow_id"] = workflow_id; state["safe_step"] = "child_reserved"; ProjectStateStore(directory).save(state)
                scope = self._task_scope(config.plan_id, task_id, metadata) if metadata.multi_component else None
                result = self._run_task(config, project, task_path, workspace, budget, started, protected_tests,
                                        artifacts, worktree_artifacts, lock, render_context(context), child_created, scope,
                                        component_images=(state.get("component_image_identities") if isinstance(state.get("component_image_identities"), dict) else {}),
                                        mysql_images=(state.get("component_mysql_image_identities") if isinstance(state.get("component_mysql_image_identities"), dict) else {}),
                                        validation_registry=tuple(state.get("validation_evidence_registry", [])),
                                        original_project_head=str(state["initial_head"]),
                                        original_project_fingerprint=str(state["initial_fingerprint"]))
                checkpoint = result.checkpoint.commit_hash if result.checkpoint else None
                child_report = _load_json(result.paths.report)
                batches = [item.get("multi_component_batch") for item in child_report.get("steps", [])
                           if isinstance(item, dict) and isinstance(item.get("multi_component_batch"), dict)]
                if metadata.multi_component:
                    additions = _validation_registry_from_batches(batches)
                    for item in additions:
                        item["task_id"] = task_id
                    prior = state.get("validation_evidence_registry", [])
                    if not isinstance(prior, list):
                        raise ValueError("multi-component validation evidence registry is incoherent")
                    seen = {(item.get("run_id"), item.get("report_path")) for item in prior if isinstance(item, dict)}
                    for item in additions:
                        key = (item["run_id"], item["report_path"])
                        if key in seen:
                            raise ValueError("multi-component validation evidence was reused across tasks")
                        seen.add(key); prior.append(item)
                    state["validation_evidence_registry"] = prior
                state["tasks"][task_id] = {"status": str(result.status), "document": str(task_path),
                    "workflow_id": result.paths.run_dir.name, "reference_head": reference_head, "checkpoint": checkpoint,
                    "protected_tests": protected_tests, "violations": [], "validation_batches": batches}
                state["active_workflow_id"] = result.paths.run_dir.name; state["safe_step"] = "child_returned"; ProjectStateStore(directory).save(state)
                self._record_usage(budget, result.paths.report)
                state["budget"] = asdict(budget.snapshot())
                state["agent_call_references"] = _merge_agent_references(state.get("agent_call_references"), _agent_references(result.paths.report, result.paths.run_dir.name))
                ProjectStateStore(directory).save(state)
                self._announce(f"tâche {task_id} : {result.status}, durée {result.duration_seconds:.1f}s, appels cumulés {state['budget']['agent_calls']}")
                state["tasks"][task_id]["violations"] = _workflow_violations(result.paths.report)
                if changed := _changed_files(artifacts) + _changed_files(worktree_artifacts):
                    return self._artifact_failure(directory, state, task_id, changed, completed, workspace, budget, started)
                if str(result.status) != "succeeded" or not checkpoint:
                    status = str(result.status) if str(result.status) in {"budget_exhausted", "timed_out", "blocked", "interrupted"} else "failed"
                    return self._finish(directory, state, status, result.reason, completed, workspace, budget, started)
                self._verify_checkpoint(workspace, reference_head, checkpoint)
                self._announce(f"tâche {task_id} : checkpoint {checkpoint}")
                expected_head = checkpoint; state["expected_head"] = checkpoint; state["safe_step"] = "checkpoint_verified"; ProjectStateStore(directory).save(state)
                add_completed(context, task_id, checkpoint, _load_json(result.paths.report)); save_context(directory, context)
                state["context_sha256"] = _sha256(directory / "context.json"); completed.append(task_id); state["completed"] = completed
                state["active_task"] = None; state["active_workflow_id"] = None; state["safe_step"] = "task_finalized"; ProjectStateStore(directory).save(state)
        except KeyboardInterrupt:
            return self._finish(directory, state, "interrupted", "interrupted by user", completed, workspace, budget, started)
        except TimeoutError as exc:
            return self._finish(directory, state, "timed_out", str(exc), completed, workspace, budget, started)
        except (OSError, ValueError, RuntimeError) as exc:
            return self._finish(directory, state, "failed", str(exc), completed, workspace, budget, started)
        if state.get("multi_component") is True and config.tasks_only:
            return self._finish(directory, state, "tasks_completed",
                                "all multi-component tasks succeeded; global validation not run",
                                completed, workspace, budget, started)
        return self._finish_after_tasks(directory, state, config, lock, completed, workspace, budget, started)

    def _validate_multicomponent_resume_history(self, state: dict[str, object], completed: list[str],
                                                 workspace: WorkspaceInfo) -> None:
        """Reuse deterministic historical evidence checks before a multi-component resume."""
        from .project_validation import ProjectValidator
        child_reports: dict[str, dict[str, object]] = {}
        for task_id in completed:
            task = state.get("tasks", {}).get(task_id) if isinstance(state.get("tasks"), dict) else None
            workflow_id = task.get("workflow_id") if isinstance(task, dict) else None
            if not isinstance(workflow_id, str):
                raise ValueError("historical validation evidence is incoherent")
            child_reports[task_id] = _load_json(self._runs_dir / "workflows" / workflow_id / "report.json")
        ProjectValidator._validate_historical_validation_evidence(
            state, completed, workspace, {task_id: {} for task_id in completed}, child_reports)

    def _validate_multicomponent_final_resume_evidence(self, directory: Path, state: dict[str, object],
                                                        saved: dict[str, object], workspace: WorkspaceInfo,
                                                        config: ProjectRunConfig, completed: list[str],
                                                        task_order: tuple[str, ...]) -> None:
        """Require durable global evidence before reusing a finalization boundary."""
        final = state.get("final_validation")
        if not isinstance(final, dict):
            raise ValueError("final validation state is unavailable")
        review = final.get("review")
        if isinstance(review, dict) and review.get("phase") == "intent":
            raise ValueError("global review intent is ambiguous and cannot be resumed")
        # A budget stop between tasks has no global proof yet.  Once every task
        # is durable, a finalization phase may only be resumed from its proof.
        if len(completed) != len(task_order):
            return
        phase = final.get("phase")
        if phase in {"deterministic_succeeded", "budget_exhausted", "review_returned"}:
            try:
                validation = self._stored_final_validation(directory, state, workspace, config)
            except ValueError as exc:
                raise ValueError("persistent deterministic validation evidence is incoherent") from exc
            if validation is None:
                raise ValueError("persistent deterministic validation evidence is incoherent")
        if phase == "review_returned":
            try:
                review_result = self._stored_global_review(directory, state)
            except ValueError as exc:
                raise ValueError("persistent global review evidence is incoherent") from exc
            if review_result is None:
                raise ValueError("persistent global review evidence is incoherent")

    def _validate_active_child(self, task_id: str, workflow_id: str, state: dict[str, object],
                               task_order: tuple[str, ...], task_paths: dict[str, Path], completed: list[str],
                               workspace: WorkspaceInfo, expected_head: str) -> None:
        if task_order[len(completed):len(completed) + 1] != (task_id,):
            raise ValueError("active child workflow does not match the first unfinished task")
        task = state.get("tasks", {}).get(task_id) if isinstance(state.get("tasks"), dict) else None
        if not isinstance(task, dict) or task.get("workflow_id") != workflow_id or task.get("reference_head") != expected_head:
            raise ValueError("active child workflow evidence is incoherent")
        if Path(str(task.get("document", ""))).resolve() != task_paths[task_id].resolve():
            raise ValueError("active child task document does not match its parent task")
        child_dir = self._runs_dir / "workflows" / workflow_id
        config, child_state = _load_json(child_dir / "config.json"), _load_json(child_dir / "state.json")
        if config.get("project_parent_lock") is not True or Path(str(config.get("workspace_dir", ""))).resolve() != workspace.workspace_dir.resolve():
            raise ValueError("active child worktree does not match its parent")
        if Path(str(config.get("original_project_dir", ""))).resolve() != workspace.original_project_dir.resolve() or Path(str(config.get("task", ""))).resolve() != task_paths[task_id].resolve():
            raise ValueError("active child identity does not match its parent")
        protected = task.get("protected_tests")
        if not isinstance(protected, dict) or child_state.get("protected_files") != protected:
            raise ValueError("active child protected-test evidence is incoherent")
        if child_state.get("protected_artifacts") != _child_protected_artifacts(state):
            raise ValueError("active child protected-artifact evidence is incoherent")

    def _validate_checkpoint_reconciliation(self, directory: Path, state: dict[str, object],
                                            saved: dict[str, object], limits: BudgetLimits) -> tuple[
                                                Path, tuple[str, ...], dict[str, Path], list[str], WorkspaceInfo,
                                                str, dict[str, object], dict[str, str]]:
        """Read-only proof check shared by status and the reconciliation path."""
        project = validate_git_target_project(Path(str(saved.get("project_dir", ""))), require_clean=True)
        task_order, task_paths = _resume_task_paths(state)
        if _sha256(self._plans.open(str(saved.get("plan_id", ""))).plan) != state.get("plan_fingerprint"):
            raise ValueError("project artifact fingerprint changed: plan")
        expected_tasks = state.get("task_fingerprints")
        if not isinstance(expected_tasks, dict) or any(_sha256(path) != expected_tasks.get(str(path)) for path in task_paths.values()):
            raise ValueError("project artifact fingerprint changed: task document")
        artifacts = state.get("protected_artifacts")
        if not isinstance(artifacts, dict) or _changed_files(artifacts):
            raise ValueError("project artifact fingerprint changed")
        if _changed_files(_worktree_artifacts_from_state(state)):
            raise ValueError("project worktree artifact fingerprint changed")
        workspace = _workspace_from_state(state, project)
        completed = _completed_tasks(state, task_order)
        expected_head = _verify_resume_workspace(state, workspace, completed, allow_active_child=True)
        task_id, workflow_id = state.get("active_task"), state.get("active_workflow_id")
        if not isinstance(task_id, str) or not isinstance(workflow_id, str):
            raise ValueError("active child workflow identity is incomplete")
        self._validate_active_child(task_id, workflow_id, state, task_order, task_paths, completed, workspace, expected_head)
        report = _load_json(self._runs_dir / "workflows" / workflow_id / "report.json")
        checkpoint = self._validate_checkpoint_evidence(report, workspace, expected_head)
        if state.get("multi_component") is True:
            from .project_validation import ProjectValidator
            batches = [item.get("multi_component_batch") for item in report.get("steps", [])
                       if isinstance(item, dict) and isinstance(item.get("multi_component_batch"), dict)]
            self._validate_reconciliation_last_batch(saved, state, task_id, batches, workspace, report)
            additions = _validation_registry_from_batches(batches)
            checked = copy.deepcopy(state)
            checked_task = checked["tasks"].get(task_id)
            if not isinstance(checked_task, dict) or not batches:
                raise ValueError("active child validation evidence is incoherent")
            checked_task["validation_batches"] = batches
            checked_task["status"] = "succeeded"
            checked_task["checkpoint"] = checkpoint
            registry = checked.get("validation_evidence_registry")
            if not isinstance(registry, list):
                raise ValueError("multi-component validation evidence registry is incoherent")
            existing = {(item.get("run_id"), item.get("report_path")): item for item in registry if isinstance(item, dict)}
            for item in additions:
                item["task_id"] = task_id
                key = (item["run_id"], item["report_path"])
                prior = existing.get(key)
                if prior is None:
                    registry.append(item); existing[key] = item
                elif prior != item:
                    raise ValueError("active child validation evidence is incoherent")
            child_reports = {identifier: _load_json(self._runs_dir / "workflows" /
                             str(checked["tasks"][identifier]["workflow_id"]) / "report.json")
                             for identifier in [*completed, task_id]}
            ProjectValidator._validate_historical_validation_evidence(
                checked, [*completed, task_id], workspace,
                {identifier: {} for identifier in [*completed, task_id]}, child_reports)
        context = _load_json(directory / "context.json")
        self._validate_reconciliation_context(context, _sha256(directory / "context.json"), state.get("context_sha256"),
                                              completed, task_id, checkpoint, report)
        self._validate_reconciliation_budget(state, limits)
        return project, task_order, task_paths, completed, workspace, expected_head, context, artifacts

    def _validate_reconciliation_last_batch(self, saved: dict[str, object], state: dict[str, object], task_id: str,
                                            batches: list[object], workspace: WorkspaceInfo,
                                            report: dict[str, object]) -> None:
        """Check only the checkpoint-approved iteration, never stale corrections."""
        metadata = self._plan_metadata(str(saved.get("plan_id", "")))
        scope = self._task_scope(str(saved.get("plan_id", "")), task_id, metadata)
        batch = batches[-1] if batches else None
        checkpoint = report.get("checkpoint") if isinstance(report.get("checkpoint"), dict) else {}
        approved = checkpoint.get("approved_fingerprint") if isinstance(checkpoint, dict) else None
        expected = tuple(item.identifier for item in scope.validations)
        if (not isinstance(batch, dict) or batch.get("task_id") != task_id or
                batch.get("expected_components") != list(expected) or batch.get("status") != "passed" or
                batch.get("unexecuted") not in ([], ()) or batch.get("worktree_fingerprint") != approved or
                not isinstance(batch.get("results"), list) or len(batch["results"]) != len(expected)):
            raise ValueError("active child validation evidence is incoherent")
        images = state.get("component_image_identities") if isinstance(state.get("component_image_identities"), dict) else {}
        mysql = state.get("component_mysql_image_identities") if isinstance(state.get("component_mysql_image_identities"), dict) else {}
        for identifier, component, evidence in zip(expected, scope.validations, batch["results"]):
            report_data = evidence.get("report") if isinstance(evidence, dict) else None
            target = workspace.workspace_dir / component.path
            if (not isinstance(evidence, dict) or evidence.get("component_id") != identifier or
                    evidence.get("path") != component.path or evidence.get("component_fingerprint") != project_fingerprint(target) or
                    not isinstance(report_data, dict) or report_data.get("status") != "passed" or
                    report_data.get("technical_profile") != component.test_preset or
                    report_data.get("backend") != component.test_backend or
                    not evidence_has_effective_validation(report_data, expected_profile=component.test_preset)):
                raise ValueError("active child validation evidence is incoherent")
            if component.test_backend == "docker" and report_data.get("image_identity") != images.get(identifier):
                raise ValueError("active child Docker validation identity is incoherent")
            if component.laravel_database_engine == "mysql":
                expected_mysql = mysql.get(identifier)
                if (not isinstance(expected_mysql, (list, tuple)) or len(expected_mysql) != 2 or
                        report_data.get("mysql_image_identity") != expected_mysql[0] or
                        report_data.get("image_identity") != expected_mysql[1]):
                    raise ValueError("active child MySQL validation identity is incoherent")

    def _validate_checkpoint_evidence(self, report: dict[str, object], workspace: WorkspaceInfo,
                                      parent_head: str) -> str:
        checkpoint = report.get("checkpoint")
        commit = checkpoint.get("commit_hash") if isinstance(checkpoint, dict) else None
        if report.get("status") != "succeeded" or not isinstance(checkpoint, dict) or checkpoint.get("status") != "created" or not isinstance(commit, str):
            raise ValueError("child checkpoint is not approved")
        if checkpoint.get("parent_commit") != parent_head or checkpoint.get("branch") != workspace.workspace_branch:
            raise ValueError("child checkpoint parent or branch is incoherent")
        if report.get("last_reviewer_verdict") != "approved" or report.get("last_test_status") != "passed":
            raise ValueError("child checkpoint lacks approved review or passing tests")
        if report.get("protected_files_modified"):
            raise ValueError("child checkpoint modified protected files")
        approved = checkpoint.get("approved_fingerprint")
        if report.get("final_head") != commit or report.get("final_fingerprint") != approved or not isinstance(approved, str):
            raise ValueError("child checkpoint proof does not match approved content")
        self._verify_checkpoint(workspace, parent_head, commit)
        if project_fingerprint(workspace.workspace_dir) != approved:
            raise ValueError("child checkpoint worktree fingerprint does not match approved content")
        return commit

    @staticmethod
    def _validate_reconciliation_context(context: dict[str, object], current_sha: str, saved_sha: object, completed: list[str],
                                         task_id: str, checkpoint: str, report: dict[str, object]) -> bool:
        """Return whether the on-disk context already has the exact new task."""
        if not isinstance(saved_sha, str):
            raise ValueError("persistent context is incoherent")
        items = context.get("completed_tasks")
        if not isinstance(items, list):
            raise ValueError("persistent context is incoherent")
        ids = [item.get("id") for item in items if isinstance(item, dict)]
        if ids == completed:
            if current_sha != saved_sha:
                raise ValueError("persistent context is incoherent")
            return False
        if ids != [*completed, task_id] or len(items) != len(ids):
            raise ValueError("persistent context is incoherent")
        base = copy.deepcopy(context)
        base_items = base.get("completed_tasks")
        if not isinstance(base_items, list):
            raise ValueError("persistent context is incoherent")
        base_items.pop()
        if _json_sha256(base) != saved_sha:
            raise ValueError("persistent context is incoherent")
        expected = copy.deepcopy(base)
        add_completed(expected, task_id, checkpoint, report)
        if expected != context:
            raise ValueError("persistent context is incoherent")
        return True

    def _validate_reconciliation_budget(self, state: dict[str, object], limits: BudgetLimits) -> None:
        """Allow an absent active-child usage, never an inconsistent historic one."""
        references = state.get("agent_call_references")
        active_task = state.get("active_task")
        tasks = state.get("tasks")
        if not isinstance(references, list) or not isinstance(active_task, str) or not isinstance(tasks, dict):
            raise ValueError("project usage references are incoherent")
        active = tasks.get(active_task)
        if not isinstance(active, dict) or not isinstance(active.get("workflow_id"), str):
            raise ValueError("active workflow usage evidence is incoherent")
        active_rows = _agent_references(self._runs_dir / "workflows" / active["workflow_id"] / "report.json", active["workflow_id"])
        active_keys = {row["key"] for row in active_rows}
        reference_keys = {row.get("key") for row in references if isinstance(row, dict)}
        selected = reference_keys & active_keys
        if selected and selected != active_keys:
            raise ValueError("active workflow usage evidence is incomplete")
        for row in references:
            if not isinstance(row, dict) or not isinstance(row.get("key"), str):
                raise ValueError("project usage references are incoherent")
        budget = BudgetManager(limits)
        for row in references:
            if not isinstance(row.get("agent_run"), str) or not isinstance(row.get("stage"), str) or not isinstance(row.get("usage"), dict):
                raise ValueError("project usage references are incoherent")
            budget.record(row["agent_run"], row["stage"], row["usage"])
        if state.get("budget") != asdict(budget.snapshot()):
            raise ValueError("project budget evidence is incoherent")
        historic = copy.deepcopy(state)
        historic["active_task"] = None
        historic["agent_call_references"] = [row for row in references if row["key"] not in active_keys]
        historic_budget = BudgetManager(limits)
        for row in historic["agent_call_references"]:
            historic_budget.record(row["agent_run"], row["stage"], row["usage"])
        historic["budget"] = asdict(historic_budget.snapshot())
        self._restore_budget(historic, limits)

    def _reconcile_checkpoint(self, directory: Path, state: dict[str, object], task_id: str, workflow_id: str,
                              task_path: Path, completed: list[str], workspace: WorkspaceInfo,
                              parent_head: str, context: dict[str, object], artifacts: dict[str, str],
                              limits: BudgetLimits) -> tuple[str, BudgetManager]:
        """Finalize a child checkpoint proven by durable child evidence, exactly once."""
        report_path = self._runs_dir / "workflows" / workflow_id / "report.json"
        report = _load_json(report_path)
        task = state["tasks"].get(task_id) if isinstance(state.get("tasks"), dict) else None
        if not isinstance(task, dict):
            raise ValueError("child checkpoint evidence is unavailable")
        commit = self._validate_checkpoint_evidence(report, workspace, parent_head)
        if _changed_files(artifacts):
            raise ValueError("project artifact fingerprint changed during child checkpoint")
        context_extended = self._validate_reconciliation_context(context, _sha256(directory / "context.json"),
                                                                 state.get("context_sha256"), completed, task_id, commit, report)
        self._validate_reconciliation_budget(state, limits)
        task["status"] = "succeeded"; task["checkpoint"] = commit
        if state.get("multi_component") is True:
            batches = [item.get("multi_component_batch") for item in report.get("steps", [])
                       if isinstance(item, dict) and isinstance(item.get("multi_component_batch"), dict)]
            additions = _validation_registry_from_batches(batches)
            registry = state.get("validation_evidence_registry")
            if not isinstance(registry, list):
                raise ValueError("multi-component validation evidence registry is incoherent")
            seen = {(item.get("run_id"), item.get("report_path")) for item in registry if isinstance(item, dict)}
            for item in additions:
                item["task_id"] = task_id
                key = (item["run_id"], item["report_path"])
                if key in seen:
                    previous = next((row for row in registry if isinstance(row, dict) and
                                     (row.get("run_id"), row.get("report_path")) == key), None)
                    if previous != item:
                        raise ValueError("multi-component validation evidence was reused across tasks")
                    continue
                seen.add(key); registry.append(item)
            task["validation_batches"] = batches
        state["agent_call_references"] = _merge_agent_references(state.get("agent_call_references"), _agent_references(report_path, workflow_id))
        budget = self._restore_budget(state, limits, reconcile=True)
        state["budget"] = asdict(budget.snapshot())
        state["expected_head"] = commit; state["safe_step"] = "checkpoint_verified"; ProjectStateStore(directory).save(state)
        items = context.get("completed_tasks")
        ids = [item.get("id") for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        if context_extended:
            matched = next((item for item in items if isinstance(item, dict) and item.get("id") == task_id), None)
            if not isinstance(matched, dict) or matched.get("checkpoint") != commit:
                raise ValueError("persistent context conflicts with child checkpoint")
        else:
            add_completed(context, task_id, commit, report)
        save_context(directory, context)
        state["context_sha256"] = _sha256(directory / "context.json")
        if task_id not in completed:
            completed.append(task_id)
        state["completed"] = completed; state["active_task"] = None; state["active_workflow_id"] = None; state["safe_step"] = "task_finalized"
        ProjectStateStore(directory).save(state)
        self._save(directory, state, "child_checkpoint_reconciled", task=task_id, checkpoint=commit)
        return commit, budget

    def _restore_budget(self, state: dict[str, object], limits: BudgetLimits | None = None, *, reconcile: bool = False) -> BudgetManager:
        references = state.get("agent_call_references")
        if not isinstance(references, list):
            raise ValueError("project usage references are unavailable")
        completed = state.get("completed")
        tasks = state.get("tasks")
        if not isinstance(completed, list) or not isinstance(tasks, dict):
            raise ValueError("project usage references are incoherent")
        expected: dict[str, tuple[str, str, dict[str, object]]] = {}
        workflow_tasks = list(completed)
        active_task = state.get("active_task")
        if active_task is not None:
            if not isinstance(active_task, str) or active_task in workflow_tasks:
                raise ValueError("active workflow usage evidence is incoherent")
            workflow_tasks.append(active_task)
        for task_id in workflow_tasks:
            item = tasks.get(task_id)
            if not isinstance(task_id, str) or not isinstance(item, dict) or not isinstance(item.get("workflow_id"), str):
                raise ValueError("completed workflow usage evidence is unavailable")
            workflow_id = item["workflow_id"]
            report = _load_json(self._runs_dir / "workflows" / workflow_id / "report.json")
            steps = report.get("steps")
            if not isinstance(steps, list):
                raise ValueError("completed workflow usage evidence is incoherent")
            for step in steps:
                if not isinstance(step, dict) or step.get("stage") not in {"implementation", "correction", "review"}:
                    continue
                if not isinstance(step.get("logs"), str) or not isinstance(step.get("usage"), dict):
                    raise ValueError("completed workflow usage evidence is incoherent")
                key = f"{workflow_id}:{step['logs']}"
                if key in expected:
                    raise ValueError("completed workflow usage evidence is duplicated")
                expected[key] = (workflow_id, str(step["stage"]), step["usage"])
        final = state.get("final_validation")
        review = final.get("review") if isinstance(final, dict) else None
        if isinstance(review, dict) and isinstance(review.get("agent_reference"), dict):
            path = review.get("path")
            if not isinstance(path, str):
                raise ValueError("global review usage evidence is incoherent")
            global_reference = _global_review_reference(Path(path), str(state.get("run_id", "")))
            if global_reference is None:
                raise ValueError("global review usage evidence is incoherent")
            key = global_reference["key"]
            if key in expected:
                raise ValueError("global review usage evidence is duplicated")
            expected[str(key)] = (str(global_reference["workflow_id"]), str(global_reference["stage"]),
                                  global_reference["usage"])
        budget = BudgetManager(limits or BudgetLimits())
        seen: set[str] = set()
        for reference in references:
            if not isinstance(reference, dict) or not isinstance(reference.get("key"), str) or not isinstance(reference.get("agent_run"), str) or not isinstance(reference.get("workflow_id"), str) or not isinstance(reference.get("stage"), str) or not isinstance(reference.get("usage"), dict):
                raise ValueError("project usage references are incoherent")
            if reference["key"] in seen:
                raise ValueError("project usage references are duplicated")
            expected_row = expected.get(reference["key"])
            if expected_row != (reference["workflow_id"], reference["stage"], reference["usage"]):
                raise ValueError("project usage references do not match child reports")
            # Runtime reporting deduplicates by the child-reported log path;
            # restore with that same identity so resumed reports cannot count an
            # already persisted Developer intervention twice.
            budget.record(reference["agent_run"], reference["stage"], reference["usage"])
            seen.add(reference["key"])
        if seen != set(expected):
            raise ValueError("project usage references are incomplete")
        if not reconcile and state.get("budget") != asdict(budget.snapshot()):
            raise ValueError("project budget evidence is incoherent")
        return budget

    def _run_locked(self, config: ProjectRunConfig, lock: ProjectLock) -> ProjectRunResult:
        # Preserve the legacy fail-fast authorization contract.  V2 needs its
        # persisted component table before authorizations can be evaluated.
        if config.test_preset != "multi-component":
            self._validate_authorization(config)
        project = validate_git_target_project(config.project_dir, require_clean=True)
        metadata = self._plan_metadata(config.plan_id)
        self._verify_plan_profile(config.plan_id, config.test_preset, metadata.config, tasks_only=config.tasks_only)
        if metadata.multi_component:
            _verify_operational_components(project, metadata.components)
            component_images, mysql_images = self._validate_authorization(config, metadata)
        else:
            component_images, mysql_images = {}, {}
        generated = TaskGenerator(plans_dir=self._plans.root).generate(config.plan_id)
        self._verify_plan_target(config.plan_id, project, config.test_preset, tasks_only=config.tasks_only)
        protected_artifacts = self._project_artifacts(config.plan_id, project, generated)
        directory, state = self._create_run(config, project, generated, protected_artifacts)
        if metadata.multi_component:
            state["components"] = [component.as_json() for component in metadata.components]
            state["components_fingerprint"] = metadata.config.get("components_fingerprint")
            state["component_image_identities"] = component_images
            state["component_mysql_image_identities"] = mysql_images
            state["validation_evidence_registry"] = []
            state["task_attributions"] = {
                task.id: {"scope_kind": task.scope_kind, "component_ids": list(task.component_ids)}
                for task in plan_from_json(_load_json(self._plans.open(config.plan_id).plan)).tasks
            }
        project_state = ProjectStateStore(directory)
        state["plan_fingerprint"] = hashlib.sha256(self._plans.open(config.plan_id).plan.read_bytes()).hexdigest()
        state["task_fingerprints"] = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in generated.task_paths}
        state["expected_head"] = state["initial_head"]
        state["active_task"] = None; state["active_workflow_id"] = None; state["safe_step"] = "initialized"; state["resume_history"] = []
        project_state.save(state)
        context = initial_context(config.plan_id, project, str(state["run_id"]), _load_json(self._plans.open(config.plan_id).plan))
        save_context(directory, context)
        state["context_sha256"] = hashlib.sha256((directory / "context.json").read_bytes()).hexdigest()
        project_state.save(state)
        budget = BudgetManager(BudgetLimits(config.max_agent_calls, config.max_input_tokens, config.max_output_tokens))
        started = time.monotonic()
        completed: list[str] = []
        workspace: WorkspaceInfo | None = None
        expected_workspace_head: str | None = None
        try:
            workspace = self._workspace_manager.create(project, workspace_id=str(state["run_id"]))
            expected_workspace_head = workspace.base_commit
            if metadata.multi_component:
                _verify_operational_components(workspace.workspace_dir, metadata.components)
            state["workspace"] = _workspace_json(workspace)
            worktree_artifacts = self._worktree_artifact_snapshot(
                config.plan_id, project, workspace, protected_artifacts)
            state["worktree_protected_artifacts"] = worktree_artifacts
            state["safe_step"] = "workspace_created"; project_state.save(state)
            self._save(directory, state, "workspace_created")
            for task_id, task_path in zip(generated.task_order, generated.task_paths):
                self._announce(f"tâche {task_id} ({len(completed) + 1}/{len(generated.task_order)}) : démarrage")
                self._verify_task_boundary(project, workspace, expected_workspace_head, state["initial_fingerprint"])
                if changed := _changed_files(protected_artifacts) + _changed_files(worktree_artifacts):
                    return self._artifact_failure(directory, state, task_id, changed, completed, workspace, budget, started)
                if reason := self._stop_reason(budget, started, config):
                    return self._finish(directory, state, reason, reason, completed, workspace, budget, started)
                reference_head = git_head(workspace.workspace_dir)
                state["tasks"][task_id] = {"status": "running", "document": str(task_path), "reference_head": reference_head}
                state["active_task"] = task_id; state["safe_step"] = "task_prepared"; project_state.save(state)
                self._save(directory, state, "task_started", task=task_id)
                if metadata.multi_component:
                    roots = tuple(f"{component.path}/{root}" for component in metadata.components
                                  for root in TECHNICAL_PROFILES.resolve(component.test_preset).protected_test_roots)
                    protected_tests = _test_snapshot(workspace.workspace_dir, roots)
                else:
                    protected_tests = _test_snapshot(workspace.workspace_dir,
                                                     TECHNICAL_PROFILES.resolve(config.test_preset).protected_test_roots)
                state["tasks"][task_id]["protected_tests"] = protected_tests
                self._save(directory, state, "task_protection_snapshot", task=task_id,
                           protected_tests=sorted(protected_tests))
                def child_created(workflow_id: str) -> None:
                    state["tasks"][task_id]["workflow_id"] = workflow_id
                    state["active_workflow_id"] = workflow_id
                    state["safe_step"] = "child_reserved"
                    project_state.save(state)
                scope = self._task_scope(config.plan_id, task_id, metadata) if metadata.multi_component else None
                result = self._run_task(config, project, task_path, workspace, budget, started,
                                        protected_tests, protected_artifacts, worktree_artifacts, lock,
                                        render_context(context), child_created, scope,
                                        component_images=component_images,
                                        mysql_images=mysql_images,
                                        validation_registry=tuple(state.get("validation_evidence_registry", [])),
                                        original_project_head=str(state["initial_head"]),
                                        original_project_fingerprint=str(state["initial_fingerprint"]))
                checkpoint = result.checkpoint.commit_hash if result.checkpoint else None
                child_report = _load_json(result.paths.report)
                batches = [item.get("multi_component_batch") for item in child_report.get("steps", [])
                           if isinstance(item, dict) and isinstance(item.get("multi_component_batch"), dict)]
                if metadata.multi_component:
                    additions = _validation_registry_from_batches(batches)
                    for item in additions:
                        item["task_id"] = task_id
                    prior = state.get("validation_evidence_registry", [])
                    if not isinstance(prior, list):
                        raise ValueError("multi-component validation evidence registry is incoherent")
                    seen = {(item.get("run_id"), item.get("report_path")) for item in prior if isinstance(item, dict)}
                    for item in additions:
                        key = (item["run_id"], item["report_path"])
                        if key in seen:
                            raise ValueError("multi-component validation evidence was reused across tasks")
                        seen.add(key)
                        prior.append(item)
                    state["validation_evidence_registry"] = prior
                state["tasks"][task_id] = {"status": str(result.status), "document": str(task_path),
                    "workflow_id": result.paths.run_dir.name, "reference_head": reference_head, "checkpoint": checkpoint,
                    "protected_tests": protected_tests, "violations": [],
                    "validation_batches": batches}
                state["active_workflow_id"] = result.paths.run_dir.name; state["safe_step"] = "child_returned"; project_state.save(state)
                self._save(directory, state, "workflow_identified", task=task_id, workflow_id=result.paths.run_dir.name)
                self._record_usage(budget, result.paths.report)
                state["budget"] = asdict(budget.snapshot())
                state["agent_call_references"] = _merge_agent_references(
                    state.get("agent_call_references"),
                    _agent_references(result.paths.report, result.paths.run_dir.name))
                # Usage and its durable identities are evidence from an already
                # returned child; preserve it before later integrity checks.
                project_state.save(state)
                self._save(directory, state, "task_usage_recorded", task=task_id, budget=state["budget"])
                self._announce(f"tâche {task_id} : {result.status}, durée {result.duration_seconds:.1f}s, appels cumulés {state['budget']['agent_calls']}")
                state["tasks"][task_id]["violations"] = _workflow_violations(result.paths.report)
                if changed := _changed_files(protected_artifacts) + _changed_files(worktree_artifacts):
                    return self._artifact_failure(directory, state, task_id, changed, completed, workspace, budget, started)
                if str(result.status) != "succeeded" or not checkpoint:
                    status = str(result.status) if str(result.status) in {"budget_exhausted", "timed_out", "blocked", "interrupted"} else "failed"
                    return self._finish(directory, state, status, result.reason, completed, workspace, budget, started)
                self._verify_checkpoint(workspace, reference_head, checkpoint)
                self._announce(f"tâche {task_id} : checkpoint {checkpoint}")
                expected_workspace_head = checkpoint
                state["expected_head"] = checkpoint; state["safe_step"] = "checkpoint_verified"; project_state.save(state)
                add_completed(context, task_id, checkpoint, _load_json(result.paths.report))
                save_context(directory, context)
                state["context_sha256"] = hashlib.sha256((directory / "context.json").read_bytes()).hexdigest(); project_state.save(state)
                completed.append(task_id)
                state["completed"] = completed
                state["active_task"] = None; state["active_workflow_id"] = None; state["safe_step"] = "task_finalized"; project_state.save(state)
                self._save(directory, state, "task_finished", task=task_id, checkpoint=checkpoint)
        except KeyboardInterrupt:
            return self._finish(directory, state, "interrupted", "interrupted by user", completed, workspace, budget, started)
        except TimeoutError as exc:
            return self._finish(directory, state, "timed_out", str(exc), completed, workspace, budget, started)
        except (OSError, ValueError, RuntimeError) as exc:
            return self._finish(directory, state, "failed", str(exc), completed, workspace, budget, started)
        if metadata.multi_component and config.tasks_only:
            return self._finish(directory, state, "tasks_completed", "all multi-component tasks succeeded; global validation not run",
                                completed, workspace, budget, started)
        return self._finish_after_tasks(directory, state, config, lock, completed, workspace, budget, started)

    def _finish_after_tasks(self, directory: Path, state: dict[str, object], config: ProjectRunConfig,
                            lock: ProjectLock, completed: list[str], workspace: WorkspaceInfo | None,
                            budget: BudgetManager, started: float) -> ProjectRunResult:
        """Optionally prove the completed project before its terminal success.

        The feature is opt-in until final-validation budgets, persistence and
        resume semantics are introduced.  It intentionally never starts a
        correction workflow.
        """
        persisted_final = state.get("final_validation")
        if ((config.enable_final_validation and (not isinstance(persisted_final, dict) or persisted_final.get("enabled") is not True)) or
                (not config.enable_final_validation and isinstance(persisted_final, dict) and persisted_final.get("enabled") is not False)):
            return self._finish(directory, state, "failed", "final validation configuration is incoherent", completed, workspace, budget, started)
        if not config.enable_final_validation:
            return self._finish(directory, state, "succeeded", "all tasks succeeded", completed, workspace, budget, started)
        if self._final_validation is None:
            return self._finish(directory, state, "failed", "final validation dependencies are unavailable", completed, workspace, budget, started)
        final = state.get("final_validation")
        if not isinstance(final, dict) or final.get("enabled") is not True:
            return self._finish(directory, state, "failed", "final validation state is unavailable", completed, workspace, budget, started)
        store = ProjectStateStore(directory)
        if isinstance(final.get("review"), dict) and final["review"].get("phase") == "intent":
            raise ValueError("global review intent is ambiguous and cannot be resumed")
        remaining_time = config.project_timeout_seconds - (time.monotonic() - started)
        if remaining_time <= 0:
            final.update({"phase": "timed_out", "reason": "project deadline reached before global validation"})
            store.save(state); self._save(directory, state, "global_validation_stopped", reason=final["reason"])
            return self._finish(directory, state, "timed_out", str(final["reason"]), completed, workspace, budget, started)
        validation = self._stored_final_validation(directory, state, workspace, config)
        if validation is None:
            final.update({"phase": "deterministic_started", "started_at": datetime.now(UTC).isoformat()})
            store.save(state); self._save(directory, state, "global_validation_started")
            self._announce("validation globale : démarrage")
            validation_started = time.monotonic()
            validation = self._final_validation.validator.validate_locked(
                str(state["run_id"]), lock,
                allow_local_test_execution=config.allow_local_test_execution,
                allow_docker_test_execution=config.allow_docker_test_execution,
                test_timeout_seconds=min(config.test_timeout_seconds, remaining_time))
            validation_duration = time.monotonic() - validation_started
            # The deterministic validator owns the durable validation registry.
            # Reload its state before recording the parent lifecycle phase so a
            # stale in-memory parent cannot discard newly received global proof.
            latest = store.load()
            state.clear(); state.update(latest)
            final = state.get("final_validation")
            if not isinstance(final, dict):
                return self._finish(directory, state, "failed", "final validation state is unavailable",
                                    completed, workspace, budget, started)
            final["deterministic"] = _final_evidence(validation.report_path, validation.status, validation.reason,
                                                       validation_duration)
            if validation.status != "succeeded":
                final["phase"] = "deterministic_failed"; store.save(state)
                self._save(directory, state, "global_validation_finished", status=validation.status)
                return self._finish(directory, state, "failed", f"global validation {validation.status}: {validation.reason}",
                                    completed, workspace, budget, started)
            final["phase"] = "deterministic_succeeded"; store.save(state)
            self._save(directory, state, "global_validation_finished", status=validation.status,
                       duration_seconds=validation_duration)
        else:
            self._announce("validation globale : preuve réutilisée")
        self._announce("validation globale : succeeded")
        remaining_time = config.project_timeout_seconds - (time.monotonic() - started)
        if remaining_time <= 0:
            final.update({"phase": "timed_out", "reason": "project deadline reached before global review"})
            store.save(state); self._save(directory, state, "global_review_stopped", reason=final["reason"])
            return self._finish(directory, state, "timed_out", str(final["reason"]), completed, workspace, budget, started)
        reconciled = self._stored_global_review(directory, state)
        if reconciled is not None:
            review = reconciled
            if review.status != "approved":
                return self._finish(directory, state, "failed", f"global review {review.status}: {review.reason}",
                                    completed, workspace, budget, started)
            if config.project_timeout_seconds - (time.monotonic() - started) <= 0:
                return self._finish(directory, state, "timed_out", "project deadline reached after global review",
                                    completed, workspace, budget, started)
            final["phase"] = "approved"; final["verdict"] = review.status; store.save(state)
            self._save(directory, state, "global_review_reconciled", verdict=review.status)
            return self._finish(directory, state, "succeeded", "all tasks and final validation succeeded", completed,
                                workspace, budget, started)
        stop_reason = budget.allowed()
        if stop_reason is not None:
            final.update({"phase": "budget_exhausted", "reason": stop_reason})
            state["budget"] = asdict(budget.snapshot()); store.save(state)
            self._save(directory, state, "global_review_stopped", reason=stop_reason, budget=state["budget"])
            return self._finish(directory, state, "budget_exhausted", f"global review budget exhausted: {stop_reason}",
                                completed, workspace, budget, started)
        final["review"] = {"phase": "intent", "at": datetime.now(UTC).isoformat(),
                           "timeout_seconds": min(config.agent_timeout_seconds, remaining_time)}
        final["phase"] = "review_intent_persisted"; store.save(state)
        self._save(directory, state, "global_review_intent", timeout_seconds=final["review"]["timeout_seconds"])
        self._announce("revue globale : démarrage")
        review_started = time.monotonic()
        review = self._final_validation.reviewer.review_locked(
            str(state["run_id"]), lock,
            allow_local_test_execution=config.allow_local_test_execution,
            allow_docker_test_execution=config.allow_docker_test_execution,
            timeout_seconds=min(config.agent_timeout_seconds, remaining_time), deterministic_validation=validation)
        review_duration = time.monotonic() - review_started
        reference = _global_review_reference(review.report_path, str(state["run_id"]))
        if reference is not None:
            budget.record(str(reference["agent_run"]), str(reference["stage"]), reference["usage"])
            state["agent_call_references"] = _merge_agent_references(state.get("agent_call_references"), [reference])
        state["budget"] = asdict(budget.snapshot())
        final["review"].update(_final_evidence(review.report_path, review.status, review.reason, review_duration))
        if reference is not None:
            final["review"]["agent_reference"] = reference
        final["review"]["phase"] = "returned"
        final["phase"] = "review_returned"; store.save(state)
        self._save(directory, state, "global_review_returned", status=review.status,
                   duration_seconds=review_duration, budget=state["budget"])
        self._announce(f"revue globale : {review.status}, durée {review_duration:.1f}s, appels cumulés {state['budget']['agent_calls']}")
        if reference is not None and reference.get("evidence_invalid") is True:
            final["phase"] = "review_usage_invalid"; store.save(state)
            return self._finish(directory, state, "failed", "global review usage evidence is incoherent",
                                completed, workspace, budget, started)
        if review.status == "approved" and (reference is None or reference.get("evidence_invalid") is True):
            final["phase"] = "review_evidence_missing"; store.save(state)
            return self._finish(directory, state, "failed", "global review approval lacks persisted agent evidence",
                                completed, workspace, budget, started)
        if review.status != "approved":
            final["phase"] = "review_failed"; store.save(state)
            return self._finish(directory, state, "failed", f"global review {review.status}: {review.reason}",
                                completed, workspace, budget, started)
        final["phase"] = "approved"; final["verdict"] = review.status; store.save(state)
        self._save(directory, state, "global_review_finished", verdict=review.status)
        if config.project_timeout_seconds - (time.monotonic() - started) <= 0:
            return self._finish(directory, state, "timed_out", "project deadline reached after global review",
                                completed, workspace, budget, started)
        self._announce("revue globale : approved")
        return self._finish(directory, state, "succeeded", "all tasks and final validation succeeded", completed,
                            workspace, budget, started)

    def _stored_final_validation(self, directory: Path, state: dict[str, object], workspace: WorkspaceInfo | None,
                                 config: ProjectRunConfig):
        """Return verified deterministic evidence, or None when it does not exist."""
        final = state.get("final_validation")
        evidence = final.get("deterministic") if isinstance(final, dict) else None
        if evidence is None:
            return None
        if not isinstance(evidence, dict) or evidence.get("status") != "succeeded" or workspace is None:
            raise ValueError("persistent deterministic validation evidence is incoherent")
        path = Path(str(evidence.get("path", ""))).resolve()
        expected_path = (directory / "global-validation.json").resolve()
        if path != expected_path or evidence.get("sha256") != _sha256(path):
            raise ValueError("persistent deterministic validation evidence changed")
        report = _load_json(path)
        checks = report.get("checks")
        tests = report.get("global_tests")
        multi_tests = (isinstance(tests, dict) and tests.get("kind") == "devloop-multi-component-validation-batch-v1" and
                       tests.get("worktree_fingerprint") == project_fingerprint(workspace.workspace_dir))
        mono_tests = (isinstance(tests, dict) and tests.get("backend") == config.test_backend and
                      tests.get("project_fingerprint") == project_fingerprint(workspace.workspace_dir))
        if (report.get("run_id") != state.get("run_id") or report.get("status") != "succeeded" or
                not isinstance(checks, dict) or checks.get("checkpoint_head") != state.get("expected_head") or
                not isinstance(tests, dict) or tests.get("status") != "passed" or
                not (multi_tests if config.test_preset == "multi-component" else mono_tests)):
            raise ValueError("persistent deterministic validation evidence is incoherent")
        if config.test_preset == "multi-component":
            # Late import avoids the project-review module's intentional
            # dependency on this coordinator while applying the exact same
            # durable contract to reused official evidence.
            from .project_global_review import _multi_component_global_evidence_is_coherent
            saved = _load_json(directory / "config.json")
            if not _multi_component_global_evidence_is_coherent(tests, state, saved, workspace.workspace_dir):
                raise ValueError("persistent deterministic validation evidence is incoherent")
        from .project_validation import ProjectValidationResult
        return ProjectValidationResult(str(state["run_id"]), "succeeded", str(evidence.get("reason", "")), path, report)

    def _stored_global_review(self, directory: Path, state: dict[str, object]):
        """Reconcile a persisted reviewer return without relaunching Codex."""
        final = state.get("final_validation")
        review = final.get("review") if isinstance(final, dict) else None
        if review is None:
            return None
        if not isinstance(review, dict):
            raise ValueError("persistent global review evidence is incoherent")
        if review.get("phase") == "intent":
            raise ValueError("global review intent is ambiguous and cannot be resumed")
        if review.get("phase") != "returned":
            raise ValueError("persistent global review phase is unknown")
        path = Path(str(review.get("path", ""))).resolve()
        expected_path = (directory / "global-review.json").resolve()
        if path != expected_path or review.get("sha256") != _sha256(path):
            raise ValueError("persistent global review evidence changed")
        report = _load_json(path)
        if report.get("run_id") != state.get("run_id") or report.get("status") != review.get("status"):
            raise ValueError("persistent global review evidence is incoherent")
        reference = review.get("agent_reference")
        actual = _global_review_reference(path, str(state["run_id"]))
        if (actual is None or actual.get("evidence_missing") is True or actual.get("evidence_invalid") is True or
                not isinstance(reference, dict) or any(reference.get(key) != actual.get(key)
                                                  for key in ("key", "agent_run", "stage", "usage", "workflow_id"))):
            raise ValueError("persistent global review usage evidence is incoherent")
        from .project_global_review import GlobalReviewResult
        return GlobalReviewResult(str(state["run_id"]), str(review["status"]), str(review.get("reason", "")), path)

    @staticmethod
    def _verify_task_boundary(project: Path, workspace: WorkspaceInfo, expected_head: str | None,
                              original_fingerprint: object) -> None:
        if expected_head is None or git_head(workspace.workspace_dir) != expected_head:
            raise ValueError("worktree HEAD changed between project tasks")
        if _git_text(workspace.workspace_dir, "branch", "--show-current") != workspace.workspace_branch:
            raise ValueError("worktree branch changed between project tasks")
        if _git_text(workspace.workspace_dir, "status", "--porcelain"):
            raise ValueError("worktree is dirty between project tasks")
        if not isinstance(original_fingerprint, str) or project_fingerprint(project) != original_fingerprint:
            raise ValueError("original project changed during project run")

    @staticmethod
    def _verify_checkpoint(workspace: WorkspaceInfo, parent: str, checkpoint: str) -> None:
        if git_head(workspace.workspace_dir) != checkpoint:
            raise ValueError("announced checkpoint is not workspace HEAD")
        if _git_text(workspace.workspace_dir, "rev-parse", "HEAD^") != parent:
            raise ValueError("announced checkpoint has an unexpected parent")
        if _git_text(workspace.workspace_dir, "status", "--porcelain"):
            raise ValueError("checkpoint left a dirty worktree")

    def _run_task(self, config: ProjectRunConfig, project: Path, task: Path, workspace: WorkspaceInfo,
                  budget: BudgetManager, started: float, protected_tests: dict[str, str],
                  protected_artifacts: dict[str, str], worktree_artifacts: dict[str, str], lock: ProjectLock,
                  shared_context: str, on_workflow_created, multi_scope: MultiComponentTaskScope | None = None,
                  *, component_images: dict[str, str] | None = None,
                  mysql_images: dict[str, tuple[str, str]] | None = None,
                  validation_registry: tuple[object, ...] = (), original_project_head: str | None = None,
                  original_project_fingerprint: str | None = None) -> OrchestratorResult:
        remaining_time = config.project_timeout_seconds - (time.monotonic() - started)
        if remaining_time <= 0:
            raise TimeoutError("project deadline reached before child workflow")
        used = budget.snapshot()
        worker = self._factory(SharedWorkspaceManager(workspace), self._runs_dir / "workflows")
        worker.set_progress(lambda message: self._announce(f"tâche {task.stem} : {message}"))
        preset = "multi-component" if multi_scope is not None else config.test_preset
        backend = "local" if multi_scope is not None else config.test_backend
        return worker.run(OrchestratorConfig(project, task, preset, config.allow_local_test_execution,
            test_backend=backend, docker_image=config.docker_image,
            laravel_database_engine=config.laravel_database_engine, mysql_image=config.mysql_image,
            allow_docker_test_execution=config.allow_docker_test_execution, max_corrections=config.max_corrections,
            agent_timeout_seconds=min(config.agent_timeout_seconds, remaining_time),
            test_timeout_seconds=min(config.test_timeout_seconds, remaining_time), run_timeout_seconds=remaining_time,
            workspace_mode="worktree", checkpoint=True,
            protected_test_files=tuple(sorted(protected_tests.items())),
            protected_artifacts=tuple(sorted(_combine_protected_artifacts(
                protected_artifacts, worktree_artifacts).items())),
            shared_context=shared_context,
            parent_lock=lock,
            lock_is_inherited=True,
            on_workflow_created=on_workflow_created,
            multi_component_scope=multi_scope,
            component_image_identities=tuple(sorted((component_images or {}).items())),
            component_mysql_image_identities=tuple(sorted((key, value[0], value[1]) for key, value in (mysql_images or {}).items())),
            original_project_head=original_project_head if multi_scope is not None else None,
            original_project_fingerprint=original_project_fingerprint if multi_scope is not None else None,
            prior_validation_refs=_validation_registry_pairs(validation_registry),
            max_agent_calls=_remaining(config.max_agent_calls, used.agent_calls),
            max_input_tokens=_remaining(config.max_input_tokens, used.input_tokens),
            max_output_tokens=_remaining(config.max_output_tokens, used.output_tokens)))

    def _validate_authorization(self, config: ProjectRunConfig, metadata=None) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
        if metadata is not None and getattr(metadata, "multi_component", False):
            local = any(item.test_backend == "local" for item in metadata.components)
            docker = any(item.test_backend == "docker" for item in metadata.components)
            if local and not config.allow_local_test_execution:
                raise ValueError("multi-component plan requires --allow-local-test-execution")
            if docker and not config.allow_docker_test_execution:
                raise ValueError("multi-component plan requires --allow-docker-test-execution")
            identities: dict[str, str] = {}
            mysql_identities: dict[str, tuple[str, str]] = {}
            if docker:
                from .docker_runner import DockerOptions, DockerRunner
                for component in metadata.components:
                    if component.test_backend != "docker":
                        continue
                    verification = DockerRunner().verify(DockerOptions(component.docker_image or "", component.docker_memory or "512m",
                                                                        component.docker_cpus or "1", component.docker_pids_limit or 128),
                                                          profile=TECHNICAL_PROFILES.resolve(component.test_preset))
                    identities[component.identifier] = verification.image_id
                    if component.test_preset == "laravel-api" and component.laravel_database_engine == "mysql":
                        from .docker_services import DockerServiceManager, MySQLServiceOptions
                        service = DockerServiceManager().verify(MySQLServiceOptions(
                            component.mysql_image or "", component.docker_image or "",
                            component.docker_memory or "768m", component.docker_cpus or "1",
                            component.docker_pids_limit or 128))
                        if service.client_image_id != verification.image_id:
                            raise ValueError("MySQL service client image identity is incoherent with the component image")
                        mysql_identities[component.identifier] = (service.mysql_image_id, service.client_image_id)
            return identities, mysql_identities
        if config.test_backend == "docker":
            if not config.allow_docker_test_execution:
                raise ValueError("Docker tests require --allow-docker-test-execution")
            from .docker_runner import DockerOptions, DockerRunner
            DockerRunner().verify(DockerOptions(config.docker_image or ""), profile=TECHNICAL_PROFILES.resolve(config.test_preset))
            if config.test_preset == "laravel-api" and config.laravel_database_engine == "mysql":
                from .docker_services import DockerServiceManager, MySQLServiceOptions
                DockerServiceManager().verify(MySQLServiceOptions(config.mysql_image or "", config.docker_image or ""))
        elif config.test_backend == "local":
            if not config.allow_local_test_execution:
                raise ValueError("local tests require --allow-local-test-execution")
        else:
            raise ValueError("unsupported test backend")
        return {}, {}

    def _verify_plan_target(self, plan_id: str, project: Path, test_preset: str, *, tasks_only: bool = False) -> None:
        metadata = _load_json(self._plans.open(plan_id).config)
        self._verify_plan_profile(plan_id, test_preset, metadata, tasks_only=tasks_only)
        if Path(str(metadata.get("project"))).resolve() != project:
            raise ValueError("plan targets another project")
        if metadata.get("head") != git_head(project) or metadata.get("project_fingerprint") != project_fingerprint(project):
            raise ValueError("plan is obsolete for the target project")

    def _verify_plan_profile(self, plan_id: str, test_preset: str, metadata: dict[str, object] | None = None,
                             *, tasks_only: bool = False) -> None:
        value = metadata if metadata is not None else _load_json(self._plans.open(plan_id).config)
        if value.get("multi_component") is True:
            if test_preset != "multi-component":
                raise ValueError("multi-component plans require the multi-component mode")
            return
        if value.get("format_version") not in {1}:
            raise ValueError("unsupported plan format for project execution")
        plan_preset = str(value.get("test_preset", PYTHON_UNITTEST_PROFILE.identifier))
        TECHNICAL_PROFILES.resolve(plan_preset)
        TECHNICAL_PROFILES.resolve(test_preset)
        if plan_preset != test_preset:
            raise ValueError("plan technical profile is incompatible with project run")

    def _plan_metadata(self, plan_id: str):
        return load_persisted_plan_metadata(self._plans.open(plan_id), plan_id)

    def _task_scope(self, plan_id: str, task_id: str, metadata) -> MultiComponentTaskScope:
        paths = self._plans.open(plan_id)
        plan = plan_from_json(_load_json(paths.plan))
        validation = validate_plan(plan, component_ids=tuple(item.identifier for item in metadata.components),
                                   require_component_attributions=True)
        if validation.status != "valid":
            raise ValueError("multi-component plan is invalid")
        task = next((item for item in plan.tasks if item.id == task_id), None)
        if task is None:
            raise ValueError("generated task is absent from the persisted plan")
        return scope_from_persisted(plan_id, task_id, task.scope_kind, task.component_ids,
                                    metadata.config.get("components_fingerprint"), metadata.components)

    def _create_run(self, config: ProjectRunConfig, project: Path, generated: GeneratedTaskSet,
                    protected_artifacts: dict[str, str]) -> tuple[Path, dict[str, object]]:
        run_id = f"project-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
        directory = self._runs_dir.resolve() / run_id
        directory.mkdir(parents=True, exist_ok=False)
        state: dict[str, object] = {"run_id": run_id, "plan_id": config.plan_id, "status": "running",
            "initial_head": git_head(project), "initial_fingerprint": project_fingerprint(project),
            "task_order": list(generated.task_order), "tasks": {}, "completed": [], "reason": None, "workspace": None,
            "protected_artifacts": protected_artifacts, "violations": [], "agent_call_references": [],
            "final_validation": {"enabled": config.enable_final_validation, "phase": "not_started"}}
        if config.test_preset == "multi-component":
            state["multi_component"] = True
            state["resume_eligible"] = False
            state["resume_reason"] = "resume eligibility is established after a durable task boundary"
        self._write(directory, "config.json", {**asdict(config), "project_dir": str(project)})
        self._write(directory, "state.json", state)
        (directory / "events.jsonl").write_text("", encoding="utf-8")
        return directory, state

    def _project_artifacts(self, plan_id: str, project: Path, generated: GeneratedTaskSet) -> dict[str, str]:
        paths = self._plans.open(plan_id)
        config = _load_json(paths.config)
        candidates = [paths.specification, paths.plan, paths.validation, paths.report, paths.config,
                      generated.manifest, *generated.task_paths]
        source = config.get("specification_source")
        source_path = Path(source).resolve() if isinstance(source, str) else project / "PROJECT.md"
        if source_path.is_file():
            candidates.append(source_path)
        return _artifact_snapshot(candidates)

    def _worktree_artifact_snapshot(self, plan_id: str, project: Path, workspace: WorkspaceInfo,
                                     protected_artifacts: dict[str, str]) -> dict[str, str]:
        """Establish binary worktree references after the one permitted EOL comparison."""
        specification = self._specification_source(plan_id, project)
        snapshot: dict[str, str] = {}
        for raw_path, digest in protected_artifacts.items():
            original = Path(raw_path).resolve()
            try:
                relative = original.relative_to(project)
            except ValueError:
                continue
            copied = (workspace.workspace_dir / relative).resolve()
            if not copied.is_file():
                raise ValueError(f"protected worktree artifact is missing: {copied}")
            if original == specification:
                if _lf_normalized_bytes(original) != _lf_normalized_bytes(copied):
                    raise ValueError("worktree specification differs from the protected original")
            elif _sha256(copied) != digest:
                raise ValueError(f"protected worktree artifact differs from original: {copied}")
            snapshot[str(copied)] = _sha256(copied)
        return snapshot

    def _specification_source(self, plan_id: str, project: Path) -> Path | None:
        config = _load_json(self._plans.open(plan_id).config)
        source = config.get("specification_source")
        path = Path(source).resolve() if isinstance(source, str) else (project / "PROJECT.md").resolve()
        try:
            path.relative_to(project)
        except ValueError:
            return None
        return path if path.is_file() else None

    def _artifact_failure(self, directory: Path, state: dict[str, object], task_id: str, changed: list[str],
                          completed: list[str], workspace: WorkspaceInfo | None, budget: BudgetManager,
                          started: float) -> ProjectRunResult:
        violation = {"task": task_id, "paths": changed, "reason": "protected project artifacts changed"}
        state["violations"].append(violation)
        state["tasks"].setdefault(task_id, {"status": "failed"})
        state["tasks"][task_id]["violations"] = [violation]
        self._save(directory, state, "protected_artifacts_violation", **violation)
        return self._finish(directory, state, "failed", violation["reason"] + ": " + ", ".join(changed),
                            completed, workspace, budget, started)

    @staticmethod
    def _stop_reason(budget: BudgetManager, started: float, config: ProjectRunConfig) -> str | None:
        if time.monotonic() - started >= config.project_timeout_seconds:
            return "timed_out"
        return "budget_exhausted" if budget.allowed() else None

    @staticmethod
    def _record_usage(budget: BudgetManager, report_path: Path) -> None:
        report = _load_json(report_path)
        steps = report.get("steps")
        if not isinstance(steps, list):
            raise ValueError("workflow report lacks usage evidence")
        for step in steps:
            if not isinstance(step, dict):
                continue
            agent_stage = step.get("stage") in {"implementation", "correction", "review"}
            if not agent_stage:
                continue
            if not isinstance(step.get("logs"), str) or not isinstance(step.get("usage"), dict):
                raise ValueError("workflow usage evidence is incoherent")
            budget.record(step["logs"], str(step.get("stage", "agent")), step["usage"])

    def _finish(self, directory: Path, state: dict[str, object], status: str, reason: str,
                completed: list[str], workspace: WorkspaceInfo | None, budget: BudgetManager,
                started: float) -> ProjectRunResult:
        state.update({"status": status, "reason": reason, "completed": completed, "budget": asdict(budget.snapshot()),
                      "duration_seconds": time.monotonic() - started})
        state["terminal_status"] = status; ProjectStateStore(directory).save(state)
        self._save(directory, state, "finished", reason=reason)
        self._write(directory, "report.json", state)
        self._announce(f"projet : {status}, durée {state['duration_seconds']:.1f}s, appels cumulés {state['budget']['agent_calls']} ({reason})")
        return ProjectRunResult(str(state["run_id"]), status, reason, directory, tuple(completed), workspace)

    def _save(self, directory: Path, state: dict[str, object], event: str, **values: object) -> None:
        self._write(directory, "state.json", state)
        with (directory / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": event, **values}, ensure_ascii=False) + "\n")

    def _announce(self, message: str) -> None:
        self._progress(message)

    @staticmethod
    def _write(directory: Path, name: str, value: dict[str, object]) -> None:
        temporary = directory / f"{name}.tmp"
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, directory / name)


def _remaining(limit: int | None, used: int | None) -> int | None:
    return None if limit is None else max(0, limit - (used or 0))


def _saved_budget_limits(saved: dict[str, object]) -> BudgetLimits:
    values: list[int | None] = []
    for name in ("max_agent_calls", "max_input_tokens", "max_output_tokens"):
        value = saved.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError("persisted budget limit is invalid")
        values.append(value)
    return BudgetLimits(*values)


def _child_resume_limit(global_limit: int | None, global_used: int | None, child_used: int | None) -> int | None:
    """Convert global remaining capacity into an absolute V0.2 child limit."""
    if global_limit is None:
        return None
    if not isinstance(global_used, int) or not isinstance(child_used, int):
        raise ValueError("child usage is unknown under a token-limited project")
    return child_used + max(0, global_limit - global_used)


def _workflow_usage(report_path: Path):
    report = _load_json(report_path)
    steps = report.get("steps")
    if not isinstance(steps, list):
        raise ValueError("child workflow usage evidence is incoherent")
    budget = BudgetManager(BudgetLimits())
    for step in steps:
        if not isinstance(step, dict) or step.get("stage") not in {"implementation", "correction", "review"}:
            continue
        if not isinstance(step.get("logs"), str) or not isinstance(step.get("usage"), dict):
            raise ValueError("child workflow usage evidence is incoherent")
        budget.record(step["logs"], str(step["stage"]), step["usage"])
    return budget.snapshot()


def _resume_config(saved: dict[str, object], allow_local: bool, allow_docker: bool, calls: int | None,
                   inputs: int | None, outputs: int | None) -> ProjectRunConfig:
    def increase(name: str, requested: int | None) -> int | None:
        previous = saved.get(name)
        if previous is not None and (isinstance(previous, bool) or not isinstance(previous, int)):
            raise ValueError("persisted budget limit is invalid")
        if requested is None:
            return previous
        if previous is None or requested <= previous:
            raise ValueError("resume budget limits may only increase explicitly")
        return requested
    enabled = saved.get("enable_final_validation", False)
    if not isinstance(enabled, bool):
        raise ValueError("persisted final-validation configuration is invalid")
    try:
        return ProjectRunConfig(str(saved["plan_id"]), Path(str(saved["project_dir"])), str(saved["test_preset"]),
            allow_local_test_execution=allow_local, test_backend=str(saved.get("test_backend", "local")),
            docker_image=saved.get("docker_image") if isinstance(saved.get("docker_image"), str) else None,
            allow_docker_test_execution=allow_docker, max_corrections=int(saved.get("max_corrections", 3)),
            agent_timeout_seconds=float(saved.get("agent_timeout_seconds", 600.0)),
            test_timeout_seconds=float(saved.get("test_timeout_seconds", 300.0)),
            project_timeout_seconds=float(saved.get("project_timeout_seconds", 3600.0)),
            max_agent_calls=increase("max_agent_calls", calls), max_input_tokens=increase("max_input_tokens", inputs),
            max_output_tokens=increase("max_output_tokens", outputs), enable_final_validation=enabled,
            laravel_database_engine=str(saved.get("laravel_database_engine", "sqlite")),
            mysql_image=saved.get("mysql_image") if isinstance(saved.get("mysql_image"), str) else None,
            tasks_only=bool(saved.get("tasks_only", False)))
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and "increase" in str(exc):
            raise
        raise ValueError("persisted project configuration is invalid") from exc


def _workspace_from_state(state: dict[str, object], project: Path) -> WorkspaceInfo:
    value = state.get("workspace")
    if not isinstance(value, dict):
        raise ValueError("persisted project worktree is unavailable")
    try:
        workspace = WorkspaceInfo(str(value.get("id") or state.get("run_id")), project, Path(str(value["directory"])),
                                  str(value["branch"]), str(value["base_commit"]))
    except (KeyError, TypeError) as exc:
        raise ValueError("persisted project worktree is invalid") from exc
    if not workspace.workspace_dir.is_dir() or not (workspace.workspace_dir / ".git").exists():
        raise ValueError("persisted project worktree is unavailable")
    return workspace


def _resume_task_paths(state: dict[str, object]) -> tuple[tuple[str, ...], dict[str, Path]]:
    order = state.get("task_order")
    fingerprints = state.get("task_fingerprints")
    if not isinstance(order, list) or not order or not all(isinstance(item, str) for item in order) or len(set(order)) != len(order):
        raise ValueError("persisted project task order is invalid")
    if not isinstance(fingerprints, dict):
        raise ValueError("persisted project task fingerprints are invalid")
    paths: dict[str, Path] = {}
    for task_id in order:
        candidates = [Path(raw) for raw in fingerprints if isinstance(raw, str) and Path(raw).name == f"{task_id}.md"]
        if len(candidates) != 1:
            raise ValueError("persisted project task paths are invalid")
        paths[task_id] = candidates[0]
    return tuple(order), paths


def _completed_tasks(state: dict[str, object], task_order: tuple[str, ...]) -> list[str]:
    completed = state.get("completed")
    if not isinstance(completed, list) or not all(isinstance(item, str) for item in completed):
        raise ValueError("completed project tasks are invalid")
    expected = list(task_order[:len(completed)])
    if completed != expected:
        raise ValueError("completed project tasks are not a valid prefix")
    return list(completed)


def _verify_resume_workspace(state: dict[str, object], workspace: WorkspaceInfo, completed: list[str], *,
                             allow_active_child: bool = False) -> str:
    original = workspace.original_project_dir
    if not isinstance(state.get("initial_fingerprint"), str) or project_fingerprint(original) != state["initial_fingerprint"]:
        raise ValueError("original project changed outside the project run")
    expected = state.get("initial_head")
    if not isinstance(expected, str):
        raise ValueError("persisted project HEAD is invalid")
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        raise ValueError("persisted project tasks are invalid")
    for task_id in completed:
        item = tasks.get(task_id)
        if not isinstance(item, dict) or not isinstance(item.get("checkpoint"), str) or item.get("reference_head") != expected:
            raise ValueError("project checkpoint chain is incoherent")
        checkpoint = item["checkpoint"]
        # Historic commits are no longer HEAD once later tasks succeeded; only
        # existence and ancestry are meaningful for those checkpoints.
        _git_text(workspace.workspace_dir, "cat-file", "-e", f"{checkpoint}^{{commit}}")
        if _git_text(workspace.workspace_dir, "rev-parse", f"{checkpoint}^") != expected:
            raise ValueError("project checkpoint chain is incoherent")
        expected = item["checkpoint"]
    if state.get("expected_head") != expected and not allow_active_child:
        raise ValueError("persisted project HEAD does not match checkpoints")
    if allow_active_child:
        if _git_text(workspace.workspace_dir, "branch", "--show-current") != workspace.workspace_branch:
            raise ValueError("active child worktree branch changed")
    else:
        ProjectOrchestrator._verify_task_boundary(original, workspace, expected, state["initial_fingerprint"])
    return expected


def _context_matches(context: dict[str, object], completed: list[str]) -> bool:
    tasks = context.get("completed_tasks")
    return isinstance(tasks, list) and [item.get("id") for item in tasks if isinstance(item, dict)] == completed and len(tasks) == len(completed)


def _sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError("persisted project evidence is unavailable") from exc


def _json_sha256(value: dict[str, object]) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    return hashlib.sha256(text.replace("\n", os.linesep).encode("utf-8")).hexdigest()


def _child_checkpoint_present(workflows_dir: Path, workflow_id: str) -> bool:
    """A child without a checkpoint remains on the V0.2 resumption path."""
    try:
        report = _load_json(workflows_dir / "workflows" / workflow_id / "report.json")
    except ValueError:
        return False
    return isinstance(report.get("checkpoint"), dict)


def _duration(state: dict[str, object]) -> float:
    value = state.get("duration_seconds", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("persisted project duration is invalid")
    return float(value)


def _workspace_json(workspace: WorkspaceInfo) -> dict[str, str]:
    return {"id": workspace.workspace_id, "directory": str(workspace.workspace_dir), "branch": workspace.workspace_branch, "base_commit": workspace.base_commit}


def _load_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("unable to read persisted evidence") from exc
    if not isinstance(value, dict):
        raise ValueError("persisted evidence is invalid")
    return value


def _artifact_snapshot(paths: list[Path]) -> dict[str, str]:
    """Freeze immutable project-run inputs; the files themselves are never repaired."""
    result: dict[str, str] = {}
    for path in paths:
        resolved = path.resolve()
        if not resolved.is_file():
            raise ValueError(f"protected project artifact is missing: {resolved}")
        result[str(resolved)] = hashlib.sha256(resolved.read_bytes()).hexdigest()
    return result


def _changed_files(expected: dict[str, str]) -> list[str]:
    changed: list[str] = []
    for raw_path, digest in expected.items():
        path = Path(raw_path)
        try:
            current = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError:
            current = None
        if current != digest:
            changed.append(raw_path)
    return sorted(changed)


def _worktree_artifacts_from_state(state: dict[str, object]) -> dict[str, str]:
    value = state.get("worktree_protected_artifacts")
    if (not isinstance(value, dict) or
            not all(isinstance(path, str) and isinstance(digest, str) for path, digest in value.items())):
        raise ValueError("persisted worktree protected-artifact evidence is unavailable")
    return value


def _combine_protected_artifacts(original: dict[str, str], worktree: dict[str, str]) -> dict[str, str]:
    """Keep source and worktree binary references independently immutable."""
    combined = dict(original)
    for path, digest in worktree.items():
        previous = combined.get(path)
        if previous is not None and previous != digest:
            raise ValueError("protected artifact references collide")
        combined[path] = digest
    return combined


def _child_protected_artifacts(state: dict[str, object]) -> dict[str, str]:
    original = state.get("protected_artifacts")
    if (not isinstance(original, dict) or
            not all(isinstance(path, str) and isinstance(digest, str) for path, digest in original.items())):
        raise ValueError("persisted original protected-artifact evidence is unavailable")
    return _combine_protected_artifacts(original, _worktree_artifacts_from_state(state))


def _lf_normalized_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes().replace(b"\r\n", b"\n")
    except OSError as exc:
        raise ValueError("protected specification is unavailable") from exc


def _test_snapshot(project: Path, roots: tuple[str, ...]) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for relative_root in roots:
        root = project / relative_root
        if not root.is_dir():
            continue
        snapshot.update({item.relative_to(project).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
                         for item in root.rglob("*") if item.is_file() and "__pycache__" not in item.parts})
    return snapshot


def _workflow_violations(report_path: Path) -> list[str]:
    report = _load_json(report_path)
    value = report.get("protected_files_modified", [])
    return list(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else []


def _final_evidence(path: Path, status: str, reason: str, duration_seconds: float) -> dict[str, object]:
    """Persist only durable, independently inspectable final-phase evidence."""
    value: dict[str, object] = {"path": str(path), "status": status, "reason": reason,
                                "duration_seconds": duration_seconds}
    if path.is_file():
        value["sha256"] = _sha256(path)
    else:
        value["evidence_missing"] = True
    return value


def _unknown_usage() -> dict[str, object]:
    return {"input_tokens": None, "cached_input_tokens": None, "output_tokens": None,
            "cache_write_input_tokens": None, "reasoning_output_tokens": None}


def _usage_is_valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    names = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
             "reasoning_output_tokens")
    values = {name: value.get(name) for name in names}
    if any(item is not None and (isinstance(item, bool) or not isinstance(item, int) or item < 0)
           for item in values.values()):
        return False
    return not (isinstance(values["input_tokens"], int) and isinstance(values["cached_input_tokens"], int) and
                values["cached_input_tokens"] > values["input_tokens"])


def _global_review_reference(report_path: Path, run_id: str) -> dict[str, object] | None:
    """Extract the one launched reviewer call, conservatively if its proof failed."""
    report: dict[str, object] | None = None
    agent: object = None
    unreadable = False
    try:
        report = _load_json(report_path)
        agent = report.get("agent") if isinstance(report, dict) else None
    except (OSError, ValueError):
        unreadable = True
    if isinstance(report, dict) and "agent" not in report:
        return None
    if not isinstance(agent, dict) or not isinstance(agent.get("logs"), str):
        return {"key": f"{run_id}:global-review:{report_path}", "agent_run": f"{run_id}:global-review:{report_path}",
                "stage": "global_review", "usage": _unknown_usage(), "workflow_id": run_id,
                "evidence_missing": True, "evidence_invalid": unreadable or report is not None}
    usage = agent.get("usage")
    invalid = usage is not None and not _usage_is_valid(usage)
    return {"key": f"{run_id}:global-review:{agent['logs']}", "agent_run": agent["logs"],
            "stage": "global_review", "usage": usage if _usage_is_valid(usage) else _unknown_usage(),
            "workflow_id": run_id, "evidence_missing": not isinstance(usage, dict),
            "evidence_invalid": invalid}


def _agent_references(report_path: Path, workflow_id: str) -> list[dict[str, object]]:
    report = _load_json(report_path); steps = report.get("steps", [])
    if not isinstance(steps, list): return []
    return [{"key": f"{workflow_id}:{step['logs']}", "agent_run": step["logs"],
             "stage": step.get("stage"), "usage": step.get("usage"), "workflow_id": workflow_id}
            for step in steps if isinstance(step, dict) and step.get("stage") in {"implementation", "correction", "review"}
            and isinstance(step.get("logs"), str)]


def _merge_agent_references(existing: object, additions: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep append-only, stable call evidence across child workflows."""
    merged = [item for item in existing if isinstance(item, dict)] if isinstance(existing, list) else []
    keys = {item.get("key") for item in merged if isinstance(item.get("key"), str)}
    for item in additions:
        key = item["key"]
        if key not in keys:
            merged.append(item)
            keys.add(key)
    return merged


def _validation_registry_pairs(value: tuple[object, ...]) -> tuple[tuple[str, str], ...]:
    """Read only durable validation identities persisted by the parent run."""
    pairs: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("multi-component validation evidence registry is incoherent")
        run_id, report_path = item.get("run_id"), item.get("report_path")
        if not isinstance(run_id, str) or not run_id or not isinstance(report_path, str) or not report_path:
            raise ValueError("multi-component validation evidence registry is incoherent")
        pairs.append((run_id, report_path))
    if len(set(pairs)) != len(pairs):
        raise ValueError("multi-component validation evidence registry has duplicates")
    return tuple(pairs)


def _validation_registry_from_batches(batches: list[object]) -> list[dict[str, str]]:
    """Extract exact TestRunner identities from a child durable batch report."""
    rows: list[dict[str, str]] = []
    for batch in batches:
        if not isinstance(batch, dict) or not isinstance(batch.get("results"), list):
            raise ValueError("multi-component validation batch is malformed")
        for result in batch["results"]:
            if not isinstance(result, dict) or not isinstance(result.get("report"), dict):
                raise ValueError("multi-component validation result is malformed")
            run_id, report_path = result["report"].get("run_id"), result.get("report_path")
            if not isinstance(run_id, str) or not run_id or not isinstance(report_path, str) or not report_path:
                raise ValueError("multi-component validation result identity is incomplete")
            rows.append({"run_id": run_id, "report_path": report_path})
    if len({(item["run_id"], item["report_path"]) for item in rows}) != len(rows):
        raise ValueError("multi-component validation evidence was reused by a child workflow")
    return rows


def _git_text(project: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode:
        raise ValueError("unable to validate project worktree")
    return completed.stdout.strip()


def _verify_operational_components(project: Path, components: tuple[ProjectComponent, ...]) -> None:
    """Re-validate persisted paths against the actual Git worktree.

    TOML validation is intentionally not a durable filesystem authorization:
    the checks are repeated for the original target and the created worktree.
    """
    root = Path(project).resolve()
    top = _git_text(root, "rev-parse", "--show-toplevel")
    if Path(top).resolve() != root:
        raise ValueError("multi-component project must be the exact Git worktree root")
    entries = subprocess.run(["git", "-C", str(root), "ls-files", "--stage", "-z"], capture_output=True,
                             check=False).stdout.split(b"\0")
    if any(entry.startswith(b"160000 ") for entry in entries if entry):
        raise ValueError("multi-component project cannot contain gitlinks or submodules")
    for component in components:
        path = resolve_component_path(root, component.path)
        component_top = _git_text(path, "rev-parse", "--show-toplevel")
        if Path(component_top).resolve() != root:
            raise ValueError(f"component belongs to another Git repository: {component.identifier}")
        # A .git entry inside a component would turn Git commands from that
        # directory into a different repository even if its parent is valid.
        for parent in (path, *path.parents):
            if parent == root:
                break
            if (parent / ".git").exists():
                raise ValueError(f"nested Git metadata is forbidden for component: {component.identifier}")
