"""Deterministic post-run validation for a completed Project Run."""
from __future__ import annotations

import json
import os
import uuid
import hashlib
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .orchestrator import ProjectLock
from .planning import PlanStore, git_head
from .project_context import FORMAT_VERSION as CONTEXT_FORMAT_VERSION
from .project_orchestrator import (_changed_files, _completed_tasks, _context_matches,
                                   _load_json, _resume_task_paths, _sha256,
                                   _verify_resume_workspace, _workspace_from_state,
                                   _worktree_artifacts_from_state, _child_protected_artifacts)
from .project_state import ProjectStateStore
from .targets import validate_git_target_project
from .test_runner import TestReport, TestRunner, TestStatus, evidence_has_effective_validation, project_fingerprint
from .tasks import load_task
from .project_config import components_from_json, resolve_component_path
from .multicomponent_execution import ComponentValidation, ComponentValidationEvidence, MultiComponentTaskScope, ValidationBatch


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
            project = Path(str(saved.get("project_dir", ""))).resolve()
            before=_global_integrity_snapshot(workspace.workspace_dir, project, state)
            test_report=self._run_tests(workspace.workspace_dir,saved,allow_local_test_execution,allow_docker_test_execution,
                                        test_timeout_seconds, state=state, integrity_snapshot=before,
                                        original_project=project)
            report["global_tests"]=test_report.as_evidence()
            after=_global_integrity_snapshot(workspace.workspace_dir, project, state)
            if before!=after: raise ValueError("global tests modified validated project content")
            self._validate_global_test_evidence(test_report,saved,before["worktree_fingerprint"],state,workspace.workspace_dir)
            if isinstance(test_report, ValidationBatch) and report_name == "global-validation.json":
                _register_global_validation_evidence(state, test_report)
                ProjectStateStore(directory).save(state)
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
        multi_completed = state.get("multi_component") is True and state.get("status") in {"tasks_completed", "succeeded", "running"} and state.get("active_task") is None and state.get("active_workflow_id") is None
        if state.get("run_id") != directory.name or (state.get("status") != "succeeded" and not multi_completed and not finalization_candidate and not review_refusal_candidate):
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
        child_reports: dict[str, dict[str, object]] = {}
        state_tasks = state.get("tasks")
        if not isinstance(state_tasks, dict):
            raise ValueError("project task evidence is unavailable")
        for task_id in task_order:
            item = state_tasks.get(task_id)
            if not isinstance(item, dict) or item.get("status") != "succeeded" or not isinstance(item.get("checkpoint"), str) or not isinstance(item.get("workflow_id"), str):
                raise ValueError(f"task evidence is incoherent: {task_id}")
            child = _load_json(self._runs_dir / "workflows" / item["workflow_id"] / "report.json")
            child_reports[task_id] = child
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
        if state.get("multi_component") is True:
            self._validate_historical_validation_evidence(state, completed, workspace, task_results, child_reports)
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

    @staticmethod
    def _validate_historical_validation_evidence(state: dict[str, object], completed_tasks: list[str],
                                                 workspace: object, task_results: dict[str, object],
                                                 child_reports: dict[str, dict[str, object]]) -> None:
        """Verify child TestRunner evidence before starting independent global tests."""
        registry = state.get("validation_evidence_registry")
        tasks = state.get("tasks")
        if not isinstance(registry, list) or not isinstance(tasks, dict):
            raise ValueError("historical validation evidence is incoherent")
        expected: dict[tuple[str, Path], str] = {}
        for task_id in completed_tasks:
            if task_id not in task_results:
                raise ValueError("historical validation evidence is incoherent")
            task = tasks.get(task_id)
            child = child_reports.get(task_id)
            if not isinstance(task, dict) or not isinstance(child, dict):
                raise ValueError("historical validation evidence is incoherent")
            batches = task.get("validation_batches")
            if not isinstance(batches, list):
                raise ValueError("historical validation evidence is incoherent")
            workflow_id = task.get("workflow_id")
            reference_head = task.get("reference_head")
            checkpoint = task.get("checkpoint")
            if not all(isinstance(value, str) and value for value in (workflow_id, reference_head, checkpoint)):
                raise ValueError("historical validation evidence is incoherent")
            child_batches = [step.get("multi_component_batch") for step in child.get("steps", [])
                             if isinstance(step, dict) and isinstance(step.get("multi_component_batch"), dict)]
            child_checkpoint = child.get("checkpoint")
            if (batches != child_batches or not isinstance(child_checkpoint, dict) or
                    child_checkpoint.get("commit_hash") != checkpoint or
                    child_checkpoint.get("parent_commit") != reference_head or
                    child_checkpoint.get("branch") != getattr(workspace, "workspace_branch", None)):
                raise ValueError("historical validation evidence is incoherent")
            iterations: set[int] = set()
            for batch in batches:
                if not isinstance(batch, dict) or batch.get("task_id") != task_id or batch.get("workflow_id") != workflow_id:
                    raise ValueError("historical validation evidence is incoherent")
                iteration = batch.get("iteration")
                if not isinstance(iteration, int) or iteration < 1 or iteration in iterations:
                    raise ValueError("historical validation evidence is incoherent")
                iterations.add(iteration)
                if (batch.get("head") != reference_head or
                        batch.get("branch") != getattr(workspace, "workspace_branch", None) or
                        not isinstance(batch.get("results"), list)):
                    raise ValueError("historical validation evidence is incoherent")
                for evidence in batch["results"]:
                    if not isinstance(evidence, dict):
                        raise ValueError("historical validation evidence is incoherent")
                    embedded = evidence.get("report")
                    report_path = evidence.get("report_path")
                    digest = evidence.get("report_sha256")
                    if not isinstance(embedded, dict) or not isinstance(report_path, str) or not isinstance(digest, str):
                        raise ValueError("historical validation evidence is incoherent")
                    run_id = embedded.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        raise ValueError("historical validation evidence is incoherent")
                    try:
                        path = Path(report_path).resolve(strict=True)
                        durable = _load_json(path)
                    except (OSError, ValueError):
                        raise ValueError("historical validation evidence is incoherent") from None
                    if (path.name != "report.json" or path.parent.name != run_id or
                            hashlib.sha256(path.read_bytes()).hexdigest() != digest or
                            any(durable.get(key) != value for key, value in embedded.items())):
                        raise ValueError("historical validation evidence is incoherent")
                    key = (run_id, path)
                    if key in expected:
                        raise ValueError("historical validation evidence is incoherent")
                    expected[key] = task_id
            if iterations != set(range(1, len(iterations) + 1)):
                raise ValueError("historical validation evidence is incoherent")
        observed: dict[tuple[str, Path], str] = {}
        for item in registry:
            if not isinstance(item, dict) or not isinstance(item.get("run_id"), str) or not isinstance(item.get("report_path"), str):
                raise ValueError("historical validation evidence is incoherent")
            try:
                key = (item["run_id"], Path(item["report_path"]).resolve(strict=True))
            except OSError:
                raise ValueError("historical validation evidence is incoherent") from None
            task_id = item.get("task_id")
            if task_id == "__global__":
                continue
            if not isinstance(task_id, str) or task_id not in completed_tasks or key in observed:
                raise ValueError("historical validation evidence is incoherent")
            observed[key] = task_id
        if observed != expected:
            raise ValueError("historical validation evidence is incoherent")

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
    def _validate_global_test_evidence(test_report: TestReport | ValidationBatch, saved: dict[str, object], expected_fingerprint: str,
                                       state: dict[str, object], workspace: Path) -> None:
        if isinstance(test_report, ValidationBatch):
            components = components_from_json(workspace, state.get("components"))
            scope = MultiComponentTaskScope(str(saved.get("plan_id", "")), "__global__",
                str(state.get("components_fingerprint", "")), "project", (),
                tuple(ComponentValidation.from_component(item) for item in components))
            if (test_report.project_fingerprint != expected_fingerprint or test_report.status is not TestStatus.PASSED or
                    not test_report.has_effective_validation or not test_report.coherent(scope, workspace)):
                raise ValueError("global multi-component test evidence is incoherent")
            return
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
                   timeout_override: float | None = None, *, state: dict[str, object] | None = None,
                   integrity_snapshot: dict[str, object] | None = None,
                   original_project: Path | None = None) -> TestReport | ValidationBatch:
        if saved.get("test_preset") == "multi-component":
            if state is None or not isinstance(state.get("components"), list):
                raise ValueError("multi-component configuration is unavailable")
            components = components_from_json(workspace, state["components"])
            scope = MultiComponentTaskScope(str(saved.get("plan_id", "")), "__global__",
                str(state.get("components_fingerprint", "")), "project", (),
                tuple(ComponentValidation.from_component(item) for item in components))
            before = project_fingerprint(workspace); results=[]; unexecuted=[]
            prior = state.get("validation_evidence_registry", [])
            if not isinstance(prior, list):
                raise ValueError("multi-component validation evidence registry is incoherent")
            seen = {(item.get("run_id"), item.get("report_path")) for item in prior if isinstance(item, dict)}
            timeout = timeout_override if timeout_override is not None else float(saved.get("test_timeout_seconds", 300.0))
            import time
            deadline=time.monotonic()+timeout
            for index, component in enumerate(scope.validations):
                if (integrity_snapshot is not None and original_project is not None and
                        _global_integrity_snapshot(workspace, original_project, state) != integrity_snapshot):
                    unexecuted.extend((item.identifier, "project integrity changed during global validation")
                                      for item in scope.validations[index:]); break
                remaining=deadline-time.monotonic()
                if remaining <= 0:
                    unexecuted.extend((item.identifier, "global validation deadline reached") for item in scope.validations[index:]); break
                target=resolve_component_path(workspace, component.path)
                if component.test_backend == "local":
                    if not allow_local: raise ValueError("local global tests require --allow-local-test-execution")
                    report=self._tests.run_preset(target,component.test_preset,allow_local_execution=True,timeout_seconds=remaining)
                else:
                    if not allow_docker: raise ValueError("Docker global tests require --allow-docker-test-execution")
                    from .docker_runner import DockerOptions
                    report=self._tests.run_preset(target,component.test_preset,allow_local_execution=False,timeout_seconds=remaining,backend="docker",docker_options=DockerOptions(component.docker_image or "",component.docker_memory or "512m",component.docker_cpus or "1",component.docker_pids_limit or 128),allow_docker_execution=True,laravel_database_engine=component.laravel_database_engine or "sqlite",mysql_image=component.mysql_image)
                if (integrity_snapshot is not None and original_project is not None and
                        _global_integrity_snapshot(workspace, original_project, state) != integrity_snapshot):
                    unexecuted.append((component.identifier, "project integrity changed during global validation"))
                    unexecuted.extend((item.identifier, "not executed after integrity failure") for item in scope.validations[index+1:])
                    break
                evidence = ComponentValidationEvidence(component.identifier,component.path,project_fingerprint(target),report)
                identities = state.get("component_image_identities")
                expected_image = identities.get(component.identifier) if isinstance(identities, dict) else None
                mysql_identities = state.get("component_mysql_image_identities")
                expected_mysql = mysql_identities.get(component.identifier) if isinstance(mysql_identities, dict) else None
                valid_mysql_identity = (isinstance(expected_mysql, (list, tuple)) and len(expected_mysql) == 2 and
                                        all(isinstance(item, str) and item for item in expected_mysql))
                if component.laravel_database_engine == "mysql" and isinstance(mysql_identities, dict) and not valid_mysql_identity:
                    unexecuted.append((component.identifier, "persisted MySQL service image identity is incoherent"))
                    unexecuted.extend((item.identifier, "not executed after evidence integrity failure") for item in scope.validations[index+1:])
                    break
                if (valid_mysql_identity and isinstance(expected_image, str) and expected_mysql[1] != expected_image):
                    unexecuted.append((component.identifier, "persisted MySQL client image identity is incoherent"))
                    unexecuted.extend((item.identifier, "not executed after evidence integrity failure") for item in scope.validations[index+1:])
                    break
                expected_mysql_image = expected_mysql[0] if valid_mysql_identity else None
                if not evidence.provenance_coherent(component, workspace,
                                                   expected_image if isinstance(expected_image, str) else None,
                                                   expected_mysql_image):
                    unexecuted.append((component.identifier,"incoherent TestRunner validation evidence"))
                    unexecuted.extend((item.identifier,"not executed after evidence integrity failure") for item in scope.validations[index+1:])
                    break
                reference = (report.run_id, str(report.paths.report.resolve()))
                if reference in seen or any(reference[0] == item[0] or reference[1] == item[1] for item in seen):
                    unexecuted.append((component.identifier,"TestRunner validation evidence was already used"))
                    unexecuted.extend((item.identifier,"not executed after evidence reuse") for item in scope.validations[index+1:])
                    break
                seen.add(reference)
                results.append(evidence)
                if report.status in {TestStatus.ERROR,TestStatus.TIMEOUT,TestStatus.UNVERIFIED}:
                    unexecuted.extend((item.identifier,"not executed after technical validation failure") for item in scope.validations[index+1:]); break
            from .orchestrator import _git_text
            return ValidationBatch(scope.plan_id,"__global__",scope.components_fingerprint,before,tuple(item.identifier for item in scope.validations),tuple(results),tuple(unexecuted),f"global-validation-{uuid.uuid4().hex}",1,git_head(workspace),_git_text(workspace,"branch","--show-current"),tuple(sorted((state.get("component_image_identities") or {}).items())) if isinstance(state.get("component_image_identities"),dict) else ())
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
                                          docker_options=DockerOptions(str(saved.get("docker_image") or "")), allow_docker_execution=True,
                                          laravel_database_engine=str(saved.get("laravel_database_engine", "sqlite")),
                                          mysql_image=saved.get("mysql_image") if isinstance(saved.get("mysql_image"), str) else None)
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


