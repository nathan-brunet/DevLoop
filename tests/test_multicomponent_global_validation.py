from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Callable

from devloop.agents.developer import DeveloperReport, DeveloperRun
from devloop.agents.global_reviewer import (GlobalReviewerReport, GlobalReviewerRun,
                                             RequirementAssessment)
from devloop.agents.reviewer import ReviewCriterion, ReviewerReport, ReviewerRun
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.orchestrator import Orchestrator
from devloop.planning import (MULTICOMPONENT_PLAN_FORMAT_VERSION, PlanStore, load_specification,
                              plan_from_json, plan_json, project_fingerprint as plan_fingerprint,
                              validate_plan, validation_json)
from devloop.project_global_review import ProjectGlobalReviewer
from devloop.project_global_review import _multi_component_global_evidence_is_coherent
from devloop.project_orchestrator import (ProjectFinalValidationDependencies,
                                          ProjectOrchestrator, ProjectRunConfig)
from devloop.project_validation import ProjectValidator
from devloop.task_generator import TaskGenerator
from devloop.test_runner import TestReport, TestRunPaths, TestRunner, TestStatus, project_fingerprint
from devloop.workspace import WorkspaceManager
from devloop.multicomponent_execution import ComponentValidation, ComponentValidationEvidence
from devloop.project_config import ProjectComponent


def _persist(report: TestReport) -> None:
    TestRunner._persist(report, "Ran 1 test\nOK\n", "")


