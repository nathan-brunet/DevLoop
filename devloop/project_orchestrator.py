"""Sequential coordinator for validated plan tasks in one retained worktree."""
from __future__ import annotations

import json
import os
import hashlib
import time
import uuid
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from .budget import BudgetLimits, BudgetManager
from .orchestrator import Orchestrator, OrchestratorConfig, OrchestratorResult, ProjectLock
from .planning import PlanStore, git_head
from .task_generator import GeneratedTaskSet, TaskGenerator
from .targets import validate_git_target_project
from .test_runner import project_fingerprint
from .workspace import WorkspaceInfo, WorkspaceManager
from .project_context import add_completed, initial as initial_context, render as render_context, save as save_context
from .project_state import ProjectStateStore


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
                 workspace_manager: WorkspaceManager | None = None, locks_dir: Path | str | None = None) -> None:
        self._factory = factory
        self._plans = PlanStore(plans_dir)
        self._runs_dir = Path(project_runs_dir) if project_runs_dir else Path(__file__).resolve().parents[1] / "project-runs"
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._locks_dir = Path(locks_dir) if locks_dir is not None else Path(__file__).resolve().parents[1] / "locks"

    def run(self, config: ProjectRunConfig) -> ProjectRunResult:
        with ProjectLock(self._locks_dir, config.project_dir) as lock:
            return self._run_locked(config, lock)

    def _run_locked(self, config: ProjectRunConfig, lock: ProjectLock) -> ProjectRunResult:
        self._validate_authorization(config)
        project = validate_git_target_project(config.project_dir, require_clean=True)
        generated = TaskGenerator(plans_dir=self._plans.root).generate(config.plan_id)
        self._verify_plan_target(config.plan_id, project)
        protected_artifacts = self._project_artifacts(config.plan_id, project, generated)
        directory, state = self._create_run(config, project, generated, protected_artifacts)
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
            state["workspace"] = _workspace_json(workspace)
            state["safe_step"] = "workspace_created"; project_state.save(state)
            self._save(directory, state, "workspace_created")
            for task_id, task_path in zip(generated.task_order, generated.task_paths):
                self._verify_task_boundary(project, workspace, expected_workspace_head, state["initial_fingerprint"])
                if changed := _changed_files(protected_artifacts):
                    return self._artifact_failure(directory, state, task_id, changed, completed, workspace, budget, started)
                if reason := self._stop_reason(budget, started, config):
                    return self._finish(directory, state, reason, reason, completed, workspace, budget, started)
                reference_head = git_head(workspace.workspace_dir)
                state["tasks"][task_id] = {"status": "running", "document": str(task_path), "reference_head": reference_head}
                state["active_task"] = task_id; state["safe_step"] = "task_prepared"; project_state.save(state)
                self._save(directory, state, "task_started", task=task_id)
                protected_tests = _test_snapshot(workspace.workspace_dir) if config.test_preset == "python-unittest" else {}
                state["tasks"][task_id]["protected_tests"] = protected_tests
                self._save(directory, state, "task_protection_snapshot", task=task_id,
                           protected_tests=sorted(protected_tests))
                def child_created(workflow_id: str) -> None:
                    state["active_workflow_id"] = workflow_id
                    state["safe_step"] = "child_reserved"
                    project_state.save(state)
                result = self._run_task(config, project, task_path, workspace, budget, started,
                                        protected_tests, protected_artifacts, lock, render_context(context), child_created)
                checkpoint = result.checkpoint.commit_hash if result.checkpoint else None
                state["tasks"][task_id] = {"status": str(result.status), "document": str(task_path),
                    "workflow_id": result.paths.run_dir.name, "reference_head": reference_head, "checkpoint": checkpoint,
                    "protected_tests": protected_tests, "violations": []}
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
                state["tasks"][task_id]["violations"] = _workflow_violations(result.paths.report)
                if changed := _changed_files(protected_artifacts):
                    return self._artifact_failure(directory, state, task_id, changed, completed, workspace, budget, started)
                if str(result.status) != "succeeded" or not checkpoint:
                    status = str(result.status) if str(result.status) in {"budget_exhausted", "timed_out", "blocked", "interrupted"} else "failed"
                    return self._finish(directory, state, status, result.reason, completed, workspace, budget, started)
                self._verify_checkpoint(workspace, reference_head, checkpoint)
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
        return self._finish(directory, state, "succeeded", "all tasks succeeded", completed, workspace, budget, started)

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
                  protected_artifacts: dict[str, str], lock: ProjectLock, shared_context: str, on_workflow_created) -> OrchestratorResult:
        remaining_time = config.project_timeout_seconds - (time.monotonic() - started)
        if remaining_time <= 0:
            raise TimeoutError("project deadline reached before child workflow")
        used = budget.snapshot()
        worktree_artifacts = dict(protected_artifacts)
        for raw_path, digest in protected_artifacts.items():
            try:
                relative = Path(raw_path).resolve().relative_to(project)
            except ValueError:
                continue
            worktree_artifacts[str((workspace.workspace_dir / relative).resolve())] = digest
        worker = self._factory(SharedWorkspaceManager(workspace), self._runs_dir / "workflows")
        return worker.run(OrchestratorConfig(project, task, config.test_preset, config.allow_local_test_execution,
            test_backend=config.test_backend, docker_image=config.docker_image,
            allow_docker_test_execution=config.allow_docker_test_execution, max_corrections=config.max_corrections,
            agent_timeout_seconds=min(config.agent_timeout_seconds, remaining_time),
            test_timeout_seconds=min(config.test_timeout_seconds, remaining_time), run_timeout_seconds=remaining_time,
            workspace_mode="worktree", checkpoint=True,
            protected_test_files=tuple(sorted(protected_tests.items())),
            protected_artifacts=tuple(sorted(worktree_artifacts.items())),
            shared_context=shared_context,
            parent_lock=lock,
            lock_is_inherited=True,
            on_workflow_created=on_workflow_created,
            max_agent_calls=_remaining(config.max_agent_calls, used.agent_calls),
            max_input_tokens=_remaining(config.max_input_tokens, used.input_tokens),
            max_output_tokens=_remaining(config.max_output_tokens, used.output_tokens)))

    def _validate_authorization(self, config: ProjectRunConfig) -> None:
        if config.test_backend == "docker":
            if not config.allow_docker_test_execution:
                raise ValueError("Docker tests require --allow-docker-test-execution")
            from .docker_runner import DockerOptions, DockerRunner
            DockerRunner().verify(DockerOptions(config.docker_image or ""))
        elif config.test_backend == "local":
            if not config.allow_local_test_execution:
                raise ValueError("local tests require --allow-local-test-execution")
        else:
            raise ValueError("unsupported test backend")

    def _verify_plan_target(self, plan_id: str, project: Path) -> None:
        metadata = _load_json(self._plans.open(plan_id).config)
        if Path(str(metadata.get("project"))).resolve() != project:
            raise ValueError("plan targets another project")
        if metadata.get("head") != git_head(project) or metadata.get("project_fingerprint") != project_fingerprint(project):
            raise ValueError("plan is obsolete for the target project")

    def _create_run(self, config: ProjectRunConfig, project: Path, generated: GeneratedTaskSet,
                    protected_artifacts: dict[str, str]) -> tuple[Path, dict[str, object]]:
        run_id = f"project-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
        directory = self._runs_dir.resolve() / run_id
        directory.mkdir(parents=True, exist_ok=False)
        state: dict[str, object] = {"run_id": run_id, "plan_id": config.plan_id, "status": "running",
            "initial_head": git_head(project), "initial_fingerprint": project_fingerprint(project),
            "task_order": list(generated.task_order), "tasks": {}, "completed": [], "reason": None, "workspace": None,
            "protected_artifacts": protected_artifacts, "violations": [], "agent_call_references": []}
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
        return ProjectRunResult(str(state["run_id"]), status, reason, directory, tuple(completed), workspace)

    def _save(self, directory: Path, state: dict[str, object], event: str, **values: object) -> None:
        self._write(directory, "state.json", state)
        with (directory / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": event, **values}, ensure_ascii=False) + "\n")

    @staticmethod
    def _write(directory: Path, name: str, value: dict[str, object]) -> None:
        temporary = directory / f"{name}.tmp"
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, directory / name)


def _remaining(limit: int | None, used: int | None) -> int | None:
    return None if limit is None else max(0, limit - (used or 0))


def _workspace_json(workspace: WorkspaceInfo) -> dict[str, str]:
    return {"directory": str(workspace.workspace_dir), "branch": workspace.workspace_branch, "base_commit": workspace.base_commit}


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


def _test_snapshot(project: Path) -> dict[str, str]:
    root = project / "tests"
    if not root.is_dir():
        return {}
    return {item.relative_to(project).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in root.rglob("*") if item.is_file() and "__pycache__" not in item.parts}


def _workflow_violations(report_path: Path) -> list[str]:
    report = _load_json(report_path)
    value = report.get("protected_files_modified", [])
    return list(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else []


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


def _git_text(project: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode:
        raise ValueError("unable to validate project worktree")
    return completed.stdout.strip()