def _register_global_validation_evidence(state: dict[str, object], batch: ValidationBatch) -> None:
    """Append official global evidence without overwriting task evidence."""
    registry = state.get("validation_evidence_registry", [])
    if not isinstance(registry, list):
        raise ValueError("multi-component validation evidence registry is incoherent")
    seen = {(item.get("run_id"), item.get("report_path")) for item in registry if isinstance(item, dict)}
    additions: list[dict[str, object]] = []
    for row in batch.results:
        item = {"run_id": row.report.run_id, "report_path": str(row.report.paths.report.resolve()),
                "report_sha256": row.report_sha256, "component_id": row.component_id,
                "workflow_id": batch.workflow_id, "iteration": batch.iteration, "task_id": batch.task_id}
        key = (item["run_id"], item["report_path"])
        if key in seen or any(key[0] == old[0] or key[1] == old[1] for old in seen):
            raise ValueError("global validation evidence was already used in this Project Run")
        seen.add(key); additions.append(item)
    state["validation_evidence_registry"] = [*registry, *additions]


def _global_integrity_snapshot(worktree: Path, original: Path, state: dict[str, object]) -> dict[str, object]:
    """Capture every durable boundary that global validation must not alter."""
    def git_value(path: Path, *arguments: str) -> str:
        completed = subprocess.run(["git", "-C", str(path), *arguments], text=True, encoding="utf-8",
                                   capture_output=True, check=True)
        return completed.stdout
    protected = {**_child_protected_artifacts(state), **_worktree_artifacts_from_state(state)}
    try:
        artifacts = {path: _sha256(Path(path)) for path in protected}
    except OSError as exc:
        raise ValueError("protected artifact changed during global validation") from exc
    return {"worktree_head": git_head(worktree), "worktree_branch": git_value(worktree, "branch", "--show-current"),
            "worktree_index": hashlib.sha256(git_value(worktree, "ls-files", "--stage", "-z").encode()).hexdigest(),
            "worktree_status": git_value(worktree, "status", "--porcelain"),
            "worktree_fingerprint": project_fingerprint(worktree), "original_head": git_head(original),
            "original_branch": git_value(original, "branch", "--show-current"),
            "original_index": hashlib.sha256(git_value(original, "ls-files", "--stage", "-z").encode()).hexdigest(),
            "original_status": git_value(original, "status", "--porcelain"),
            "original_fingerprint": project_fingerprint(original), "artifacts": artifacts}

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