class MultiComponentGlobalValidationTests(unittest.TestCase):
    def test_rejects_passed_report_without_effective_validation_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root / "api").mkdir(); (root / "api" / "a.py").write_text("x=1\n", encoding="utf-8")
            run = root / "run"; run.mkdir()
            paths = TestRunPaths(run, run / "stdout.log", run / "stderr.log", run / "report.json")
            report = TestReport(TestStatus.PASSED, ("python",), 0, 0.1, 0, paths.stdout_log, paths.stderr_log, None,
                                "run", project_fingerprint(root / "api"), paths, technical_profile="python-unittest",
                                evidence_kind="unittest-text", controls_executed=1)
            _persist(report)
            component = ComponentValidation.from_component(ProjectComponent("api", "api", "python-unittest", "local", None, None, None, None, None, None, ()))
            evidence = ComponentValidationEvidence("api", "api", project_fingerprint(root / "api"), report)
            self.assertTrue(evidence.provenance_coherent(component, root))
            self.assertFalse(report.has_effective_validation)

    def test_accepts_real_test_runner_persistence_format(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); component = root / "api"; (component / "tests").mkdir(parents=True)
            (component / "tests" / "test_sample.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
            for arguments in (("init",), ("config", "user.email", "test@example.invalid"),
                              ("config", "user.name", "Test"), ("add", "."), ("commit", "-m", "initial")):
                subprocess.run(["git", "-C", str(component), *arguments], check=True, capture_output=True)
            report = TestRunner(runs_dir=root / "runs").run_preset(component, "python-unittest", allow_local_execution=True)
            state = {"components": [{"id": "api", "path": "api", "test_preset": "python-unittest", "test_backend": "local", "depends_on": []}], "components_fingerprint": "f" * 64}
            payload = {"kind": "devloop-multi-component-validation-batch-v1", "plan_id": "plan", "task_id": "__global__", "components_fingerprint": "f" * 64, "worktree_fingerprint": project_fingerprint(root), "expected_components": ["api"], "status": "passed", "unexecuted": [], "results": [{"component_id": "api", "path": "api", "component_fingerprint": project_fingerprint(component), "report": report.as_evidence(), "report_path": str(report.paths.report), "report_sha256": __import__("hashlib").sha256(report.paths.report.read_bytes()).hexdigest()}]}
            self.assertTrue(_multi_component_global_evidence_is_coherent(payload, state, {"plan_id": "plan"}, root))

    def test_rejects_empty_global_component_result(self) -> None:
        """``results=[{}]`` is never a substitute for durable TestRunner proof."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root / "api").mkdir()
            (root / "api" / "test.py").write_text("x = 1\n", encoding="utf-8")
            state = {"components": [{"id": "api", "path": "api", "test_preset": "python-unittest",
                                     "test_backend": "local", "depends_on": []}],
                     "components_fingerprint": "f" * 64}
            saved = {"plan_id": "plan"}
            payload = {"kind": "devloop-multi-component-validation-batch-v1", "plan_id": "plan",
                       "task_id": "__global__", "components_fingerprint": "f" * 64,
                       "worktree_fingerprint": project_fingerprint(root), "expected_components": ["api"],
                       "status": "passed", "results": [{}], "unexecuted": []}
            self.assertFalse(_multi_component_global_evidence_is_coherent(payload, state, saved, root))

    def _run_nominal_scenario(
            self,
            test_runner_failure: Callable[[int, Path, str], bool] | None = None,
            global_report: GlobalReviewerReport | None = None,
            post_execution: Callable[[ProjectValidator, object, list[tuple[str, str]]], None] | None = None,
            before_global_validation: Callable[[Path, list[tuple[str, str]]], None] | None = None,
            task_review_mutation: Callable[[object, Path], None] | None = None,
            global_review_mutation: Callable[[Path], None] | None = None,
            initial_max_agent_calls: int = 20,
            resume_max_agent_calls: int | None = None,
            before_resume: Callable[[object, dict[str, object], ProjectOrchestrator], None] | None = None,
            tasks_only: bool = False,
            expected_resume_error: str | None = None,
            interrupt_after_task: str | None = None,
            interrupt_after_registered_task: str | None = None,
    ) -> tuple[object, dict[str, object], int, int]:
        """The actual project, child and final-validation paths form one run."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            (project / "api" / "tests").mkdir(parents=True)
            (project / "ui").mkdir()
            (project / "PROJECT.md").write_text("# Projet multi-composants\n", encoding="utf-8")
            (project / "api" / "tests" / "test_base.py").write_text("# protégé\n", encoding="utf-8")
            (project / "ui" / "index.html").write_text("<!doctype html>\n", encoding="utf-8")

            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(project), *args], text=True, encoding="utf-8",
                                      capture_output=True, check=True).stdout.strip()

            git("init"); git("config", "user.email", "test@example.invalid"); git("config", "user.name", "Test")
            git("add", "."); git("commit", "-m", "initial")
            original_head = git("rev-parse", "HEAD")
            original_fingerprint = project_fingerprint(project)

            store = PlanStore(root / "plans")
            components = [
                {"id": "api", "path": "api", "test_preset": "python-unittest", "test_backend": "local", "depends_on": []},
                {"id": "ui", "path": "ui", "test_preset": "web-static", "test_backend": "local", "depends_on": []},
            ]
            from devloop.planning import _hash_json
            paths = store.create(load_specification(project / "PROJECT.md"), project, original_head,
                                 plan_fingerprint(project), {"format_version": MULTICOMPONENT_PLAN_FORMAT_VERSION,
                                 "multi_component": True, "components": components,
                                 "components_fingerprint": _hash_json(components)})
            payload = {"project_name": "x", "summary": "x", "objectives": ["x"], "architecture": "x",
                       "technologies": ["x"], "decisions": [],
                       "requirements": [{"id": "REQ-1", "text": "x", "source": "spec"}], "assumptions": [],
                       "blocking_questions": [], "risks": [], "validation_strategy": "x", "tasks": [
                       {"id": "TASK-1", "title": "API", "description": "x", "objective": "x", "scope": ["api"],
                        "scope_kind": "components", "component_ids": ["api"], "requirement_ids": ["REQ-1"],
                        "dependencies": [], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                       {"id": "TASK-2", "title": "UI", "description": "x", "objective": "x", "scope": ["ui"],
                        "scope_kind": "components", "component_ids": ["ui"], "requirement_ids": ["REQ-1"],
                        "dependencies": ["TASK-1"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                       {"id": "TASK-3", "title": "Contrat", "description": "x", "objective": "x", "scope": ["api", "ui"],
                        "scope_kind": "components", "component_ids": ["api", "ui"], "requirement_ids": ["REQ-1"],
                        "dependencies": ["TASK-2"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                       {"id": "TASK-4", "title": "Documentation", "description": "x", "objective": "x", "scope": ["NOTES.md"],
                        "scope_kind": "project", "component_ids": [], "requirement_ids": ["REQ-1"],
                        "dependencies": ["TASK-3"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"}]}
            plan = plan_from_json(payload)
            store.write(paths.plan, plan_json(plan))
            store.write(paths.validation, validation_json(validate_plan(plan, component_ids=("api", "ui"),
                                                                      require_component_attributions=True)))
            store.write(paths.report, {"status": "valid"})
            TaskGenerator(plans_dir=store.root).generate(paths.directory.name)

            agent_calls: list[str] = []
            def codex(name: str) -> CodexRunResult:
                agent_calls.append(name)
                run = root / "agents" / name
                run.mkdir(parents=True, exist_ok=True)
                run_paths = RunPaths(run, run / "prompt", run / "events", run / "stderr", run / "response", run / "metadata")
                return CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, run_paths,
                                      usage=CodexUsage(input_tokens=1, output_tokens=1))

            class Developer:
                def implement(self, task, worktree, **kwargs):
                    if task.identifier == "TASK-1":
                        Path(worktree, "api", "feature.py").write_text("value = 1\n", encoding="utf-8")
                    elif task.identifier == "TASK-2":
                        Path(worktree, "ui", "feature.js").write_text("export const value = 2\n", encoding="utf-8")
                    elif task.identifier == "TASK-3":
                        Path(worktree, "api", "contract.py").write_text("contract = True\n", encoding="utf-8")
                        Path(worktree, "ui", "contract.js").write_text("export const contract = true\n", encoding="utf-8")
                    else:
                        Path(worktree, "NOTES.md").write_text("transverse\n", encoding="utf-8")
                    return DeveloperRun(codex("developer-" + task.identifier),
                                        DeveloperReport("implemented", "ok", (), (), (), ()))

                def _correct_controlled(self, task, problems, worktree, **kwargs):
                    Path(worktree, "ui", "contract.js").write_text("export const contract = 'fixed'\n", encoding="utf-8")
                    return DeveloperRun(codex("correct-" + task.identifier),
                                        DeveloperReport("implemented", "fixed", (), (), (), ()))

            class Tests:
                def __init__(self) -> None:
                    self.calls: list[tuple[str, str]] = []

                def run_preset(self, component, preset, **kwargs):
                    self.calls.append((Path(component).name, preset))
                    number = len(self.calls)
                    run = root / "test-runs" / f"validation-{number:02d}-{Path(component).name}"
                    run.mkdir(parents=True, exist_ok=False)
                    test_paths = TestRunPaths(run, run / "stdout.log", run / "stderr.log", run / "report.json")
                    failed = ((number == 4 and Path(component).name == "ui")
                              or (test_runner_failure is not None
                                  and test_runner_failure(number, Path(component), preset)))
                    is_web = preset == "web-static"
                    report = TestReport(TestStatus.FAILED if failed else TestStatus.PASSED, ("fixed",), 1 if failed else 0,
                                        0.1, None if is_web else 1, test_paths.stdout_log, test_paths.stderr_log,
                                        "simulated frontend failure" if failed else None, run.name,
                                        project_fingerprint(component), test_paths, technical_profile=preset,
                                        evidence_kind="web-static-controls-v1" if is_web else "unittest-text",
                                        controls_executed=1)
                    _persist(report)
                    return report

            class Reviewer:
                def __init__(self) -> None:
                    self.counts: dict[str, int] = {}

                def review(self, task, worktree, **kwargs):
                    count = self.counts.get(task.identifier, 0) + 1
                    self.counts[task.identifier] = count
                    if task_review_mutation is not None:
                        task_review_mutation(task, Path(worktree))
                    criteria = tuple(ReviewCriterion(item.id, "passed", "ok") for item in task.identified_acceptance_criteria)
                    return ReviewerRun(codex(f"reviewer-{task.identifier}-{count}"),
                        ReviewerReport("changes_required" if task.identifier == "TASK-3" and count == 1 else "approved",
                                       "ok", criteria, (), (), (), ()))

            class GlobalAgent:
                calls = 0
                def review(self, worktree, evidence, requirement_ids, **kwargs):
                    self.calls += 1
                    if global_review_mutation is not None:
                        global_review_mutation(Path(worktree))
                    requirements = tuple(RequirementAssessment(identifier, "passed", "evidence") for identifier in requirement_ids)
                    report = global_report or GlobalReviewerReport("approved", "ok", requirements, (), (), (), (), ())
                    return GlobalReviewerRun(codex("global-reviewer"), report)

            tests = Tests()
            validator = ProjectValidator(plans_dir=store.root, project_runs_dir=root / "project-runs",
                                         locks_dir=root / "locks", test_runner=tests)
            if before_global_validation is not None:
                validate_locked = validator.validate_locked

                def validate_locked_with_callback(run_id, *args, **kwargs):
                    before_global_validation(root / "project-runs" / run_id, tests.calls)
                    return validate_locked(run_id, *args, **kwargs)

                validator.validate_locked = validate_locked_with_callback
            global_agent = GlobalAgent()
            reviewer = ProjectGlobalReviewer(global_agent, validator, project_runs_dir=root / "project-runs", locks_dir=root / "locks")
            dependencies = ProjectFinalValidationDependencies(validator, reviewer)
            def factory(manager, runs):
                return Orchestrator(Developer(), Reviewer(), tests, runs_dir=runs, workspace_manager=manager)
            runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=root / "project-runs",
                workspace_manager=WorkspaceManager(workspaces_dir=root / "workspaces"), locks_dir=root / "locks",
                final_validation=dependencies)
            if interrupt_after_task is not None:
                run_task = runner._run_task

                def interrupt_after_checkpoint(config, project_dir, task_path, *args, **kwargs):
                    child_result = run_task(config, project_dir, task_path, *args, **kwargs)
                    if task_path.stem == interrupt_after_task:
                        raise KeyboardInterrupt
                    return child_result

                runner._run_task = interrupt_after_checkpoint
            if interrupt_after_registered_task is not None:
                save_event = runner._save

                def interrupt_after_registration(directory, state, event, **fields):
                    save_event(directory, state, event, **fields)
                    if event == "workflow_identified" and fields.get("task") == interrupt_after_registered_task:
                        raise KeyboardInterrupt

                runner._save = interrupt_after_registration
            result = runner.run(ProjectRunConfig(paths.directory.name, project, "multi-component", True,
                                                  max_agent_calls=initial_max_agent_calls,
                                                  tasks_only=tasks_only, enable_final_validation=not tasks_only))

            if resume_max_agent_calls is not None:
                stopped_state = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
                if before_resume is not None:
                    before_resume(result, stopped_state, runner)
                if expected_resume_error is not None:
                    with self.assertRaisesRegex(ValueError, expected_resume_error):
                        runner.resume(result.run_id, allow_local_test_execution=True,
                                      max_agent_calls=resume_max_agent_calls)
                else:
                    result = runner.resume(result.run_id, allow_local_test_execution=True,
                                           max_agent_calls=resume_max_agent_calls)

            if post_execution is not None:
                post_execution(validator, result, tests.calls)

            if (test_runner_failure is not None or global_report is not None or post_execution is not None or
                    before_global_validation is not None or task_review_mutation is not None or
                    global_review_mutation is not None or resume_max_agent_calls is not None):
                state = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
                return result, state, global_agent.calls, len(tests.calls)

            self.assertEqual(result.status, "succeeded", result.reason)
            self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
            self.assertEqual(len(tests.calls), 10)
            self.assertEqual(tests.calls[:8], [("api", "python-unittest"), ("ui", "web-static"),
                                               ("api", "python-unittest"), ("ui", "web-static"),
                                               ("api", "python-unittest"), ("ui", "web-static"),
                                               ("api", "python-unittest"), ("ui", "web-static")])
            self.assertEqual(tests.calls[8:], [("api", "python-unittest"), ("ui", "web-static")])
            self.assertEqual(global_agent.calls, 1)
            self.assertEqual(len(agent_calls), 11)
            self.assertEqual(git("rev-parse", "HEAD"), original_head)
            self.assertEqual(project_fingerprint(project), original_fingerprint)
            state = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(len([row for row in state["tasks"].values() if row["checkpoint"]]), 4)
            reports = sorted((root / "test-runs").glob("*/report.json"))
            self.assertEqual(len(reports), 10)
            self.assertEqual(len({path.parent.name for path in reports}), 10)
            registry = state["validation_evidence_registry"]
            self.assertEqual(len(registry), 10)
            self.assertEqual(sum(item["task_id"] != "__global__" for item in registry), 8)
            self.assertEqual(sum(item["task_id"] == "__global__" for item in registry), 2)
            self.assertEqual({Path(item["report_path"]).resolve() for item in registry}, {path.resolve() for path in reports})
            self.assertEqual(len({item["run_id"] for item in registry}), 10)
            return result, state, global_agent.calls, len(tests.calls)

    def test_project_run_reaches_succeeded_after_global_validation(self) -> None:
        self._run_nominal_scenario()

    def test_global_validation_failure_prevents_global_review(self) -> None:
        result, state, global_reviewer_calls, _ = self._run_nominal_scenario(
            lambda number, component, preset: number == 10 and component.name == "ui",
        )

        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertNotEqual(result.status, "succeeded")
        self.assertNotEqual(state["status"], "succeeded")
        self.assertEqual(global_reviewer_calls, 0)

    def test_global_validation_stops_between_components_after_worktree_mutation(self) -> None:
        def mutate_after_first_global_component(number: int, component: Path, preset: str) -> bool:
            if number == 9:
                (component.parent / "ui" / "index.html").write_text("<main>mutated</main>\n", encoding="utf-8")
            return False

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            test_runner_failure=mutate_after_first_global_component,
        )

        self.assertEqual((result.status, global_reviewer_calls, technical_validations), ("failed", 0, 9))
        self.assertEqual(state["status"], "failed")
        self.assertIn("modified validated project content", result.reason)

    def test_global_review_refuses_missing_requirement(self) -> None:
        incomplete_report = GlobalReviewerReport("approved", "ok", (), (), (), (), (), ())
        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            global_report=incomplete_report,
        )

        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 1)
        self.assertEqual(result.status, "failed")
        self.assertEqual(state["status"], "failed")
        self.assertIn("requirement", result.reason.lower())

    def test_independent_validation_preserves_official_evidence(self) -> None:
        def validate_independently(validator, result, test_calls) -> None:
            state_path = result.directory / "project-state.json"
            validation_path = result.directory / "global-validation.json"
            review_path = result.directory / "global-review.json"
            official_state = state_path.read_text(encoding="utf-8")
            official_validation = validation_path.read_text(encoding="utf-8")
            official_review = review_path.read_text(encoding="utf-8")
            official_registry = json.loads(official_state)["validation_evidence_registry"]
            official_ids = {item["run_id"] for item in official_registry}

            independent = validator.validate(result.directory.name, allow_local_test_execution=True)

            self.assertEqual(independent.status, "succeeded", independent.reason)
            self.assertEqual(len(test_calls), 12)
            independent_path = result.directory / "global-validation-independent.json"
            self.assertEqual(independent.report_path, independent_path)
            self.assertTrue(independent_path.is_file())
            independent_evidence = json.loads(independent_path.read_text(encoding="utf-8"))["global_tests"]
            independent_ids = {item["report"]["run_id"] for item in independent_evidence["results"]}
            self.assertEqual(len(independent_ids), 2)
            self.assertTrue(independent_ids.isdisjoint(official_ids))
            self.assertEqual(state_path.read_text(encoding="utf-8"), official_state)
            self.assertEqual(validation_path.read_text(encoding="utf-8"), official_validation)
            self.assertEqual(review_path.read_text(encoding="utf-8"), official_review)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["validation_evidence_registry"],
                             official_registry)

        self._run_nominal_scenario(post_execution=validate_independently)

    def test_independent_validation_after_tasks_only_uses_fresh_evidence(self) -> None:
        def validate_independently(validator, result, test_calls) -> None:
            state_path = result.directory / "project-state.json"
            official_state = state_path.read_text(encoding="utf-8")
            registry = json.loads(official_state)["validation_evidence_registry"]
            self.assertFalse((result.directory / "global-validation.json").exists())
            independent = validator.validate(result.directory.name, allow_local_test_execution=True)
            self.assertEqual(independent.status, "succeeded", independent.reason)
            evidence = json.loads(independent.report_path.read_text(encoding="utf-8"))["global_tests"]
            runs = {item["report"]["run_id"] for item in evidence["results"]}
            paths = {item["report_path"] for item in evidence["results"]}
            self.assertTrue(runs.isdisjoint({item["run_id"] for item in registry}))
            self.assertTrue(paths.isdisjoint({item["report_path"] for item in registry}))
            self.assertEqual(state_path.read_text(encoding="utf-8"), official_state)
            self.assertEqual(len(test_calls), 10)

        self._run_nominal_scenario(tasks_only=True, post_execution=validate_independently)

    def test_independent_global_review_after_succeeded_preserves_official_evidence(self) -> None:
        def review_independently(validator, result, test_calls) -> None:
            directory = result.directory
            state_path = directory / "project-state.json"
            official_paths = (directory / "global-validation.json", directory / "global-review.json")
            before_state = state_path.read_bytes()
            before_official = tuple(path.read_bytes() for path in official_paths)

            class Agent:
                def review(self, worktree, evidence, requirement_ids, **kwargs):
                    requirements = tuple(RequirementAssessment(item, "passed", "evidence") for item in requirement_ids)
                    run = directory.parent.parent / "independent-review-agent"; run.mkdir()
                    paths = RunPaths(run, run / "prompt", run / "events", run / "stderr", run / "response", run / "metadata")
                    return GlobalReviewerRun(CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, paths,
                        usage=CodexUsage(input_tokens=1, output_tokens=1)),
                        GlobalReviewerReport("approved", "ok", requirements, (), (), (), (), ()))

            reviewer = ProjectGlobalReviewer(Agent(), validator, project_runs_dir=directory.parent,
                                             locks_dir=directory.parent.parent / "locks")
            independent = reviewer.review(result.run_id, allow_local_test_execution=True)
            self.assertEqual(independent.status, "approved", independent.reason)
            self.assertEqual(independent.report_path.name, "global-review-independent.json")
            self.assertEqual(len(test_calls), 12)
            self.assertEqual(state_path.read_bytes(), before_state)
            self.assertEqual(tuple(path.read_bytes() for path in official_paths), before_official)

        self._run_nominal_scenario(post_execution=review_independently)

    def test_independent_global_review_after_tasks_completed_preserves_state(self) -> None:
        def review_independently(validator, result, test_calls) -> None:
            directory = result.directory; state_path = directory / "project-state.json"
            before_state = state_path.read_bytes()
            self.assertFalse((directory / "global-validation.json").exists())

            class Agent:
                def review(self, worktree, evidence, requirement_ids, **kwargs):
                    requirements = tuple(RequirementAssessment(item, "passed", "evidence") for item in requirement_ids)
                    run = directory.parent.parent / "independent-tasks-agent"; run.mkdir()
                    paths = RunPaths(run, run / "prompt", run / "events", run / "stderr", run / "response", run / "metadata")
                    return GlobalReviewerRun(CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, paths,
                        usage=CodexUsage(input_tokens=1, output_tokens=1)),
                        GlobalReviewerReport("approved", "ok", requirements, (), (), (), (), ()))

            reviewer = ProjectGlobalReviewer(Agent(), validator, project_runs_dir=directory.parent,
                                             locks_dir=directory.parent.parent / "locks")
            independent = reviewer.review(result.run_id, allow_local_test_execution=True)
            self.assertEqual(independent.status, "approved", independent.reason)
            self.assertTrue((directory / "global-validation-independent.json").is_file())
            self.assertTrue((directory / "global-review-independent.json").is_file())
            self.assertEqual(len(test_calls), 10)
            self.assertEqual(state_path.read_bytes(), before_state)

        self._run_nominal_scenario(tasks_only=True, post_execution=review_independently)

    def test_independent_global_review_refuses_changed_official_digest(self) -> None:
        def review_with_changed_official_digest(validator, result, test_calls) -> None:
            directory = result.directory; state_path = directory / "project-state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["final_validation"]["deterministic"]["sha256"] = "0" * 64
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            before_registry = state["validation_evidence_registry"]
            before_budget = state["budget"]
            official_reports = tuple((directory / name).read_bytes()
                                     for name in ("global-validation.json", "global-review.json"))

            class Agent:
                def review(self, *args, **kwargs):
                    raise AssertionError("the semantic reviewer must not run")

            reviewer = ProjectGlobalReviewer(Agent(), validator, project_runs_dir=directory.parent,
                                             locks_dir=directory.parent.parent / "locks")
            independent = reviewer.review(result.run_id, allow_local_test_execution=True)
            self.assertEqual(independent.status, "blocked")
            self.assertIn("incoherent", independent.reason)
            after = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(after["validation_evidence_registry"], before_registry)
            self.assertEqual(after["status"], "succeeded")
            self.assertEqual(after["budget"], before_budget)
            self.assertEqual(tuple((directory / name).read_bytes()
                                   for name in ("global-validation.json", "global-review.json")), official_reports)
            self.assertEqual(len(test_calls), 12)

        self._run_nominal_scenario(post_execution=review_with_changed_official_digest)

    def test_global_validation_refuses_tampered_historical_evidence(self) -> None:
        def tamper_historical_evidence(directory: Path, test_calls: list[tuple[str, str]]) -> None:
            state = json.loads((directory / "project-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["completed"], ["TASK-1", "TASK-2", "TASK-3", "TASK-4"])
            evidence = state["validation_evidence_registry"][0]
            report_path = Path(evidence["report_path"])
            report_path.write_text('{"tampered": true}\n', encoding="utf-8")
            self.assertEqual(len(test_calls), 8)

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            before_global_validation=tamper_historical_evidence,
        )

        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertEqual(technical_validations, 8)
        self.assertEqual(global_reviewer_calls, 0)
        self.assertEqual(result.status, "failed")
        self.assertEqual(state["status"], "failed")
        self.assertIn("historical validation evidence is incoherent", result.reason)

    def test_task_review_mutation_prevents_checkpoint(self) -> None:
        def mutate_task_one(task, worktree: Path) -> None:
            if task.identifier != "TASK-1":
                return
            feature = worktree / "api" / "feature.py"
            feature.write_text("value = 99\n", encoding="utf-8")
            try:
                os.chmod(feature, feature.stat().st_mode ^ stat.S_IXUSR)
            except OSError:
                pass

        result, state, global_reviewer_calls, _ = self._run_nominal_scenario(
            task_review_mutation=mutate_task_one,
        )

        self.assertIsNone(state["tasks"]["TASK-1"].get("checkpoint"))
        self.assertEqual(state["tasks"]["TASK-1"]["status"], "failed")
        self.assertEqual(result.status, "failed")
        self.assertIn("Reviewer was running", result.reason)
        self.assertEqual(global_reviewer_calls, 0)

    def test_global_review_mutation_prevents_success(self) -> None:
        def mutate_during_global_review(worktree: Path) -> None:
            (worktree / "ui" / "index.html").write_text("<main>mutated</main>\n", encoding="utf-8")

        result, state, _, technical_validations = self._run_nominal_scenario(
            global_review_mutation=mutate_during_global_review,
        )

        self.assertEqual(technical_validations, 10)
        self.assertEqual(len([item for item in state["tasks"].values() if item.get("checkpoint")]), 4)
        self.assertEqual(result.status, "failed")
        self.assertIn("changed during global review", result.reason)

    def test_multicomponent_resume_between_tasks(self) -> None:
        preserved: dict[str, object] = {}

        def inspect_stopped_run(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            self.assertEqual(stopped.status, "budget_exhausted")
            self.assertEqual(stopped.completed_tasks, ("TASK-1",))
            self.assertIsNotNone(state["tasks"]["TASK-1"]["checkpoint"])
            self.assertEqual(len(state["validation_evidence_registry"]), 1)
            status = runner.status(stopped.run_id)
            self.assertTrue(status["resume_eligible"], status["resume_reason"])
            preserved.update({"run_id": stopped.run_id, "workspace": state["workspace"],
                              "task": state["tasks"]["TASK-1"],
                              "registry": state["validation_evidence_registry"]})

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=2, resume_max_agent_calls=20, before_resume=inspect_stopped_run,
        )

        self.assertEqual(result.run_id, preserved["run_id"])
        self.assertEqual(state["workspace"], preserved["workspace"])
        self.assertEqual(state["tasks"]["TASK-1"], preserved["task"])
        self.assertEqual(state["validation_evidence_registry"][:1], preserved["registry"])
        self.assertEqual(result.status, "succeeded", result.reason)
        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 1)
        self.assertEqual(state["budget"]["agent_calls"], 11)
        identities = {(item["run_id"], item["report_path"])
                      for item in state["validation_evidence_registry"]}
        self.assertEqual(len(identities), 10)

    def test_multicomponent_resume_tasks_only(self) -> None:
        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=2, resume_max_agent_calls=20, tasks_only=True,
        )

        self.assertEqual(result.status, "tasks_completed")
        self.assertEqual(state["status"], "tasks_completed")
        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertEqual(technical_validations, 8)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_refuses_tampered_history(self) -> None:
        def tamper_history(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            report_path = Path(state["validation_evidence_registry"][0]["report_path"])
            report_path.write_text('{"tampered": true}\n', encoding="utf-8")
            self.assertEqual(stopped.completed_tasks, ("TASK-1",))

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=2, resume_max_agent_calls=20, before_resume=tamper_history,
            expected_resume_error="historical validation evidence is incoherent",
        )

        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(state["completed"], ["TASK-1"])
        self.assertEqual(technical_validations, 1)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_before_global_review(self) -> None:
        preserved: dict[str, object] = {}

        def inspect_global_boundary(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            self.assertEqual(stopped.status, "budget_exhausted")
            self.assertEqual(stopped.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
            self.assertEqual(len([item for item in state["tasks"].values() if item.get("checkpoint")]), 4)
            self.assertEqual(len(state["validation_evidence_registry"]), 10)
            self.assertEqual(state["final_validation"]["phase"], "budget_exhausted")
            self.assertTrue((stopped.directory / "global-validation.json").is_file())
            self.assertTrue(runner.status(stopped.run_id)["resume_eligible"])
            preserved.update({"run_id": stopped.run_id, "workspace": state["workspace"],
                              "validation": (stopped.directory / "global-validation.json").read_bytes(),
                              "registry": state["validation_evidence_registry"]})

        def verify_reused_validation(validator, result, test_calls) -> None:
            self.assertEqual((result.directory / "global-validation.json").read_bytes(), preserved["validation"])

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=10, resume_max_agent_calls=11,
            before_resume=inspect_global_boundary, post_execution=verify_reused_validation,
        )

        self.assertEqual(result.run_id, preserved["run_id"])
        self.assertEqual(state["workspace"], preserved["workspace"])
        self.assertEqual(result.status, "succeeded", result.reason)
        self.assertEqual(state["validation_evidence_registry"], preserved["registry"])
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 1)
        self.assertEqual(state["budget"]["agent_calls"], 11)

    def test_multicomponent_resume_reuses_returned_global_review(self) -> None:
        def mark_returned_review(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            state["status"] = "interrupted"
            state["terminal_status"] = "interrupted"
            state["final_validation"]["phase"] = "review_returned"
            (stopped.directory / "project-state.json").write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertTrue(runner.status(stopped.run_id)["resume_eligible"])

        result, _, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=11, resume_max_agent_calls=12,
            before_resume=mark_returned_review,
        )

        self.assertEqual(result.status, "succeeded")
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 1)

    def test_multicomponent_resume_refuses_ambiguous_global_review_intent(self) -> None:
        def mark_ambiguous_review(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            state["status"] = "interrupted"
            state["terminal_status"] = "interrupted"
            state["final_validation"]["phase"] = "budget_exhausted"
            state["final_validation"]["review"] = {"phase": "intent"}
            (stopped.directory / "project-state.json").write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertFalse(runner.status(stopped.run_id)["resume_eligible"])

        result, _, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=10, resume_max_agent_calls=11,
            before_resume=mark_ambiguous_review,
            expected_resume_error="intent is ambiguous",
        )

        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_refuses_missing_global_evidence(self) -> None:
        def remove_global_evidence(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            (stopped.directory / "global-validation.json").unlink()
            self.assertFalse(runner.status(stopped.run_id)["resume_eligible"])

        result, _, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            initial_max_agent_calls=10, resume_max_agent_calls=11,
            before_resume=remove_global_evidence,
            expected_resume_error="deterministic validation evidence",
        )

        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_reconciles_child_checkpoint(self) -> None:
        def inspect_reconciliation(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            self.assertEqual(stopped.status, "interrupted")
            self.assertEqual(state["completed"], ["TASK-1"])
            self.assertEqual(state["active_task"], "TASK-2")
            workflow_id = state["active_workflow_id"]
            report = json.loads((stopped.directory.parent / "workflows" / workflow_id / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["checkpoint"]["status"], "created")
            status = runner.status(stopped.run_id)
            self.assertTrue(status["checkpoint_reconciliation_eligible"], status["checkpoint_reconciliation_reason"])

        result, state, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            interrupt_after_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
            before_resume=inspect_reconciliation,
        )

        self.assertEqual(result.status, "succeeded", result.reason)
        self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
        self.assertEqual(len([item for item in state["tasks"].values() if item.get("checkpoint")]), 4)
        self.assertEqual(len(state["validation_evidence_registry"]), 10)
        self.assertEqual(technical_validations, 10)
        self.assertEqual(global_reviewer_calls, 1)
        self.assertEqual(state["budget"]["agent_calls"], 11)

    def test_multicomponent_resume_refuses_tampered_child_checkpoint(self) -> None:
        def tamper_checkpoint(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            workflow_id = state["active_workflow_id"]
            report_path = stopped.directory.parent / "workflows" / workflow_id / "report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["checkpoint"]["parent_commit"] = "tampered"
            report_path.write_text(json.dumps(report), encoding="utf-8")
            self.assertFalse(runner.status(stopped.run_id)["checkpoint_reconciliation_eligible"])

        result, _, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            interrupt_after_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
            before_resume=tamper_checkpoint, expected_resume_error="checkpoint",
        )

        self.assertEqual(result.status, "interrupted")
        self.assertEqual(technical_validations, 2)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_refuses_ambiguous_active_child(self) -> None:
        def remove_child_report(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            workflow_id = state["active_workflow_id"]
            (stopped.directory.parent / "workflows" / workflow_id / "report.json").unlink()
            self.assertFalse(runner.status(stopped.run_id)["checkpoint_reconciliation_eligible"])

        result, _, global_reviewer_calls, technical_validations = self._run_nominal_scenario(
            interrupt_after_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
            before_resume=remove_child_report, expected_resume_error="active child workflow",
        )

        self.assertEqual(result.status, "interrupted")
        self.assertEqual(technical_validations, 2)
        self.assertEqual(global_reviewer_calls, 0)

    def test_multicomponent_resume_refuses_tampered_child_validation(self) -> None:
        def tamper_child_report(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            workflow_id = state["active_workflow_id"]
            report = json.loads((stopped.directory.parent / "workflows" / workflow_id / "report.json").read_text(encoding="utf-8"))
            batch = next(step["multi_component_batch"] for step in report["steps"] if "multi_component_batch" in step)
            Path(batch["results"][0]["report_path"]).write_text('{"tampered": true}\n', encoding="utf-8")
            self.assertFalse(runner.status(stopped.run_id)["checkpoint_reconciliation_eligible"])

        result, _, calls, validations = self._run_nominal_scenario(
            interrupt_after_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
            before_resume=tamper_child_report, expected_resume_error="validation evidence",
        )
        self.assertEqual((result.status, calls, validations), ("interrupted", 0, 2))

    def test_multicomponent_reconciliation_refuses_last_batch_content_mismatch(self) -> None:
        def tamper_last_batch(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            workflow_id = state["active_workflow_id"]
            report_path = stopped.directory.parent / "workflows" / workflow_id / "report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            batch = next(step["multi_component_batch"] for step in report["steps"] if "multi_component_batch" in step)
            batch["worktree_fingerprint"] = "0" * 64
            report_path.write_text(json.dumps(report), encoding="utf-8")
            self.assertFalse(runner.status(stopped.run_id)["checkpoint_reconciliation_eligible"])

        result, _, calls, validations = self._run_nominal_scenario(
            interrupt_after_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
            before_resume=tamper_last_batch, expected_resume_error="validation evidence",
        )
        self.assertEqual((result.status, calls, validations), ("interrupted", 0, 2))

    def test_multicomponent_resume_reconciles_registered_child_evidence(self) -> None:
        result, state, calls, validations = self._run_nominal_scenario(
            interrupt_after_registered_task="TASK-2", initial_max_agent_calls=10, resume_max_agent_calls=20,
        )
        identities = {(item["run_id"], item["report_path"]) for item in state["validation_evidence_registry"]}
        self.assertEqual((result.status, calls, validations), ("succeeded", 1, 10))
        self.assertEqual(len(identities), 10)
        self.assertEqual(len([item for item in state["tasks"].values() if item.get("checkpoint")]), 4)
        self.assertEqual(state["budget"]["agent_calls"], 11)

    def test_multicomponent_resume_refuses_tampered_global_registry(self) -> None:
        def tamper_registry(stopped, state: dict[str, object], runner: ProjectOrchestrator) -> None:
            global_row = next(item for item in state["validation_evidence_registry"] if item["task_id"] == "__global__")
            global_row["report_sha256"] = "0" * 64
            (stopped.directory / "project-state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            self.assertFalse(runner.status(stopped.run_id)["resume_eligible"])

        result, _, calls, validations = self._run_nominal_scenario(
            initial_max_agent_calls=10, resume_max_agent_calls=11,
            before_resume=tamper_registry, expected_resume_error="deterministic validation evidence",
        )
        self.assertEqual((result.status, calls, validations), ("budget_exhausted", 0, 10))

