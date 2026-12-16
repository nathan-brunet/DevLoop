"""Deterministic post-run validation for a completed Project Run."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .orchestrator import ProjectLock
from .planning import PlanStore, git_head
from .project_context import FORMAT_VERSION as CONTEXT_FORMAT_VERSION
from .project_orchestrator import (_changed_files, _completed_tasks, _context_matches,
                                   _load_json, _resume_task_paths, _sha256,
                                   _verify_resume_workspace, _workspace_from_state,
                                   _worktree_artifacts_from_state)
from .project_state import ProjectStateStore
from .targets import validate_git_target_project
from .test_runner import TestReport, TestRunner, TestStatus, evidence_has_effective_validation, project_fingerprint
from .tasks import load_task


@dataclass(frozen=True, slots=True)
class ProjectValidationResult:
    run_id: str
    status: str
    reason: str
    report_path: Path
    report: dict[str, object]


class ProjectValidator:
    """Validate durable evidence and rerun independent tests without agents."""

    def __init__(self, *, plans_dir: Path | str | None = None, project_runs_dir: Path | str | None = None,
                 locks_dir: Path | str | None = None, test_runner: TestRunner | None = None) -> None:
        self._plans = PlanStore(plans_dir)
        self._runs_dir = Path(project_runs_dir) if project_runs_dir else Path(__file__).resolve().parents[1] / "project-runs"
        self._locks_dir = Path(locks_dir) if locks_dir else Path(__file__).resolve().parents[1] / "locks"
        self._tests = test_runner or TestRunner(runs_dir=self._runs_dir / "validation-tests")

    def validate(self, run_id: str, *, allow_local_test_execution: bool = False,
                 allow_docker_test_execution: bool = False,
                 test_timeout_seconds: float | None = None) -> ProjectValidationResult:
        directory = (self._runs_dir / run_id).resolve()
        if directory.parent != self._runs_dir.resolve() or not run_id.startswith("project-"):
            raise ValueError("invalid project run identifier")
        saved = _load_json(directory / "config.json")
        project = Path(str(saved.get("project_dir", ""))).expanduser().resolve()
        with ProjectLock(self._locks_dir, project) as lock:
            return self.validate_locked(run_id, lock, allow_local_test_execution=allow_local_test_execution,
                                        allow_docker_test_execution=allow_docker_test_execution,
                                        test_timeout_seconds=test_timeout_seconds,
                                        _report_name="global-validation-independent.json")

    def validate_locked(self, run_id: str, lock: ProjectLock, *, allow_local_test_execution: bool = False,
                        allow_docker_test_execution: bool = False,
                        test_timeout_seconds: float | None = None,
                        _report_name: str = "global-validation.json") -> ProjectValidationResult:
        """Run the same validation while a caller already owns the project lock."""
        directory = (self._runs_dir / run_id).resolve()
        if directory.parent != self._runs_dir.resolve() or not run_id.startswith("project-"):
            raise ValueError("invalid project run identifier")
        saved = _load_json(directory / "config.json")
        project = Path(str(saved.get("project_dir", ""))).expanduser().resolve()
        lock.require_for(project)
        state = ProjectStateStore(directory).load()
        if state.get("multi_component") is True or saved.get("test_preset") == "multi-component":
            raise ValueError("global validation for multi-component project runs is not available before milestone 4.5.4")
        return self._validate_under_lock(directory, run_id, state, saved, allow_local_test_execution,
                                         allow_docker_test_execution, test_timeout_seconds, _report_name)

    def _validate_under_lock(self, directory: Path, run_id: str, state: dict[str, object], saved: dict[str, object],
                             allow_local_test_execution: bool, allow_docker_test_execution: bool,
                             test_timeout_seconds: float | None, report_name: str) -> ProjectValidationResult:
        """Single implementation shared by standalone and parent-lease validation."""
        report: dict[str, object] = {"format_version": 1, "run_id": run_id, "structural_validation": "not_run",
            "semantic_validation": "not_performed", "checks": {}, "global_tests": None}
        try:
            workspace=self._structural_checks(directory,state,saved,report)
            before={"head":git_head(workspace.workspace_dir),"fingerprint":project_fingerprint(workspace.workspace_dir),"clean":not bool(_git_status(workspace.workspace_dir))}
            test_report=self._run_tests(workspace.workspace_dir,saved,allow_local_test_execution,allow_docker_test_execution,
                                        test_timeout_seconds)
            report["global_tests"]=test_report.as_evidence()
            after={"head":git_head(workspace.workspace_dir),"fingerprint":project_fingerprint(workspace.workspace_dir),"clean":not bool(_git_status(workspace.workspace_dir))}
            if before!=after: raise ValueError("global tests modified validated project content")
            self._validate_global_test_evidence(test_report,saved,before["fingerprint"])
            report["structural_validation"]="passed"
            return self._persist(directory,run_id,"succeeded" if test_report.status is TestStatus.PASSED else "failed",
                "deterministic structural validation passed" if test_report.status is TestStatus.PASSED else f"global tests {test_report.status}",report, report_name)
        except ValueError as exc:
            report["structural_validation"]="impossible"; return self._persist(directory,run_id,"impossible",str(exc),report, report_name)

    def _structural_checks(self, directory: Path, state: dict[str, object], saved: dict[str, object],
                           report: dict[str, object]):
        finalization_candidate = (state.get("status") == "running" and state.get("safe_step") == "task_finalized" and
                                  state.get("active_task") is None and state.get("active_workflow_id") is None)
        review_refusal_candidate = _independent_review_refusal_candidate(directory, state, saved)
        if state.get("run_id") != directory.name or (state.get("status") != "succeeded" and not finalization_candidate and not review_refusal_candidate):
            raise ValueError("project run is not a completed success")
        project = validate_git_target_project(Path(str(saved.get("project_dir", ""))), require_clean=True)
        task_order, task_paths = _resume_task_paths(state)
        completed = _completed_tasks(state, task_order)
        plan_paths = self._plans.open(str(saved.get("plan_id", "")))
        plan_path = plan_paths.plan
        if _sha256(plan_path) != state.get("plan_fingerprint"):
            raise ValueError("project plan fingerprint changed")
        plan = _load_json(plan_path)
        tasks = plan.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError("plan tasks are unavailable")
        planned = {item.get("id"): item for item in tasks if isinstance(item, dict) and isinstance(item.get("id"), str)}
        validation = _load_json(plan_paths.validation)
        plan_order = validation.get("task_order") if isinstance(validation.get("task_order"), list) else []
        if len(plan_order) != len(tasks) or task_order != tuple(plan_order) or completed != plan_order:
            raise ValueError("completed tasks do not exactly match validated plan")
        fingerprints = state.get("task_fingerprints")
        if not isinstance(fingerprints, dict) or any(_sha256(path) != fingerprints.get(str(path)) for path in task_paths.values()):
            raise ValueError("project task document fingerprint changed")
        artifacts = state.get("protected_artifacts")
        if not isinstance(artifacts, dict) or _changed_files(artifacts):
            raise ValueError("protected project artifact changed")
        if _changed_files(_worktree_artifacts_from_state(state)):
            raise ValueError("protected worktree artifact changed")
        workspace = _workspace_from_state(state, project)
        expected_head = _verify_resume_workspace(state, workspace, completed)
        if git_head(workspace.workspace_dir) != expected_head:
            raise ValueError("final worktree HEAD is incoherent")
        context = _load_json(directory / "context.json")
        if context.get("format_version") != CONTEXT_FORMAT_VERSION or _sha256(directory / "context.json") != state.get("context_sha256") or not _context_matches(context, completed):
            raise ValueError("persistent context is incoherent")
        declared_requirements = {item.get("id") for item in plan.get("requirements", []) if isinstance(item, dict) and isinstance(item.get("id"), str)}
        covered: set[str] = set()
        task_results: dict[str, object] = {}
        state_tasks = state.get("tasks")
        if not isinstance(state_tasks, dict):
            raise ValueError("project task evidence is unavailable")
        for task_id in task_order:
            item = state_tasks.get(task_id)
            if not isinstance(item, dict) or item.get("status") != "succeeded" or not isinstance(item.get("checkpoint"), str) or not isinstance(item.get("workflow_id"), str):
                raise ValueError(f"task evidence is incoherent: {task_id}")
            child = _load_json(self._runs_dir / "workflows" / item["workflow_id"] / "report.json")
            if child.get("status") != "succeeded" or child.get("last_test_status") != "passed" or child.get("last_reviewer_verdict") != "approved":
                raise ValueError(f"child validation evidence is incoherent: {task_id}")
            definition = planned.get(task_id)
            if not isinstance(definition, dict):
                raise ValueError(f"planned task is unavailable: {task_id}")
            dependencies = definition.get("dependencies", [])
            if not isinstance(dependencies, list) or any(dependency not in completed[:completed.index(task_id)] for dependency in dependencies):
                raise ValueError(f"task dependency evidence is incoherent: {task_id}")
            requirements = definition.get("requirement_ids", [])
            if not isinstance(requirements, list) or not all(isinstance(value, str) for value in requirements):
                raise ValueError(f"task requirement evidence is incoherent: {task_id}")
            covered.update(requirements)
            self._validate_child_attachment(child, item, task_paths[task_id], workspace, task_id)
            self._validate_acceptance_criteria(child, task_paths[task_id], task_id)
            task_results[task_id] = {"tests": child.get("last_test_status"), "review": child.get("last_reviewer_verdict"),
                                     "checkpoint": item["checkpoint"], "acceptance_criteria": "approved_by_task_reviewer"}
        if not declared_requirements.issubset(covered):
            raise ValueError("declared requirement coverage is incomplete")
        final_item = state_tasks[completed[-1]]
        final_child = _load_json(self._runs_dir / "workflows" / final_item["workflow_id"] / "report.json")
        checkpoint = final_child.get("checkpoint")
        approved = checkpoint.get("approved_fingerprint") if isinstance(checkpoint, dict) else None
        if not isinstance(approved, str) or project_fingerprint(workspace.workspace_dir) != approved:
            raise ValueError("final worktree fingerprint does not match approved checkpoint")
        report["checks"] = {"tasks_in_order": list(task_order), "requirement_coverage": sorted(covered),
                            "requirements_declared": sorted(declared_requirements), "task_results": task_results,
                            "checkpoint_head": expected_head, "workspace_clean": True,
                            "semantic_note": "structural coverage only; semantic validation is deferred to Global Reviewer"}
        return workspace

    def _validate_child_attachment(self, child: dict[str, object], item: dict[str, object], task_path: Path,
                                   workspace: object, task_id: str) -> None:
        checkpoint = child.get("checkpoint")
        reference = item.get("reference_head")
        if not isinstance(checkpoint, dict) or checkpoint.get("status") != "created" or checkpoint.get("commit_hash") != item.get("checkpoint"):
            raise ValueError(f"child checkpoint evidence is incoherent: {task_id}")
        if checkpoint.get("parent_commit") != reference or checkpoint.get("branch") != getattr(workspace, "workspace_branch"):
            raise ValueError(f"child checkpoint attachment is incoherent: {task_id}")
        if child.get("initial_head") != reference or child.get("final_head") != item.get("checkpoint"):
            raise ValueError(f"child Git evidence is incoherent: {task_id}")
        if Path(str(child.get("workspace_dir", ""))).resolve() != getattr(workspace, "workspace_dir").resolve():
            raise ValueError(f"child worktree evidence is incoherent: {task_id}")
        config = _load_json(self._runs_dir / "workflows" / str(item["workflow_id"]) / "config.json")
        if (Path(str(config.get("task", ""))).resolve() != task_path.resolve() or
                Path(str(config.get("workspace_dir", ""))).resolve() != getattr(workspace, "workspace_dir").resolve() or
                config.get("workspace_branch") != getattr(workspace, "workspace_branch")):
            raise ValueError(f"child configuration attachment is incoherent: {task_id}")

    @staticmethod
    def _validate_acceptance_criteria(child: dict[str, object], task_path: Path, task_id: str) -> None:
        steps = child.get("steps")
        review = next((row.get("report") for row in reversed(steps) if isinstance(row, dict) and row.get("stage") == "review" and isinstance(row.get("report"), dict)), None) if isinstance(steps, list) else None
        criteria = review.get("acceptance_criteria") if isinstance(review, dict) else None
        expected = {criterion.id for criterion in load_task(task_path).identified_acceptance_criteria}
        if not isinstance(criteria, list) or len(criteria) != len(expected) or {row.get("criterion_id") for row in criteria if isinstance(row, dict)} != expected:
            raise ValueError(f"review acceptance criteria are incoherent: {task_id}")
        if any(not isinstance(row, dict) or row.get("status") != "passed" for row in criteria):
            raise ValueError(f"review acceptance criterion is not passed: {task_id}")

    @staticmethod
    def _validate_global_test_evidence(test_report: TestReport, saved: dict[str, object], expected_fingerprint: str) -> None:
        backend = saved.get("test_backend", "local")
        if (test_report.project_fingerprint != expected_fingerprint or test_report.backend != backend or
                not evidence_has_effective_validation(test_report.as_evidence(),
                                                      expected_profile=str(saved.get("test_preset", "")))):
            raise ValueError("global test evidence is incoherent")
        if test_report.status is TestStatus.PASSED and test_report.exit_code != 0:
            raise ValueError("global test evidence is incoherent")
        if test_report.status is not TestStatus.PASSED and test_report.exit_code == 0:
            raise ValueError("global test evidence is incoherent")
        if backend == "docker" and test_report.cleanup != "removed":
            raise ValueError("global Docker test cleanup is incoherent")

    def _run_tests(self, workspace: Path, saved: dict[str, object], allow_local: bool, allow_docker: bool,
                   timeout_override: float | None = None) -> TestReport:
        backend = saved.get("test_backend", "local")
        timeout = timeout_override if timeout_override is not None else float(saved.get("test_timeout_seconds", 300.0))
        if timeout <= 0:
            raise ValueError("global test deadline reached")
        if backend == "local":
            if not allow_local:
                raise ValueError("local global tests require --allow-local-test-execution")
            return self._tests.run_preset(workspace, str(saved.get("test_preset", "")), allow_local_execution=True,
                                          timeout_seconds=timeout)
        if backend == "docker":
            if not allow_docker:
                raise ValueError("Docker global tests require --allow-docker-test-execution")
            from .docker_runner import DockerOptions
            return self._tests.run_preset(workspace, str(saved.get("test_preset", "")), allow_local_execution=False,
                                          timeout_seconds=timeout, backend="docker",
                                          docker_options=DockerOptions(str(saved.get("docker_image") or "")), allow_docker_execution=True)
        raise ValueError("persisted test backend is invalid")

    @staticmethod
    def _persist(directory: Path, run_id: str, status: str, reason: str,
                 report: dict[str, object], report_name: str = "global-validation.json") -> ProjectValidationResult:
        report.update({"status": status, "reason": reason})
        path = directory / report_name
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return ProjectValidationResult(run_id, status, reason, path, report)


def _git_status(path: Path) -> str:
    import subprocess
    return subprocess.run(["git", "-C", str(path), "status", "--porcelain"], text=True, encoding="utf-8",
                          capture_output=True, check=True).stdout


def _independent_review_refusal_candidate(directory: Path, state: dict[str, object],
                                           saved: dict[str, object]) -> bool:
    """Allow a fresh independent review after a proven semantic refusal only."""
    final = state.get("final_validation")
    if (state.get("status") != "failed" or state.get("terminal_status") != "failed" or
            state.get("active_task") is not None or state.get("active_workflow_id") is not None or
            state.get("safe_step") != "task_finalized" or saved.get("enable_final_validation") is not True or
            not isinstance(final, dict) or final.get("enabled") is not True or final.get("phase") != "review_failed"):
        return False
    deterministic = final.get("deterministic")
    review = final.get("review")
    if not isinstance(deterministic, dict) or not isinstance(review, dict):
        return False
    deterministic_path = (directory / "global-validation.json").resolve()
    review_path = (directory / "global-review.json").resolve()
    if (deterministic.get("status") != "succeeded" or review.get("phase") != "returned" or
            review.get("status") != "changes_required" or
            Path(str(deterministic.get("path", ""))).resolve() != deterministic_path or
            Path(str(review.get("path", ""))).resolve() != review_path or
            deterministic.get("sha256") != _sha256(deterministic_path) or
            review.get("sha256") != _sha256(review_path)):
        return False
    try:
        validation_report = _load_json(deterministic_path)
        review_report = _load_json(review_path)
    except (OSError, ValueError):
        return False
    checks = validation_report.get("checks") if isinstance(validation_report, dict) else None
    return (isinstance(validation_report, dict) and validation_report.get("run_id") == state.get("run_id") and
            validation_report.get("status") == "succeeded" and isinstance(checks, dict) and
            checks.get("checkpoint_head") == state.get("expected_head") and
            isinstance(review_report, dict) and review_report.get("run_id") == state.get("run_id") and
            review_report.get("status") == "changes_required")
