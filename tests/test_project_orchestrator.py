from __future__ import annotations

import json
import hashlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from devloop.agents.developer import DeveloperReport, DeveloperRun
from devloop.agents.reviewer import ReviewCriterion, ReviewIssue, ReviewerReport, ReviewerRun
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.orchestrator import Orchestrator, ProjectLock
from devloop.planning import PlanStore, load_specification, plan_from_json, plan_json, validate_plan, validation_json
from devloop.project_orchestrator import (ProjectFinalValidationDependencies,
                                          ProjectOrchestrator, ProjectRunConfig,
                                          SharedWorkspaceManager, _remaining)
from devloop.project_state import ProjectStateStore
from devloop.project_validation import ProjectValidator
from devloop.project_validation import ProjectValidationResult
from devloop.project_global_review import GlobalReviewResult, ProjectGlobalReviewer
from devloop.agents.global_reviewer import GlobalReviewerReport, GlobalReviewerRun, RequirementAssessment
from devloop.project_context import save as save_context
from devloop.project_config import ProjectComponent
from devloop.task_generator import TaskGenerator
from devloop.test_runner import TestReport, TestRunPaths, TestStatus, project_fingerprint
from devloop.workspace import WorkspaceManager


def plan_payload(ids: list[str]) -> dict[str, object]:
    tasks = []
    for index, task_id in enumerate(ids, 1):
        tasks.append({"id": task_id, "title": f"Task {index}", "description": f"Build {index}",
            "objective": f"Feature {index}", "scope": [f"feature_{index}.py"],
            "requirement_ids": [f"REQ-{index:03d}"], "dependencies": ids[index - 2:index - 1],
            "acceptance_criteria": [f"Feature {index} works."], "constraints": ["standard library"],
            "test_strategy": "python -B -m unittest discover -s tests -v"})
    return {"project_name": "Integration", "summary": "Three increments", "objectives": ["deliver"],
        "architecture": "modules", "technologies": ["Python"], "decisions": ["simple modules"],
        "requirements": [{"id": f"REQ-{i:03d}", "text": f"Feature {i}", "source": "specification"} for i in range(1, len(ids) + 1)],
        "assumptions": [], "blocking_questions": [], "risks": [], "validation_strategy": "unittest", "tasks": tasks}


def codex(root: Path, name: str, status: RunStatus = RunStatus.SUCCEEDED) -> CodexRunResult:
    directory = root / "agent-runs" / name
    directory.mkdir(parents=True, exist_ok=True)
    paths = RunPaths(directory, directory / "prompt", directory / "events", directory / "stderr", directory / "response", directory / "metadata")
    return CodexRunResult(status, None, 0, 0.1, paths, usage=CodexUsage(input_tokens=1, output_tokens=1))


class Developer:
    def __init__(self, root: Path, failure: str | None = None, mutate=None, correction_mutate=None) -> None:
        self.root, self.failure, self.mutate, self.correction_mutate = root, failure, mutate, correction_mutate
        self.calls, self.visible_tests = [], []
        self.contexts = []

    def implement(self, task, project_dir, **kwargs):
        self.calls.append(task.identifier)
        self.contexts.append(kwargs.get("shared_context"))
        if task.identifier == self.failure:
            return DeveloperRun(codex(self.root, task.identifier, RunStatus.CODEX_ERROR), None)
        index = int(task.identifier.rsplit("-", 1)[-1])
        self.visible_tests.append(sorted(p.relative_to(project_dir).as_posix() for p in Path(project_dir, "tests").glob("*.py")) if Path(project_dir, "tests").is_dir() else [])
        Path(project_dir, f"feature_{index}.py").write_text(f"VALUE = {index}\n", encoding="utf-8")
        Path(project_dir, "tests").mkdir(exist_ok=True)
        Path(project_dir, "tests", f"test_feature_{index}.py").write_text(f"# task {index}\n", encoding="utf-8")
        if self.mutate:
            self.mutate(task.identifier, Path(project_dir))
        return DeveloperRun(codex(self.root, task.identifier), DeveloperReport("implemented", f"done {task.identifier}", (f"feature_{index}.py",), (), (), ()))

    def _correct_controlled(self, task, problems, project_dir, **kwargs):
        if self.correction_mutate:
            self.correction_mutate(task.identifier, Path(project_dir))
        return DeveloperRun(codex(self.root, f"correct-{task.identifier}"), DeveloperReport("implemented", "done", (), (), (), ()))


class Tests:
    def __init__(self, root: Path) -> None:
        self.root, self.calls = root, 0

    def run_preset(self, project_dir, preset, **kwargs):
        self.calls += 1
        directory = self.root / f"test-{self.calls}"
        directory.mkdir(exist_ok=True)
        paths = TestRunPaths(directory, directory / "out", directory / "err", directory / "report")
        return TestReport(TestStatus.PASSED, ("python", "-m", "unittest"), 0, 0.1, 1,
            paths.stdout_log, paths.stderr_log, None, directory.name, project_fingerprint(project_dir), paths)


class Reviewer:
    def __init__(self, root: Path, correction_for: str | None = None) -> None:
        self.root, self.correction_for, self.calls = root, correction_for, []
        self.contexts = []

    def review(self, task, project_dir, **kwargs):
        self.calls.append(task.identifier)
        self.contexts.append(kwargs.get("shared_context"))
        if task.identifier == self.correction_for and self.calls.count(task.identifier) == 1:
            issue = ReviewIssue("FIX-1", "error", "implementation", True, "feature.py", "simulated correction", "simulated", "apply correction")
            return ReviewerRun(codex(self.root, f"review-{task.identifier}-retry"), ReviewerReport("changes_required", "fix", (), (issue,), (), (), ()))
        criteria = tuple(ReviewCriterion(item.id, "passed", "simulated") for item in task.identified_acceptance_criteria)
        return ReviewerRun(codex(self.root, f"review-{task.identifier}"), ReviewerReport("approved", "ok", criteria, (), (), (), ()))


class ProjectOrchestratorIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.locks = self.root / "locks"
        (self.project / "PROJECT.md").write_text("# Project\n\nDescription", encoding="utf-8")
        self.git("init")
        self.git("config", "user.email", "tests@example.invalid")
        self.git("config", "user.name", "DevLoop Tests")
        self.git("add", "PROJECT.md")
        self.git("commit", "-m", "initial")
        self.initial = self.git("rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(self.project), *args], text=True, encoding="utf-8", capture_output=True, check=True)
        return result.stdout.strip()

    def prepare(self, ids: list[str], test_preset: str = "python-unittest") -> tuple[PlanStore, str]:
        store = PlanStore(self.root / "plans")
        paths = store.create(load_specification(self.project / "PROJECT.md"), self.project, self.initial, project_fingerprint(self.project), {})
        plan = plan_from_json(plan_payload(ids))
        store.write(paths.plan, plan_json(plan))
        store.write(paths.validation, validation_json(validate_plan(plan)))
        store.write(paths.report, {"status": "valid"})
        config = json.loads(paths.config.read_text(encoding="utf-8"))
        config["test_preset"] = test_preset
        store.write(paths.config, config)
        TaskGenerator(plans_dir=store.root).generate(paths.directory.name)
        self.plan_paths = paths
        return store, paths.directory.name

    def execute(self, ids: list[str], failure: str | None = None, mutate=None, correction_mutate=None, correction_for=None,
                config_kwargs=None, developer_obj=None, reviewer_obj=None, tests_obj=None, orchestrator_type=Orchestrator):
        values = dict(config_kwargs or {})
        test_preset = str(values.pop("test_preset", "python-unittest"))
        store, plan_id = self.prepare(ids, test_preset)
        developer = developer_obj or Developer(self.root, failure, mutate, correction_mutate)
        reviewer, tests = reviewer_obj or Reviewer(self.root, correction_for), tests_obj or Tests(self.root)
        def factory(manager, runs):
            return orchestrator_type(developer, reviewer, tests, runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces"), locks_dir=self.locks)
        return runner.run(ProjectRunConfig(plan_id, self.project, test_preset, allow_local_test_execution=True, **values)), developer

    def project_runner(self, store, developer, reviewer=None, orchestrator_type=Orchestrator,
                       final_validation=None):
        reviewer, tests = reviewer or Reviewer(self.root), Tests(self.root)
        def factory(manager, runs):
            return orchestrator_type(developer, reviewer, tests, runs_dir=runs, workspace_manager=manager)
        return ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces"), locks_dir=self.locks,
            final_validation=final_validation)

    def _multi_component_metadata(self, database_engine: str) -> SimpleNamespace:
        backend = ProjectComponent("backend", "backend", "laravel-api", "docker", "laravel:local",
            "640m", "0.75", 96, database_engine, "mysql:8.4" if database_engine == "mysql" else None, ())
        frontend = ProjectComponent("frontend", "frontend", "react-vite", "docker", "react:local",
            "512m", "1", 128, None, None, ("backend",))
        return SimpleNamespace(multi_component=True, components=(backend, frontend))

    def _multi_component_preflight(self, database_engine: str):
        runner = ProjectOrchestrator(lambda manager, runs: None)
        config = ProjectRunConfig("plan", self.project, "multi-component", allow_docker_test_execution=True,
                                  enable_final_validation=True)
        images = {"laravel:local": "sha256:laravel", "react:local": "sha256:react"}
        verification = lambda options, profile: SimpleNamespace(image_id=images[options.image])
        return runner, config, verification

    def test_multicomponent_preflight_accepts_laravel_sqlite_and_react(self) -> None:
        runner, config, verification = self._multi_component_preflight("sqlite")
        with patch("devloop.docker_runner.DockerRunner.verify", side_effect=verification) as verify:
            images, mysql = runner._validate_authorization(config, self._multi_component_metadata("sqlite"))
        self.assertEqual(images, {"backend": "sha256:laravel", "frontend": "sha256:react"})
        self.assertEqual(mysql, {})
        self.assertEqual(verify.call_count, 2)

    def test_multicomponent_preflight_accepts_laravel_mysql_and_react_distinct_identities(self) -> None:
        runner, config, verification = self._multi_component_preflight("mysql")
        service = SimpleNamespace(mysql_image_id="sha256:mysql", client_image_id="sha256:laravel")
        with (patch("devloop.docker_runner.DockerRunner.verify", side_effect=verification) as verify,
              patch("devloop.docker_services.DockerServiceManager.verify", return_value=service) as service_verify):
            images, mysql = runner._validate_authorization(config, self._multi_component_metadata("mysql"))
        self.assertEqual(images, {"backend": "sha256:laravel", "frontend": "sha256:react"})
        self.assertEqual(mysql, {"backend": ("sha256:mysql", "sha256:laravel")})
        self.assertEqual((verify.call_count, service_verify.call_count), (2, 1))

    def test_multicomponent_preflight_rejects_mysql_client_identity_divergence(self) -> None:
        runner, config, verification = self._multi_component_preflight("mysql")
        service = SimpleNamespace(mysql_image_id="sha256:mysql", client_image_id="sha256:other")
        with (patch("devloop.docker_runner.DockerRunner.verify", side_effect=verification),
              patch("devloop.docker_services.DockerServiceManager.verify", return_value=service)):
            with self.assertRaisesRegex(ValueError, "client image identity"):
                runner._validate_authorization(config, self._multi_component_metadata("mysql"))

    def test_project_budget_is_shared_across_tasks(self) -> None:
        result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"], config_kwargs={"max_agent_calls": 4})
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((result.status, developer.calls), ("budget_exhausted", ["TASK-001", "TASK-002"]))
        self.assertEqual(report["budget"]["agent_calls"], 4)
        self.assertTrue(report["tasks"]["TASK-001"]["checkpoint"])
        self.assertTrue(report["tasks"]["TASK-002"]["checkpoint"])
        self.assertNotIn("TASK-003", report["tasks"])
        with ProjectLock(self.locks, self.project): pass

    def test_project_orchestrator_runs_web_static_docker_controls_without_test_counter(self) -> None:
        class WebTests(Tests):
            def run_preset(inner, project_dir, preset, **kwargs):
                inner.calls += 1
                directory = inner.root / f"web-test-{inner.calls}"; directory.mkdir(exist_ok=True)
                paths = TestRunPaths(directory, directory / "out", directory / "err", directory / "report")
                return TestReport(TestStatus.PASSED, ("docker", "run"), 0, 0.1, None,
                    paths.stdout_log, paths.stderr_log, None, directory.name, project_fingerprint(project_dir), paths,
                    backend="docker", image_identity="sha256:web", snapshot_fingerprint="snapshot", cleanup="removed",
                    technical_profile="web-static", evidence_kind="web-static-controls-v1", controls_executed=1)
        verification = SimpleNamespace(image_id="sha256:web", endpoint="npipe://local")
        with patch("devloop.docker_runner.DockerRunner.verify", return_value=verification):
            result, developer = self.execute(["TASK-001"], tests_obj=WebTests(self.root), config_kwargs={
                "test_preset": "web-static", "test_backend": "docker", "docker_image": "devloop-web-static:local",
                "allow_docker_test_execution": True,
            })

        self.assertEqual(result.status, "succeeded")
        self.assertEqual(developer.calls, ["TASK-001"])
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        workflow_id = report["tasks"]["TASK-001"]["workflow_id"]
        child = json.loads((result.directory.parent / "workflows" / workflow_id / "report.json").read_text(encoding="utf-8"))
        test_step = next(item for item in child["steps"] if item["stage"] == "tests")
        self.assertIsNone(test_step["tests_run"])
        self.assertEqual(test_step["technical_profile"], "web-static")

    def test_project_budget_exhaustion_during_task(self) -> None:
        reviewer = Reviewer(self.root)
        result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"], reviewer_obj=reviewer,
                                         config_kwargs={"max_agent_calls": 3})
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        self.assertEqual(reviewer.calls, ["TASK-001"])
        self.assertIsNone(report["tasks"]["TASK-002"]["checkpoint"])
        self.assertNotIn("TASK-003", report["tasks"])
        self.assertEqual(report["budget"]["agent_calls"], 3)

    def test_remaining_token_limits_are_forwarded(self) -> None:
        seen = []
        class Recording(Orchestrator):
            def run(self, config):
                seen.append((config.max_input_tokens, config.max_output_tokens))
                return super().run(config)
        result, _ = self.execute(["TASK-001", "TASK-002"], config_kwargs={"max_input_tokens": 10, "max_output_tokens": 10}, orchestrator_type=Recording)
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(seen, [(10, 10), (8, 8)])
        self.assertEqual((report["budget"]["input_tokens"], report["budget"]["output_tokens"]), (4, 4))

    def test_failed_or_integrity_violating_developer_is_counted(self) -> None:
        for kind in ("failed", "integrity"):
            with self.subTest(kind=kind):
                def mutate(task_id, workspace):
                    if kind == "integrity" and task_id == "TASK-002":
                        (workspace / "tests" / "test_feature_1.py").write_text("bad\n", encoding="utf-8")
                result, _ = self.execute(["TASK-001", "TASK-002"], "TASK-002" if kind == "failed" else None, mutate=mutate)
                report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(result.status, "failed")
                self.assertEqual(report["budget"]["agent_calls"], 3)
                self.assertIsNone(report["tasks"]["TASK-002"]["checkpoint"])

    def test_unknown_usage_blocks_token_limited_project(self) -> None:
        class UnknownDeveloper(Developer):
            def implement(self, task, project_dir, **kwargs):
                self.calls.append(task.identifier)
                return DeveloperRun(codex(self.root, task.identifier), DeveloperReport("implemented", "done", (), (), (), ()))
        developer = UnknownDeveloper(self.root)
        # Replace the returned usage with unknown counters while retaining real workflow execution.
        original = codex
        # A dedicated instance method avoids any nested Codex invocation.
        def unknown(task, project_dir, **kwargs):
            developer.calls.append(task.identifier)
            run = original(self.root, task.identifier)
            run = CodexRunResult(run.status, run.error_message, run.exit_code, run.duration_seconds, run.paths, usage=CodexUsage())
            return DeveloperRun(run, DeveloperReport("implemented", "done", (), (), (), ()))
        developer.implement = unknown
        result, _ = self.execute(["TASK-001", "TASK-002"], developer_obj=developer, config_kwargs={"max_input_tokens": 10})
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((result.status, developer.calls), ("budget_exhausted", ["TASK-001"]))
        self.assertEqual(report["budget"]["unknown_usage_calls"], 1)

    def test_invalid_child_report_preserves_workflow_identifier(self) -> None:
        class CorruptReport(Orchestrator):
            def run(self, config):
                result = super().run(config)
                result.paths.report.write_text("not-json", encoding="utf-8")
                return result
        result, developer = self.execute(["TASK-001", "TASK-002"], orchestrator_type=CorruptReport)
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(developer.calls, ["TASK-001"])
        self.assertIn("workflow_id", report["tasks"]["TASK-001"])
        self.assertNotIn("TASK-002", report["tasks"])

    def test_three_tasks_create_a_checkpoint_chain_in_one_worktree(self) -> None:
        result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"])
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002", "TASK-003"])
        self.assertEqual(developer.visible_tests, [[], ["tests/test_feature_1.py"], ["tests/test_feature_1.py", "tests/test_feature_2.py"]])
        workspace = result.workspace.workspace_dir
        self.assertEqual(len(list((self.root / "workspaces").iterdir())), 1)
        self.assertTrue(all((workspace / f"feature_{i}.py").is_file() for i in (1, 2, 3)))
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        commits = [report["tasks"][task]["checkpoint"] for task in report["task_order"]]
        self.assertEqual(self.git("rev-parse", "--git-dir"), ".git")
        self.assertFalse((self.project / "feature_1.py").exists())
        self.assertEqual(subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip(), commits[-1])
        for child, parent in zip(commits, [self.initial, *commits[:-1]]):
            actual = subprocess.run(["git", "-C", str(workspace), "rev-parse", f"{child}^"], text=True, capture_output=True, check=True).stdout.strip()
            self.assertEqual(actual, parent)
        self.assertEqual(subprocess.run(["git", "-C", str(workspace), "status", "--porcelain"], text=True, capture_output=True, check=True).stdout, "")

    def test_second_task_can_add_a_test_without_changing_prior_tests(self) -> None:
        result, developer = self.execute(["TASK-001", "TASK-002"])
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(developer.visible_tests[1], ["tests/test_feature_1.py"])
        self.assertTrue((result.workspace.workspace_dir / "tests" / "test_feature_2.py").is_file())

    def test_global_lock_is_held_during_every_task_and_released_after_success(self) -> None:
        def mutate(task_id, workspace):
            with self.assertRaisesRegex(ValueError, "already holds"):
                with ProjectLock(self.locks, self.project):
                    pass
        result, developer = self.execute(["TASK-001", "TASK-002"], mutate=mutate)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        with ProjectLock(self.locks, self.project):
            pass

    def test_global_lock_is_released_after_workflow_failure(self) -> None:
        result, _ = self.execute(["TASK-001", "TASK-002"], "TASK-002")
        self.assertEqual(result.status, "failed")
        with ProjectLock(self.locks, self.project):
            pass

    def test_modifying_or_deleting_prior_test_stops_without_a_checkpoint(self) -> None:
        for operation in ("modify", "delete"):
            with self.subTest(operation=operation):
                def mutate(task_id, workspace):
                    if task_id == "TASK-002":
                        path = workspace / "tests" / "test_feature_1.py"
                        path.write_text("changed\n", encoding="utf-8") if operation == "modify" else path.unlink()
                result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"], mutate=mutate)
                report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(result.status, "failed")
                self.assertEqual(developer.calls, ["TASK-001", "TASK-002"], result.reason)
                self.assertTrue(report["tasks"]["TASK-001"]["checkpoint"])
                self.assertIsNone(report["tasks"]["TASK-002"]["checkpoint"])
                self.assertNotIn("TASK-003", report["tasks"])
                self.assertIn("tests/test_feature_1.py", report["tasks"]["TASK-002"]["violations"])

    def test_correction_cannot_change_prior_test(self) -> None:
        def correction(task_id, workspace):
            if task_id == "TASK-002":
                (workspace / "tests" / "test_feature_1.py").write_text("changed\n", encoding="utf-8")
        result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"], correction_mutate=correction,
                                         correction_for="TASK-002")
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(result.status, "failed")
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        self.assertTrue(report["tasks"]["TASK-001"]["checkpoint"])
        self.assertIsNone(report["tasks"]["TASK-002"]["checkpoint"])
        self.assertNotIn("TASK-003", report["tasks"])
        self.assertIn("tests/test_feature_1.py", report["tasks"]["TASK-002"]["violations"])

    def test_changing_specification_or_generated_artifact_stops_project(self) -> None:
        for kind in ("specification", "document", "manifest"):
            with self.subTest(kind=kind):
                def mutate(task_id, workspace):
                    if task_id == "TASK-001":
                        if kind == "specification":
                            target = self.project / "PROJECT.md"
                        elif kind == "document":
                            target = self.plan_paths.directory / "tasks" / "TASK-001.md"
                        else:
                            target = self.plan_paths.directory / "tasks" / "manifest.json"
                        target.write_text("altered\n", encoding="utf-8")
                result, developer = self.execute(["TASK-001", "TASK-002"], mutate=mutate)
                report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(result.status, "failed")
                self.assertEqual(developer.calls, ["TASK-001"])
                self.assertIsNone(report["tasks"]["TASK-001"]["checkpoint"])
                self.assertNotIn("TASK-002", report["tasks"])
                self.assertTrue(report["violations"] or report["tasks"]["TASK-001"]["violations"])
                if kind == "specification":
                    (self.project / "PROJECT.md").write_text("# Project\n\nDescription", encoding="utf-8")

    def test_second_task_failure_stops_third_and_keeps_first_checkpoint(self) -> None:
        result, developer = self.execute(["TASK-001", "TASK-002", "TASK-003"], "TASK-002")
        self.assertEqual(result.status, "failed")
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["tasks"]["TASK-001"]["checkpoint"])
        self.assertIsNone(report["tasks"]["TASK-002"]["checkpoint"])
        self.assertNotIn("TASK-003", report["tasks"])
        self.assertTrue((result.workspace.workspace_dir / "feature_1.py").is_file())
        self.assertFalse((self.project / "feature_1.py").exists())

    def test_missing_docker_authorization_is_refused_before_prevalidation(self) -> None:
        runner = ProjectOrchestrator(lambda manager, runs: None, plans_dir=self.root / "plans",
            project_runs_dir=self.root / "project-runs")
        with self.assertRaisesRegex(ValueError, "Docker tests"):
            runner.run(ProjectRunConfig("missing", self.project, "python-unittest", test_backend="docker"))

    def test_remaining_budget_and_shared_workspace_target_are_checked(self) -> None:
        self.assertEqual(_remaining(10, 3), 7)
        self.assertEqual(_remaining(2, None), 2)
        self.assertIsNone(_remaining(None, 9))
        info = WorkspaceManager(workspaces_dir=self.root / "other-workspaces").create(self.project, workspace_id="shared")
        manager = SharedWorkspaceManager(info)
        self.assertEqual(manager.create(self.project), info)
        with self.assertRaisesRegex(ValueError, "unexpected"):
            manager.create(self.root / "other")

    def test_project_deadline_is_shared_across_tasks(self) -> None:
        seen = []
        class Recording(Orchestrator):
            def run(self, config):
                seen.append(config.run_timeout_seconds)
                return super().run(config)
        clock = [0.0]
        def tick(): clock[0] += 0.1; return clock[0]
        with patch("devloop.project_orchestrator.time.monotonic", side_effect=tick):
            result, _ = self.execute(["TASK-001", "TASK-002"], orchestrator_type=Recording,
                                     config_kwargs={"project_timeout_seconds": 100.0})
        self.assertEqual(result.status, "succeeded")
        self.assertGreater(seen[0], seen[1])

    def test_remaining_timeout_is_recomputed_before_each_operation(self) -> None:
        class RecordingTests(Tests):
            def __init__(self, root): super().__init__(root); self.timeouts=[]
            def run_preset(self, project_dir, preset, **kwargs): self.timeouts.append(kwargs["timeout_seconds"]); return super().run_preset(project_dir,preset,**kwargs)
        # Real child workflow receives the project remainder; its TestRunner sees a bounded timeout.
        tests = RecordingTests(self.root)
        developer, reviewer = Developer(self.root), Reviewer(self.root)
        store, plan_id = self.prepare(["TASK-001"])
        def factory(manager, runs): return Orchestrator(developer, reviewer, tests, runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root/"project-runs", workspace_manager=WorkspaceManager(workspaces_dir=self.root/"workspaces"), locks_dir=self.locks)
        result = runner.run(ProjectRunConfig(plan_id,self.project,"python-unittest",allow_local_test_execution=True,project_timeout_seconds=5,test_timeout_seconds=20))
        self.assertEqual(result.status,"succeeded"); self.assertLessEqual(tests.timeouts[0],5)

    def test_expired_deadline_prevents_next_operation(self) -> None:
        with patch("devloop.project_orchestrator.time.monotonic", side_effect=[0.0, 0.0, 1.0, 1.0, 1.0]):
            result, developer = self.execute(["TASK-001", "TASK-002"], config_kwargs={"project_timeout_seconds": 1.0})
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(developer.calls, [])
        with ProjectLock(self.locks, self.project): pass

    def test_worktree_specification_cannot_be_modified(self) -> None:
        def mutate(task_id, workspace):
            (workspace / "PROJECT.md").write_text("altered worktree spec\n", encoding="utf-8")
        result, developer = self.execute(["TASK-001", "TASK-002"], mutate=mutate)
        report = json.loads((result.directory / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((result.status, developer.calls), ("failed", ["TASK-001"]))
        self.assertIsNone(report["tasks"]["TASK-001"]["checkpoint"])
        self.assertEqual((self.project / "PROJECT.md").read_text(encoding="utf-8"), "# Project\n\nDescription")

    def test_autocrlf_worktree_specification_uses_its_own_binary_reference(self) -> None:
        self.git("config", "core.autocrlf", "true")
        (self.project / "PROJECT.md").write_bytes(b"# Project\n\nDescription")
        self.git("add", "PROJECT.md"); self.git("commit", "--amend", "--no-edit"); self.initial = self.git("rev-parse", "HEAD")
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(result.directory).load()
        copied = Path(state["workspace"]["directory"]) / "PROJECT.md"
        self.assertIn(b"\r\n", copied.read_bytes())
        self.assertEqual(result.status, "succeeded")
        self.assertNotEqual(state["protected_artifacts"][str((self.project / "PROJECT.md").resolve())],
                            state["worktree_protected_artifacts"][str(copied.resolve())])

    def test_autocrlf_worktree_rejects_real_specification_difference_before_agent(self) -> None:
        self.git("config", "core.autocrlf", "true")
        (self.project / "PROJECT.md").write_bytes(b"# Project\n\nDescription")
        self.git("add", "PROJECT.md"); self.git("commit", "--amend", "--no-edit"); self.initial = self.git("rev-parse", "HEAD")
        store, plan_id = self.prepare(["TASK-001"])
        class AlteringWorkspaceManager:
            def __init__(inner): inner.delegate = WorkspaceManager(workspaces_dir=self.root / "altered-workspaces")
            def create(inner, project, workspace_id=None):
                workspace = inner.delegate.create(project, workspace_id=workspace_id)
                (workspace.workspace_dir / "PROJECT.md").write_text("different content\n", encoding="utf-8")
                return workspace
        developer = Developer(self.root)
        def factory(manager, runs):
            return Orchestrator(developer, Reviewer(self.root), Tests(self.root), runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=AlteringWorkspaceManager(), locks_dir=self.locks)
        result = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual((result.status, developer.calls), ("failed", []))
        self.assertIn("worktree specification differs", result.reason)

    def test_autocrlf_worktree_rejects_later_line_ending_change(self) -> None:
        self.git("config", "core.autocrlf", "true")
        (self.project / "PROJECT.md").write_bytes(b"# Project\n\nDescription")
        self.git("add", "PROJECT.md"); self.git("commit", "--amend", "--no-edit"); self.initial = self.git("rev-parse", "HEAD")
        store, plan_id = self.prepare(["TASK-001"])
        def change_only_endings(task_id, workspace):
            path = workspace / "PROJECT.md"
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        result = self.project_runner(store, Developer(self.root, mutate=change_only_endings)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual(result.status, "failed")
        self.assertIn("PROJECT.md", result.reason)

    def test_autocrlf_reuses_persisted_original_and_worktree_references_on_resume(self) -> None:
        self.git("config", "core.autocrlf", "true")
        (self.project / "PROJECT.md").write_bytes(b"# Project\n\nDescription")
        self.git("add", "PROJECT.md"); self.git("commit", "--amend", "--no-edit"); self.initial = self.git("rev-parse", "HEAD")
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root)
        runner = self.project_runner(store, developer)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        before = ProjectStateStore(stopped.directory).load()
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=4)
        after = ProjectStateStore(resumed.directory).load()
        self.assertEqual((stopped.status, resumed.status), ("budget_exhausted", "succeeded"))
        self.assertEqual(before["protected_artifacts"], after["protected_artifacts"])
        self.assertEqual(before["worktree_protected_artifacts"], after["worktree_protected_artifacts"])

    def test_child_checkpoint_rejects_original_protected_artifact_change(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        def alter_original(task_id, workspace):
            (self.project / "PROJECT.md").write_text("altered original specification\n", encoding="utf-8")
        developer = Developer(self.root, mutate=alter_original)
        result = self.project_runner(store, developer).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(result.directory).load()
        child = json.loads((self.root / "project-runs" / "workflows" /
                            state["tasks"]["TASK-001"]["workflow_id"] / "report.json").read_text(encoding="utf-8"))
        self.assertEqual((result.status, developer.calls), ("failed", ["TASK-001"]))
        self.assertIsNone(state["tasks"]["TASK-001"]["checkpoint"])
        self.assertIsNone(child["checkpoint"])
        self.assertIn(str((self.project / "PROJECT.md").resolve()), child["protected_files_modified"])

    def test_project_rejects_unexpected_workspace_changes(self) -> None:
        for kind in ("head", "file"):
            with self.subTest(kind=kind):
                class Boundary(Orchestrator):
                    def run(inner, config):
                        result = super(Boundary, inner).run(config)
                        if config.task_path.name == "TASK-001.md":
                            if kind == "file": (inner._workspace_manager._workspace.workspace_dir / "outside.py").write_text("x\n")
                            else: subprocess.run(["git", "-C", str(inner._workspace_manager._workspace.workspace_dir), "commit", "--allow-empty", "-m", "outside"], check=True, capture_output=True)
                        return result
                result, developer = self.execute(["TASK-001", "TASK-002"], orchestrator_type=Boundary)
                self.assertEqual(result.status,"failed"); self.assertEqual(developer.calls,["TASK-001"])

    def test_shared_context_reaches_second_developer_and_reviewer(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer, reviewer, tests = Developer(self.root), Reviewer(self.root), Tests(self.root)
        def factory(manager, runs): return Orchestrator(developer, reviewer, tests, runs_dir=runs, workspace_manager=manager)
        result = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root/"project-runs", workspace_manager=WorkspaceManager(workspaces_dir=self.root/"workspaces"), locks_dir=self.locks).run(ProjectRunConfig(plan_id,self.project,"python-unittest",allow_local_test_execution=True))
        self.assertIn("TASK-001", developer.contexts[1]); self.assertIn("TASK-001", reviewer.contexts[1]); self.assertEqual(result.status,"succeeded")

    def test_shared_context_accumulates_only_successful_tasks(self) -> None:
        result, _ = self.execute(["TASK-001", "TASK-002", "TASK-003"], "TASK-003")
        context=json.loads((result.directory/"context.json").read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in context["completed_tasks"]],["TASK-001","TASK-002"])

    def test_shared_context_has_three_checkpoints_after_three_tasks(self) -> None:
        result, _ = self.execute(["TASK-001", "TASK-002", "TASK-003"])
        context=json.loads((result.directory/"context.json").read_text(encoding="utf-8"))
        self.assertEqual(len(context["completed_tasks"]),3); self.assertTrue(all(item["checkpoint"] for item in context["completed_tasks"]))

    def test_shared_context_extracts_real_workflow_report_fields(self) -> None:
        result, _ = self.execute(["TASK-001"])
        context=json.loads((result.directory/"context.json").read_text(encoding="utf-8"))
        task=context["completed_tasks"][0]
        self.assertEqual(task["summary"],"done TASK-001")
        self.assertEqual(task["files"],["feature_1.py"])
        self.assertEqual((task["tests"],task["review"]),("passed","approved"))
        self.assertEqual(context["open_recommendations"],[])

    def test_project_state_identifies_child_before_developer_intervention(self) -> None:
        class StateAwareDeveloper(Developer):
            def implement(inner, task, project_dir, **kwargs):
                state_paths = list((inner.root / "project-runs").glob("*/project-state.json"))
                self.assertEqual(len(state_paths), 1)
                state = ProjectStateStore(state_paths[0].parent).load()
                self.assertEqual(state["active_task"], task.identifier)
                self.assertTrue(state["active_workflow_id"])
                self.assertEqual(state["safe_step"], "child_reserved")
                return super(StateAwareDeveloper, inner).implement(task, project_dir, **kwargs)

        result, _ = self.execute(["TASK-001"], developer_obj=StateAwareDeveloper(self.root))
        self.assertEqual(result.status, "succeeded")

    def test_project_state_accumulates_call_references_checkpoints_and_fingerprints(self) -> None:
        result, _ = self.execute(["TASK-001", "TASK-002", "TASK-003"])
        state = ProjectStateStore(result.directory).load()
        references = state["agent_call_references"]
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(len(references), 6)
        self.assertEqual(len({reference["key"] for reference in references}), 6)
        self.assertEqual(len({reference["workflow_id"] for reference in references}), 3)
        self.assertEqual(len(state["completed"]), 3)
        self.assertTrue(all(state["tasks"][task_id]["checkpoint"] for task_id in state["completed"]))
        self.assertTrue(state["plan_fingerprint"])
        self.assertEqual(len(state["task_fingerprints"]), 3)
        self.assertTrue(state["context_sha256"])

    def test_project_state_keeps_active_child_after_developer_interruption(self) -> None:
        class InterruptedDeveloper(Developer):
            def implement(inner, task, project_dir, **kwargs):
                inner.calls.append(task.identifier)
                raise KeyboardInterrupt

        result, developer = self.execute(["TASK-001", "TASK-002"], developer_obj=InterruptedDeveloper(self.root))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual((result.status, developer.calls), ("interrupted", ["TASK-001"]))
        self.assertEqual(state["active_task"], "TASK-001")
        self.assertTrue(state["active_workflow_id"])
        self.assertEqual(state["safe_step"], "child_returned")
        self.assertEqual(state["completed"], [])

    def test_project_state_keeps_checkpoint_reconciliation_evidence_before_context_finalization(self) -> None:
        with patch("devloop.project_orchestrator.add_completed", side_effect=KeyboardInterrupt):
            result, _ = self.execute(["TASK-001", "TASK-002"])
        state = ProjectStateStore(result.directory).load()
        task = state["tasks"]["TASK-001"]
        self.assertEqual(result.status, "interrupted")
        self.assertEqual(state["safe_step"], "checkpoint_verified")
        self.assertEqual(state["active_task"], "TASK-001")
        self.assertTrue(state["active_workflow_id"])
        self.assertTrue(task["checkpoint"])
        self.assertEqual(state["expected_head"], task["checkpoint"])
        self.assertEqual(state["completed"], [])

    def test_project_resume_between_tasks_keeps_first_checkpoint(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
        developer = Developer(self.root)
        runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        checkpoint = ProjectStateStore(first.directory).load()["tasks"]["TASK-001"]["checkpoint"]
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        self.assertEqual((first.status, resumed.status), ("budget_exhausted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002", "TASK-003"])
        state = ProjectStateStore(first.directory).load()
        self.assertEqual(state["tasks"]["TASK-001"]["checkpoint"], checkpoint)
        self.assertEqual(state["completed"], ["TASK-001", "TASK-002", "TASK-003"])

    def test_project_resume_refuses_externally_changed_worktree(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        (first.workspace.workspace_dir / "outside.py").write_text("outside\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "worktree"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_project_resume_refuses_changed_plan_or_task_document(self) -> None:
        for kind in ("plan", "task"):
            with self.subTest(kind=kind):
                store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer)
                first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
                target = self.plan_paths.plan if kind == "plan" else self.plan_paths.directory / "tasks" / "TASK-002.md"
                target.write_text("altered\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "artifact"):
                    runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)

    def test_project_resume_refuses_incoherent_context(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        (first.directory / "context.json").write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "context"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)

    def test_project_resume_preserves_budget_and_allows_only_increase(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        with self.assertRaisesRegex(ValueError, "increase"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=1)
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        state = ProjectStateStore(first.directory).load()
        self.assertEqual(resumed.status, "succeeded")
        self.assertEqual(state["budget"]["agent_calls"], 4)
        self.assertEqual(len(state["agent_call_references"]), 4)

    def test_project_resume_refuses_active_child_reconciliation(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(first.directory).load(); state["active_task"] = "TASK-002"; state["active_workflow_id"] = "workflow-active"; state["safe_step"] = "child_reserved"; ProjectStateStore(first.directory).save(state)
        with self.assertRaisesRegex(ValueError, "active child"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)

    def test_project_resume_preserves_consumed_project_time(self) -> None:
        seen = []
        class Recording(Orchestrator):
            def run(inner, config):
                seen.append(config.run_timeout_seconds)
                return super(Recording, inner).run(config)
        store, plan_id = self.prepare(["TASK-001", "TASK-002"]); developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=Recording)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2, project_timeout_seconds=100))
        state = ProjectStateStore(first.directory).load(); state["duration_seconds"] = 40.0; ProjectStateStore(first.directory).save(state)
        seen.clear()
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(resumed.status, "succeeded")
        self.assertTrue(seen and seen[0] <= 60.0)

    def test_project_can_resume_twice_after_two_checkpoints_without_double_counting(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003", "TASK-004"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        second = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        final = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=8)
        state = ProjectStateStore(first.directory).load()
        commits = [state["tasks"][task_id]["checkpoint"] for task_id in state["completed"]]
        self.assertEqual((first.status, second.status, final.status), ("budget_exhausted", "budget_exhausted", "succeeded"))
        self.assertEqual(state["budget"]["agent_calls"], 8)
        self.assertEqual(len(state["agent_call_references"]), 8)
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002", "TASK-003", "TASK-004"])
        for child, parent in zip(commits, [self.initial, *commits[:-1]]):
            actual = subprocess.run(["git", "-C", str(final.workspace.workspace_dir), "rev-parse", f"{child}^"], text=True, capture_output=True, check=True).stdout.strip()
            self.assertEqual(actual, parent)

    def test_resumed_last_task_artifact_violation_cannot_succeed(self) -> None:
        class AlterArtifactAfterChild(Orchestrator):
            def run(inner, config):
                result = super(AlterArtifactAfterChild, inner).run(config)
                if config.task_path.name == "TASK-003.md":
                    config.task_path.write_text("altered after child\n", encoding="utf-8")
                return result
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
        developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=AlterArtifactAfterChild)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        self.assertEqual((first.status, resumed.status), ("budget_exhausted", "failed"))
        state = ProjectStateStore(first.directory).load()
        self.assertNotIn("TASK-003", state["completed"])

    def test_project_status_is_read_only_when_task_documents_are_missing(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        missing = self.plan_paths.directory / "tasks" / "TASK-002.md"; missing.unlink()
        before = (first.directory / "project-state.json").read_bytes()
        with patch.object(TaskGenerator, "generate", side_effect=AssertionError("status must not generate tasks")):
            status = runner.status(first.run_id)
        self.assertFalse(status["resume_eligible"])
        self.assertFalse(missing.exists())
        self.assertEqual((first.directory / "project-state.json").read_bytes(), before)

    def test_resume_reloads_state_after_global_lock_acquisition(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        original_enter = ProjectLock.__enter__
        def inject_state(lock):
            lease = original_enter(lock)
            state = ProjectStateStore(first.directory).load()
            state["active_task"] = "TASK-002"; state["active_workflow_id"] = "workflow-after-lock"; state["safe_step"] = "child_reserved"
            ProjectStateStore(first.directory).save(state)
            return lease
        with patch.object(ProjectLock, "__enter__", inject_state):
            with self.assertRaisesRegex(ValueError, "active child"):
                runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_project_resumes_budget_exhausted_child_after_developer_then_reaches_task_three(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3))
        child = ProjectStateStore(first.directory).load()["active_workflow_id"]
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        state = ProjectStateStore(first.directory).load()
        self.assertEqual((first.status, resumed.status), ("budget_exhausted", "succeeded"))
        self.assertTrue(child)
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002", "TASK-003"])
        self.assertEqual(state["completed"], ["TASK-001", "TASK-002", "TASK-003"])
        self.assertEqual(state["budget"]["agent_calls"], 6)

    def test_project_resumes_interrupted_reviewer_without_relaunching_developer(self) -> None:
        class InterruptingReviewer(Reviewer):
            def __init__(inner, root): super().__init__(root); inner.interrupted = False
            def review(inner, task, project_dir, **kwargs):
                if task.identifier == "TASK-002" and not inner.interrupted:
                    inner.interrupted = True; inner.calls.append(task.identifier); raise KeyboardInterrupt
                return super(InterruptingReviewer, inner).review(task, project_dir, **kwargs)
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
        developer, reviewer = Developer(self.root), InterruptingReviewer(self.root)
        runner = self.project_runner(store, developer, reviewer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=8))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=10)
        self.assertEqual((first.status, resumed.status), ("interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002", "TASK-003"])
        self.assertEqual(reviewer.calls, ["TASK-001", "TASK-002", "TASK-002", "TASK-003"])

    def test_project_refuses_ambiguous_interrupted_developer_child(self) -> None:
        class InterruptingDeveloper(Developer):
            def implement(inner, task, project_dir, **kwargs):
                if task.identifier == "TASK-002": raise KeyboardInterrupt
                return super(InterruptingDeveloper, inner).implement(task, project_dir, **kwargs)
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = InterruptingDeveloper(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=6))
        with self.assertRaisesRegex(ValueError, "Developer operation"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=8)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_project_child_direct_v2_resume_remains_refused(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3))
        state = ProjectStateStore(first.directory).load(); workspace = first.workspace
        worker = runner._factory(SharedWorkspaceManager(workspace), runner._runs_dir / "workflows")
        with self.assertRaisesRegex(ValueError, "project child workflows"):
            worker.resume(state["active_workflow_id"], allow_local_test_execution=True, max_agent_calls=3)

    def test_project_child_resume_preserves_context_checkpoints_budget_and_duration(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3))
        before = ProjectStateStore(first.directory).load(); first_checkpoint = before["tasks"]["TASK-001"]["checkpoint"]
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        after = ProjectStateStore(first.directory).load(); context = json.loads((first.directory / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(resumed.status, "succeeded")
        self.assertEqual(after["tasks"]["TASK-001"]["checkpoint"], first_checkpoint)
        self.assertEqual(len(after["agent_call_references"]), 6)
        self.assertEqual(after["budget"]["agent_calls"], 6)
        self.assertEqual([item["id"] for item in context["completed_tasks"]], ["TASK-001", "TASK-002", "TASK-003"])
        self.assertGreaterEqual(after["duration_seconds"], before["duration_seconds"])

    def test_child_resume_uses_prior_child_usage_plus_exact_global_remainder(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        state = ProjectStateStore(first.directory).load()
        self.assertEqual((first.status, resumed.status), ("budget_exhausted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        self.assertEqual(state["budget"]["agent_calls"], 4)

    def test_interrupted_reviewer_child_resumes_without_budget_increase(self) -> None:
        class InterruptingReviewer(Reviewer):
            def __init__(inner, root): super().__init__(root); inner.interrupted = False
            def review(inner, task, project_dir, **kwargs):
                if task.identifier == "TASK-002" and not inner.interrupted:
                    inner.interrupted = True; inner.calls.append(task.identifier); raise KeyboardInterrupt
                return super(InterruptingReviewer, inner).review(task, project_dir, **kwargs)
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer, reviewer = Developer(self.root), InterruptingReviewer(self.root)
        runner = self.project_runner(store, developer, reviewer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=6))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True)
        self.assertEqual((first.status, resumed.status), ("interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])

    def test_child_resume_refuses_incoherent_parent_attachment_or_worktree(self) -> None:
        for kind in ("task", "document", "worktree"):
            with self.subTest(kind=kind):
                store, plan_id = self.prepare(["TASK-001", "TASK-002", "TASK-003"])
                developer = Developer(self.root); runner = self.project_runner(store, developer)
                first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3))
                state = ProjectStateStore(first.directory).load()
                if kind == "task": state["active_task"] = "TASK-003"
                elif kind == "document": state["tasks"]["TASK-002"]["document"] = str(self.plan_paths.directory / "tasks" / "TASK-003.md")
                else: state["workspace"]["directory"] = str(self.root / "wrong-worktree")
                ProjectStateStore(first.directory).save(state)
                expected = "worktree" if kind == "worktree" else "active child"
                with self.assertRaisesRegex(ValueError, expected):
                    runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
                self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])

    def test_resumed_reviewer_receives_context_and_protections_remain_enforced(self) -> None:
        class ContextAndMutationReviewer(Reviewer):
            def __init__(inner, root): super().__init__(root); inner.interrupted = False; inner.contexts = []
            def review(inner, task, project_dir, **kwargs):
                inner.contexts.append(kwargs.get("shared_context"))
                if task.identifier == "TASK-002" and not inner.interrupted:
                    inner.interrupted = True; inner.calls.append(task.identifier); raise KeyboardInterrupt
                if task.identifier == "TASK-002":
                    (Path(project_dir) / "tests" / "test_feature_1.py").write_text("altered\n", encoding="utf-8")
                return super(ContextAndMutationReviewer, inner).review(task, project_dir, **kwargs)
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer, reviewer = Developer(self.root), ContextAndMutationReviewer(self.root)
        runner = self.project_runner(store, developer, reviewer)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=6))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True)
        self.assertEqual((first.status, resumed.status), ("interrupted", "failed"))
        self.assertIn("TASK-001", reviewer.contexts[-1])
        state = ProjectStateStore(first.directory).load()
        self.assertNotIn("TASK-002", state["completed"])

    def test_reconciles_child_checkpoint_lost_before_parent_receives_result(self) -> None:
        class LostResult(Orchestrator):
            def __init__(inner, *args, **kwargs): super().__init__(*args, **kwargs); inner.lost = False
            def run(inner, config):
                result = super(LostResult, inner).run(config)
                if config.task_path.name == "TASK-001.md" and not inner.lost:
                    inner.lost = True; raise KeyboardInterrupt
                return result
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=LostResult)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        state = ProjectStateStore(first.directory).load()
        self.assertEqual((first.status, resumed.status), ("interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        self.assertEqual(state["completed"], ["TASK-001", "TASK-002"])

    def test_reconciles_checkpoint_verified_before_context_save(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        with patch("devloop.project_orchestrator.add_completed", side_effect=KeyboardInterrupt):
            first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        self.assertEqual((first.status, resumed.status), ("interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])

    def test_reconciliation_does_not_duplicate_context_saved_before_parent_finalization(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        original = __import__("devloop.project_orchestrator", fromlist=["save_context"]).save_context
        def interrupt_after_save(directory, context):
            original(directory, context)
            if context.get("completed_tasks"): raise KeyboardInterrupt
        with patch("devloop.project_orchestrator.save_context", side_effect=interrupt_after_save):
            first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=6)
        context = json.loads((first.directory / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(resumed.status, "succeeded")
        self.assertEqual([item["id"] for item in context["completed_tasks"]], ["TASK-001", "TASK-002"])
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])

    def test_reconciliation_refuses_incoherent_child_checkpoint(self) -> None:
        class LostResult(Orchestrator):
            def run(inner, config):
                result = super(LostResult, inner).run(config)
                if config.task_path.name == "TASK-001.md": raise KeyboardInterrupt
                return result
        store, plan_id = self.prepare(["TASK-001"])
        developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=LostResult)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        subprocess.run(["git", "-C", str(first.workspace.workspace_dir), "commit", "--allow-empty", "-m", "outside"], check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_checkpoint_reconciliation_is_idempotent_across_second_interruption(self) -> None:
        class LostFirstResult(Orchestrator):
            def __init__(inner, *args, **kwargs): super().__init__(*args, **kwargs); inner.lost = False
            def run(inner, config):
                result = super(LostFirstResult, inner).run(config)
                if config.task_path.name == "TASK-001.md" and not inner.lost:
                    inner.lost = True; raise KeyboardInterrupt
                return result
        class InterruptSecondReviewer(Reviewer):
            def __init__(inner, root): super().__init__(root); inner.once = False
            def review(inner, task, project_dir, **kwargs):
                if task.identifier == "TASK-002" and not inner.once:
                    inner.once = True; inner.calls.append(task.identifier); raise KeyboardInterrupt
                return super(InterruptSecondReviewer, inner).review(task, project_dir, **kwargs)
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer, reviewer = Developer(self.root), InterruptSecondReviewer(self.root)
        runner = self.project_runner(store, developer, reviewer, orchestrator_type=LostFirstResult)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=6))
        second = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=8)
        final = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=10)
        state = ProjectStateStore(first.directory).load()
        self.assertEqual((first.status, second.status, final.status), ("interrupted", "interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001", "TASK-002"])
        self.assertEqual(len(state["agent_call_references"]), 4)
        self.assertEqual(state["budget"]["agent_calls"], 4)

    def test_checkpoint_reconciliation_refuses_altered_context(self) -> None:
        class LostResult(Orchestrator):
            def run(inner, config):
                result = super(LostResult, inner).run(config)
                raise KeyboardInterrupt
        store, plan_id = self.prepare(["TASK-001"])
        developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=LostResult)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        context_path = first.directory / "context.json"
        context = json.loads(context_path.read_text(encoding="utf-8"))
        context["summary"] = "externally altered historical context"
        context_path.write_text(json.dumps(context), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "context"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_checkpoint_reconciliation_checks_actual_worktree_fingerprint(self) -> None:
        class LostResult(Orchestrator):
            def run(inner, config):
                result = super(LostResult, inner).run(config)
                raise KeyboardInterrupt
        store, plan_id = self.prepare(["TASK-001"])
        developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=LostResult)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(first.directory).load()
        report_path = self.root / "project-runs" / "workflows" / state["active_workflow_id"] / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["final_fingerprint"] = report["checkpoint"]["approved_fingerprint"] = "forged-fingerprint"
        report_path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_reconciles_child_returned_checkpoint_without_agents_or_commit(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        with patch.object(ProjectOrchestrator, "_record_usage", side_effect=KeyboardInterrupt):
            first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(first.directory).load()
        self.assertEqual(state["safe_step"], "child_returned")
        self.assertEqual(hashlib.sha256((first.directory / "context.json").read_bytes()).hexdigest(), state["context_sha256"])
        checkpoint = state["tasks"]["TASK-001"]["checkpoint"]
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
        self.assertEqual((first.status, resumed.status), ("interrupted", "succeeded"))
        self.assertEqual(developer.calls, ["TASK-001"])
        head = subprocess.run(["git", "-C", str(first.workspace.workspace_dir), "rev-parse", "HEAD"],
                              text=True, encoding="utf-8", capture_output=True, check=True).stdout.strip()
        self.assertEqual(head, checkpoint)

    def test_status_and_resume_share_reconciliation_validation_without_writes(self) -> None:
        class LostResult(Orchestrator):
            def run(inner, config):
                result = super(LostResult, inner).run(config)
                raise KeyboardInterrupt
        for kind in ("context", "budget", "artifact", "checkpoint"):
            with self.subTest(kind=kind):
                store, plan_id = self.prepare(["TASK-001"])
                developer = Developer(self.root); runner = self.project_runner(store, developer, orchestrator_type=LostResult)
                first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
                state = ProjectStateStore(first.directory).load()
                if kind == "context":
                    (first.directory / "context.json").write_text('{"completed_tasks":[]}', encoding="utf-8")
                elif kind == "budget":
                    state["budget"]["agent_calls"] = 99; ProjectStateStore(first.directory).save(state)
                elif kind == "artifact":
                    self.plan_paths.plan.write_text("altered", encoding="utf-8")
                else:
                    report_path = self.root / "project-runs" / "workflows" / state["active_workflow_id"] / "report.json"
                    report = json.loads(report_path.read_text(encoding="utf-8")); report["checkpoint"]["parent_commit"] = "bad"
                    report_path.write_text(json.dumps(report), encoding="utf-8")
                before = {path.name: path.read_bytes() for path in first.directory.iterdir() if path.is_file()}
                status = runner.status(first.run_id)
                after = {path.name: path.read_bytes() for path in first.directory.iterdir() if path.is_file()}
                self.assertFalse(status["checkpoint_reconciliation_eligible"])
                self.assertEqual(before, after)
                with self.assertRaises(ValueError):
                    runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=4)
                self.assertEqual(developer.calls, ["TASK-001"])

    def test_project_progress_relays_ordered_child_stages_and_checkpoint(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        messages: list[str] = []
        developer = Developer(self.root)
        def factory(manager, runs):
            return Orchestrator(developer, Reviewer(self.root), Tests(self.root), runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces"), locks_dir=self.locks,
            progress=messages.append)
        result = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual(result.status, "succeeded")
        ordered = ["tâche TASK-001 (1/1) : démarrage", "implementation started", "tests started",
                   "review started", "checkpoint", "projet : succeeded"]
        positions = [next(index for index, message in enumerate(messages) if expected in message) for expected in ordered]
        self.assertEqual(positions, sorted(positions))

    def test_project_progress_reports_resumed_child_and_budget_stop(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        messages: list[str] = []
        developer = Developer(self.root)
        def factory(manager, runs):
            return Orchestrator(developer, Reviewer(self.root), Tests(self.root), runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces"), locks_dir=self.locks,
            progress=messages.append)
        first = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=1))
        resumed = runner.resume(first.run_id, allow_local_test_execution=True, max_agent_calls=2)
        self.assertEqual((first.status, resumed.status), ("budget_exhausted", "succeeded"))
        self.assertTrue(any("budget_exhausted" in message for message in messages))
        self.assertTrue(any("reprise enfant" in message for message in messages))

    def test_project_status_is_readable_while_developer_is_running(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        observed: list[dict[str, object]] = []
        runner: ProjectOrchestrator | None = None
        class InspectingDeveloper(Developer):
            def implement(inner, task, project_dir, **kwargs):
                state_path = next((inner.root / "project-runs").glob("project-*/project-state.json"))
                state = ProjectStateStore(state_path.parent).load()
                observed.append(runner.status(str(state["run_id"])))
                return super().implement(task, project_dir, **kwargs)
        developer = InspectingDeveloper(self.root)
        def factory(manager, runs):
            return Orchestrator(developer, Reviewer(self.root), Tests(self.root), runs_dir=runs, workspace_manager=manager)
        runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=self.root / "project-runs",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces"), locks_dir=self.locks)
        result = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(observed[0]["active_task"], "TASK-001")
        self.assertEqual(observed[0]["status"], "running")

    def test_global_project_validation_accepts_completed_project(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        developer = Developer(self.root); runner = self.project_runner(store, developer)
        completed = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                     test_runner=Tests(self.root))
        result = validator.validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.report["structural_validation"], "passed")
        self.assertEqual(result.report["semantic_validation"], "not_performed")

    def test_global_project_validation_rejects_missing_task_or_child_evidence(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        state = ProjectStateStore(completed.directory).load(); state["completed"] = ["TASK-001"]
        ProjectStateStore(completed.directory).save(state)
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("exactly match", result.reason)

    def test_global_project_validation_rejects_incorrect_final_checkpoint(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(completed.directory).load(); state["expected_head"] = "bad"
        ProjectStateStore(completed.directory).save(state)
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("HEAD", result.reason)

    def test_global_project_validation_records_failed_global_tests(self) -> None:
        class FailingTests(Tests):
            def run_preset(inner, project_dir, preset, **kwargs):
                report = super().run_preset(project_dir, preset, **kwargs)
                return TestReport(TestStatus.FAILED, report.command, 1, report.duration_seconds, report.tests_run,
                    report.stdout_log, report.stderr_log, "simulated global failure", report.run_id,
                    report.project_fingerprint, report.paths)
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=FailingTests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.report["global_tests"]["status"], "failed")

    def test_global_project_validation_rejects_changed_protected_artifact(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.plan_paths.plan.write_text("altered", encoding="utf-8")
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("fingerprint", result.reason)

    def test_global_project_validation_requires_explicit_test_authorization(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        tests = Tests(self.root)
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=tests).validate(completed.run_id)
        self.assertEqual(result.status, "impossible")
        self.assertEqual(tests.calls, 0)
        self.assertIn("allow-local", result.reason)

    def test_global_validation_rejects_task_omitted_from_validated_plan(self) -> None:
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=4))
        state = ProjectStateStore(completed.directory).load(); state["task_order"] = ["TASK-001"]; state["completed"] = ["TASK-001"]
        ProjectStateStore(completed.directory).save(state)
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("exactly match", result.reason)

    def test_global_validation_rejects_incoherent_child_attachment(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(completed.directory).load()
        path = self.root / "project-runs" / "workflows" / state["tasks"]["TASK-001"]["workflow_id"] / "report.json"
        child = json.loads(path.read_text(encoding="utf-8")); child["workspace_dir"] = str(self.root / "wrong")
        path.write_text(json.dumps(child), encoding="utf-8")
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("worktree", result.reason)

    def test_global_validation_rejects_unpassed_reviewer_criterion(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        state = ProjectStateStore(completed.directory).load()
        path = self.root / "project-runs" / "workflows" / state["tasks"]["TASK-001"]["workflow_id"] / "report.json"
        child = json.loads(path.read_text(encoding="utf-8"))
        review = next(row["report"] for row in reversed(child["steps"]) if row["stage"] == "review")
        review["acceptance_criteria"][0]["status"] = "failed"
        path.write_text(json.dumps(child), encoding="utf-8")
        result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                  test_runner=Tests(self.root)).validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status, "impossible")
        self.assertIn("criterion", result.reason)

    def test_global_validation_rejects_incoherent_test_or_fingerprint_proof(self) -> None:
        for kind in ("test", "fingerprint"):
            with self.subTest(kind=kind):
                store, plan_id = self.prepare(["TASK-001"])
                completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
                if kind == "fingerprint":
                    state = ProjectStateStore(completed.directory).load()
                    path = self.root / "project-runs" / "workflows" / state["tasks"]["TASK-001"]["workflow_id"] / "report.json"
                    child = json.loads(path.read_text(encoding="utf-8")); child["checkpoint"]["approved_fingerprint"] = "forged"
                    path.write_text(json.dumps(child), encoding="utf-8")
                    tests = Tests(self.root)
                else:
                    class BadEvidenceTests(Tests):
                        def run_preset(inner, project_dir, preset, **kwargs):
                            report = super().run_preset(project_dir, preset, **kwargs)
                            return TestReport(report.status, report.command, report.exit_code, report.duration_seconds, 0,
                                report.stdout_log, report.stderr_log, report.error_message, report.run_id, "forged", report.paths)
                    tests = BadEvidenceTests(self.root)
                result = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                    test_runner=tests).validate(completed.run_id, allow_local_test_execution=True)
                self.assertEqual(result.status, "impossible")

    def _global_review_runner(self, store, report, mutate=None):
        outer = self
        class FakeGlobalReviewer:
            def __init__(inner): inner.calls = 0; inner.evidence = None
            def review(inner, project, evidence, requirements, **kwargs):
                inner.calls += 1; inner.evidence = evidence
                if mutate: mutate(Path(project))
                return GlobalReviewerRun(codex(outer.root, "global-review"), report)
        agent = FakeGlobalReviewer()
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                     test_runner=Tests(self.root))
        return ProjectGlobalReviewer(agent, validator, project_runs_dir=self.root / "project-runs", locks_dir=self.locks), agent

    @staticmethod
    def _approved_global(requirements, historical=()):
        return GlobalReviewerReport("approved", "approved", tuple(RequirementAssessment(item, "passed", "evidence") for item in requirements),
            (), (), (), tuple(historical), ())

    def test_global_reviewer_approval_receives_original_specification(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        result = reviewer.review(completed.run_id, allow_local_test_execution=True)
        self.assertEqual((result.status, agent.calls), ("approved", 1))
        self.assertIn("# Project", agent.evidence["specification"])
        self.assertEqual(agent.evidence["technical_profile"], {
            "identifier": "python-unittest", "technology": "python", "evidence_kind": "unittest-text",
            "automated_tests": True, "protected_test_roots": ["tests"],
        })
        self.assertEqual(agent.evidence["deterministic_controls"], {
            "verified_by": "DevLoop", "validation_report_verified": True,
            "project_run_id": completed.run_id,
            "expected_head": agent.evidence["deterministic_validation"]["checks"]["checkpoint_head"],
            "global_tests_status": "passed", "test_project_fingerprint_verified": True,
            "checkpoints": [{
                "task_id": "TASK-001", "workflow_id": ProjectStateStore(completed.directory).load()["tasks"]["TASK-001"]["workflow_id"],
                "commit_hash": ProjectStateStore(completed.directory).load()["tasks"]["TASK-001"]["checkpoint"],
                "parent_commit": ProjectStateStore(completed.directory).load()["tasks"]["TASK-001"]["reference_head"],
                "branch": completed.workspace.workspace_branch,
                "created_by": "DevLoop deterministic checkpoint manager", "verified": True,
            }],
        })

    def test_global_reviewer_skips_agent_when_deterministic_validation_fails(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.plan_paths.plan.write_text("altered", encoding="utf-8")
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        result = reviewer.review(completed.run_id, allow_local_test_execution=True)
        self.assertEqual((result.status, agent.calls), ("blocked", 0))

    def test_global_reviewer_refuses_real_worktree_mutation(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        reviewer, _ = self._global_review_runner(store, self._approved_global(("REQ-001",)), lambda path: (path / "during-review.py").write_text("x\n"))
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status, "blocked")

    def test_global_reviewer_refuses_protected_artifact_mutation(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        reviewer, _ = self._global_review_runner(store, self._approved_global(("REQ-001",)), lambda path: self.plan_paths.plan.write_text("changed", encoding="utf-8"))
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status, "blocked")

    def test_global_reviewer_refuses_unsatisfied_requirement_omitted_by_planner(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        report = self._approved_global(("REQ-001",))
        report = GlobalReviewerReport(report.verdict, report.summary, report.requirements, report.blocking_problems, report.non_blocking_problems,
            report.recommendations, report.historical_reassessment, report.limitations, ({"specification_reference":"SPEC-OMITTED","status":"failed","evidence":"absent"},))
        reviewer, _ = self._global_review_runner(store, report)
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status, "changes_required")

    def test_global_reviewer_persists_valid_historical_reassessment(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        context = json.loads((completed.directory / "context.json").read_text(encoding="utf-8")); context["open_problems"]=[{"task":"TASK-001","problem":{"id":"ISSUE-1","blocking":False}}]
        save_context(completed.directory, context); state=ProjectStateStore(completed.directory).load(); state["context_sha256"] = __import__("hashlib").sha256((completed.directory / "context.json").read_bytes()).hexdigest(); ProjectStateStore(completed.directory).save(state)
        reviewer, _ = self._global_review_runner(store, self._approved_global(("REQ-001",), ({"task_id":"TASK-001","problem_id":"ISSUE-1","status":"still_open","evidence":"still observed"},)))
        result=reviewer.review(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.status,"approved"); self.assertIn("\"problem_id\": \"ISSUE-1\"", (result.report_path).read_text(encoding="utf-8"))

    def test_global_reviewer_rejects_incoherent_historical_reassessment(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        context = json.loads((completed.directory / "context.json").read_text(encoding="utf-8")); context["open_problems"]=[{"task":"TASK-001","problem":{"id":"ISSUE-1","blocking":False}}]
        save_context(completed.directory, context); state=ProjectStateStore(completed.directory).load(); state["context_sha256"] = __import__("hashlib").sha256((completed.directory / "context.json").read_bytes()).hexdigest(); ProjectStateStore(completed.directory).save(state)
        reviewer, _ = self._global_review_runner(store, self._approved_global(("REQ-001",), ()))
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status,"blocked")

    def test_independent_review_rechecks_completed_project_after_global_changes_required(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        rejected = GlobalReviewerReport("changes_required", "semantic concern",
            (RequirementAssessment("REQ-001", "passed", "evidence"),), ("semantic concern",), (), (), (), ())
        first_reviewer, first_agent = self._global_review_runner(store, rejected)
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs",
                                     locks_dir=self.locks, test_runner=Tests(self.root))
        runner = self.project_runner(store, Developer(self.root), final_validation=ProjectFinalValidationDependencies(validator, first_reviewer))
        rejected_run = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True,
            max_agent_calls=3, enable_final_validation=True))
        before_state = (rejected_run.directory / "project-state.json").read_bytes()
        before_review = (rejected_run.directory / "global-review.json").read_bytes()
        second_reviewer, second_agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))

        reviewed = second_reviewer.review(rejected_run.run_id, allow_local_test_execution=True)

        self.assertEqual((rejected_run.status, first_agent.calls, reviewed.status, second_agent.calls),
                         ("failed", 1, "approved", 1))
        self.assertEqual((rejected_run.directory / "project-state.json").read_bytes(), before_state)
        self.assertEqual((rejected_run.directory / "global-review.json").read_bytes(), before_review)
        self.assertTrue((rejected_run.directory / "global-validation-independent.json").is_file())
        self.assertTrue((rejected_run.directory / "global-review-independent.json").is_file())

    def test_independent_review_refuses_incomplete_or_altered_project_before_agent(self) -> None:
        for kind, expected in (("incomplete", "project run is not a completed success"),
                               ("altered", "project plan fingerprint changed")):
            with self.subTest(kind=kind):
                store, plan_id = self.prepare(["TASK-001"])
                if kind == "incomplete":
                    result = self.project_runner(store, Developer(self.root)).run(
                        ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=1))
                else:
                    result = self.project_runner(store, Developer(self.root)).run(
                        ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
                    self.plan_paths.plan.write_text("altered", encoding="utf-8")
                reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))

                review = reviewer.review(result.run_id, allow_local_test_execution=True)

                self.assertEqual((review.status, agent.calls), ("blocked", 0))
                self.assertEqual(review.reason, expected)

    def test_project_orchestrator_injects_final_validation_dependencies(self) -> None:
        class SimulatedValidator:
            def validate_locked(self, *args, **kwargs):
                raise AssertionError("must not be called during 7.3.1")
        class SimulatedReviewer:
            def review_locked(self, *args, **kwargs):
                raise AssertionError("must not be called during 7.3.1")
        dependencies = ProjectFinalValidationDependencies(SimulatedValidator(), SimulatedReviewer())
        store, _ = self.prepare(["TASK-001"])
        runner = self.project_runner(store, Developer(self.root), final_validation=dependencies)
        self.assertIs(runner.final_validation, dependencies)

    def test_validate_locked_reuses_parent_lock_without_nested_acquisition(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs",
                                     locks_dir=self.locks, test_runner=Tests(self.root))
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        with ProjectLock(self.locks, self.project) as lock:
            with patch.object(ProjectLock, "__enter__", side_effect=AssertionError("nested lock")):
                result = validator.validate_locked(completed.run_id, lock, allow_local_test_execution=True)
                review = reviewer.review_locked(completed.run_id, lock, allow_local_test_execution=True)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual((review.status, agent.calls), ("approved", 1))

    def test_validate_and_validate_locked_have_equivalent_results(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs",
                                     locks_dir=self.locks, test_runner=Tests(self.root))
        standalone = validator.validate(completed.run_id, allow_local_test_execution=True)
        with ProjectLock(self.locks, self.project) as lock:
            inherited = validator.validate_locked(completed.run_id, lock, allow_local_test_execution=True)
        self.assertEqual((standalone.status, standalone.reason), (inherited.status, inherited.reason))
        self.assertEqual(standalone.report["checks"], inherited.report["checks"])

    def test_injected_final_validation_never_instantiates_or_calls_codex_during_run(self) -> None:
        calls: list[str] = []
        class SimulatedValidator:
            def validate_locked(self, *args, **kwargs):
                calls.append("validate")
        class SimulatedReviewer:
            def review_locked(self, *args, **kwargs):
                calls.append("review")
        dependencies = ProjectFinalValidationDependencies(SimulatedValidator(), SimulatedReviewer())
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(calls, [])

    def _final_dependencies(self, validation_status="succeeded", review_status="approved", review_usage=None):
        calls: list[tuple[str, object]] = []
        outer = self
        class SimulatedValidator:
            def validate_locked(inner, run_id, lock, **kwargs):
                lock.require_for(outer.project); calls.append(("validation", run_id))
                path = outer.root / "project-runs" / run_id / "global-validation.json"
                path.write_text(json.dumps({"status": validation_status}), encoding="utf-8")
                return ProjectValidationResult(run_id, validation_status, "simulated validation", path,
                    {"status": validation_status})
        class SimulatedReviewer:
            def review_locked(inner, run_id, lock, **kwargs):
                lock.require_for(outer.project); calls.append(("review", kwargs.get("deterministic_validation")))
                path = outer.root / "project-runs" / run_id / "global-review.json"
                usage = {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1,
                         "reasoning_tokens": None} if review_usage is None else review_usage
                path.write_text(json.dumps({"agent": {"logs": str(outer.root / "global-review.log"), "usage": usage}}),
                                encoding="utf-8")
                return GlobalReviewResult(run_id, review_status, "simulated review", path)
        return ProjectFinalValidationDependencies(SimulatedValidator(), SimulatedReviewer()), calls

    def test_final_validation_approves_completed_project(self) -> None:
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001", "TASK-002"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=5,
                             enable_final_validation=True))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual([item[0] for item in calls], ["validation", "review"])
        self.assertIsInstance(calls[1][1], ProjectValidationResult)

    def test_final_validation_failure_skips_global_reviewer(self) -> None:
        dependencies, calls = self._final_dependencies(validation_status="failed")
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        self.assertEqual(result.status, "failed")
        self.assertEqual([item[0] for item in calls], ["validation"])

    def test_final_global_reviewer_changes_required_preserves_checkpoints(self) -> None:
        dependencies, calls = self._final_dependencies(review_status="changes_required")
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual(result.status, "failed")
        self.assertTrue(state["tasks"]["TASK-001"]["checkpoint"])
        self.assertEqual([item[0] for item in calls], ["validation", "review"])

    def test_final_global_reviewer_blocked_prevents_project_success(self) -> None:
        dependencies, calls = self._final_dependencies(review_status="blocked")
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        self.assertEqual(result.status, "failed")
        self.assertEqual([item[0] for item in calls], ["validation", "review"])

    def test_final_validation_runs_global_tests_once_and_reuses_proof(self) -> None:
        class CountingTests(Tests):
            def __init__(inner, root): super().__init__(root); inner.global_calls = 0
            def run_preset(inner, *args, **kwargs):
                inner.global_calls += 1
                return super().run_preset(*args, **kwargs)
        store, plan_id = self.prepare(["TASK-001"])
        global_tests = CountingTests(self.root)
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs",
                                     locks_dir=self.locks, test_runner=global_tests)
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        # The supplied deterministic proof means the Reviewer's own validator
        # must not run tests a second time.
        dependencies = ProjectFinalValidationDependencies(validator, reviewer)
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        self.assertEqual((result.status, global_tests.global_calls, agent.calls), ("succeeded", 1, 1))

    def test_final_validation_does_not_start_after_task_failure(self) -> None:
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root, failure="TASK-001"), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                             enable_final_validation=True))
        self.assertEqual(result.status, "failed")
        self.assertEqual(calls, [])

    def test_final_validation_is_disabled_by_default(self) -> None:
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(calls, [])

    def test_final_global_review_is_counted_with_child_calls(self) -> None:
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual((result.status, state["budget"]["agent_calls"]), ("succeeded", 3))
        self.assertEqual([item[0] for item in calls], ["validation", "review"])
        self.assertEqual(len(state["agent_call_references"]), 3)

    def test_final_budget_exhaustion_prevents_global_reviewer(self) -> None:
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual((result.status, [item[0] for item in calls]), ("budget_exhausted", ["validation"]))
        self.assertEqual(state["final_validation"]["phase"], "budget_exhausted")

    def test_invalid_global_report_remains_counted(self) -> None:
        dependencies, calls = self._final_dependencies(review_status="blocked", review_usage={})
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual((result.status, state["budget"]["agent_calls"]), ("failed", 3))
        self.assertEqual([item[0] for item in calls], ["validation", "review"])
        self.assertEqual(state["budget"]["unknown_usage_calls"], 1)
        self.assertEqual(state["final_validation"]["review"]["phase"], "returned")

    def test_unknown_child_usage_blocks_token_limited_global_review(self) -> None:
        class UnknownDeveloper(Developer):
            def implement(inner, task, project_dir, **kwargs):
                run = super().implement(task, project_dir, **kwargs)
                unknown = CodexRunResult(run.codex_result.status, run.codex_result.final_response,
                    run.codex_result.exit_code, run.codex_result.duration_seconds, run.codex_result.paths,
                    run.codex_result.error_message, run.codex_result.structured_response, CodexUsage())
                return DeveloperRun(unknown, run.report)
        dependencies, calls = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, UnknownDeveloper(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_input_tokens=10,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        # The unknown Developer usage blocks the next child intervention
        # conservatively, so the final phase is never eligible to begin.
        self.assertEqual((result.status, [item[0] for item in calls]), ("budget_exhausted", []))
        self.assertEqual(state["budget"]["unknown_usage_calls"], 1)

    def test_final_validation_evidence_and_intent_are_persisted(self) -> None:
        dependencies, _ = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load(); final = state["final_validation"]
        self.assertEqual((final["enabled"], final["phase"], final["verdict"]), (True, "approved", "approved"))
        self.assertIn("sha256", final["deterministic"])
        self.assertEqual(final["review"]["phase"], "returned")
        self.assertIn("agent_reference", final["review"])
        events = [json.loads(line)["event"] for line in (result.directory / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue({"global_validation_started", "global_validation_finished", "global_review_intent",
                         "global_review_returned", "global_review_finished"}.issubset(events))

    def test_final_phase_respects_remaining_project_deadline(self) -> None:
        clock = [0.0]
        dependencies, calls = self._final_dependencies()
        original_validator = dependencies.validator
        class ExpiringValidator:
            def validate_locked(inner, *args, **kwargs):
                result = original_validator.validate_locked(*args, **kwargs)
                clock[0] = 10.0
                return result
        dependencies = ProjectFinalValidationDependencies(ExpiringValidator(), dependencies.reviewer)
        store, plan_id = self.prepare(["TASK-001"])
        with patch("devloop.project_orchestrator.time.monotonic", side_effect=lambda: clock[0]):
            result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
                ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                                 project_timeout_seconds=5.0, enable_final_validation=True))
        self.assertEqual((result.status, [item[0] for item in calls]), ("timed_out", ["validation"]))

    def _final_resume_runner(self, store, tests=None):
        tests = tests or Tests(self.root)
        developer = Developer(self.root)
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs",
                                     locks_dir=self.locks, test_runner=tests)
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        return self.project_runner(store, developer, final_validation=ProjectFinalValidationDependencies(validator, reviewer)), agent, tests, developer

    def test_resume_final_validation_after_budget_increase(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, agent, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)
        self.assertEqual((stopped.status, resumed.status, agent.calls), ("budget_exhausted", "succeeded", 1))
        state = ProjectStateStore(resumed.directory).load()
        self.assertEqual((state["budget"]["agent_calls"], state["final_validation"]["phase"]), (3, "approved"))

    def test_autocrlf_final_validation_resumes_before_global_reviewer(self) -> None:
        self.git("config", "core.autocrlf", "true")
        (self.project / "PROJECT.md").write_bytes(b"# Project\n\nDescription")
        self.git("add", "PROJECT.md"); self.git("commit", "--amend", "--no-edit"); self.initial = self.git("rev-parse", "HEAD")
        store, plan_id = self.prepare(["TASK-001"])
        runner, agent, tests, developer = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True,
                                               max_agent_calls=2, enable_final_validation=True))
        before = ProjectStateStore(stopped.directory).load()
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)
        after = ProjectStateStore(resumed.directory).load()
        self.assertEqual((stopped.status, resumed.status, agent.calls, developer.calls),
                         ("budget_exhausted", "succeeded", 1, ["TASK-001"]))
        self.assertEqual(tests.calls, 1)
        self.assertEqual(before["protected_artifacts"], after["protected_artifacts"])
        self.assertEqual(before["worktree_protected_artifacts"], after["worktree_protected_artifacts"])

    def test_status_exposes_final_validation_resume_state(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        info = runner.status(stopped.run_id)
        self.assertTrue(info["resume_eligible"])
        self.assertEqual(info["final_validation"], {"enabled": True, "phase": "budget_exhausted", "review_phase": None})

    def test_resume_reuses_global_tests_and_completed_tasks(self) -> None:
        class CountingTests(Tests):
            def __init__(inner, root): super().__init__(root); inner.global_calls = 0
            def run_preset(inner, *args, **kwargs): inner.global_calls += 1; return super().run_preset(*args, **kwargs)
        store, plan_id = self.prepare(["TASK-001"])
        tests = CountingTests(self.root)
        runner, agent, _, developer = self._final_resume_runner(store, tests)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)
        self.assertEqual((resumed.status, tests.global_calls, agent.calls), ("succeeded", 1, 1))
        self.assertEqual(developer.calls, ["TASK-001"])

    def test_resumed_child_still_requires_final_validation(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, agent, _, developer = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=1,
                                               enable_final_validation=True))
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)
        self.assertEqual((stopped.status, resumed.status, developer.calls, agent.calls),
                         ("budget_exhausted", "succeeded", ["TASK-001"], 1))
        self.assertEqual(ProjectStateStore(resumed.directory).load()["final_validation"]["phase"], "approved")

    def test_resume_rejects_altered_deterministic_validation_proof(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        (stopped.directory / "global-validation.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "deterministic validation evidence"):
            runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)

    def test_resume_rejects_ambiguous_global_review_intent(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        state = ProjectStateStore(stopped.directory).load()
        state["final_validation"]["review"] = {"phase": "intent", "at": "simulated"}
        ProjectStateStore(stopped.directory).save(state)
        with self.assertRaisesRegex(ValueError, "intent is ambiguous"):
            runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)

    def test_resume_reconciles_returned_global_review_without_double_counting(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, agent, _, developer = self._final_resume_runner(store)
        completed = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                                                 enable_final_validation=True))
        state = ProjectStateStore(completed.directory).load()
        state["status"] = "interrupted"; state["terminal_status"] = "interrupted"
        state["final_validation"]["phase"] = "review_returned"
        ProjectStateStore(completed.directory).save(state)
        resumed = runner.resume(completed.run_id, allow_local_test_execution=True)
        restored = ProjectStateStore(resumed.directory).load()
        self.assertEqual((resumed.status, agent.calls, developer.calls, restored["budget"]["agent_calls"]),
                         ("succeeded", 1, ["TASK-001"], 3))

    def test_resume_cannot_succeed_without_valid_global_approval(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        state = ProjectStateStore(stopped.directory).load()
        state["final_validation"]["review"] = {"phase": "returned", "path": str(stopped.directory / "global-review.json")}
        ProjectStateStore(stopped.directory).save(state)
        with self.assertRaisesRegex(ValueError, "evidence"):
            runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)

    def test_resume_keeps_legacy_project_runs_unchanged(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        developer = Developer(self.root)
        runner = self.project_runner(store, developer)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=1))
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=2)
        self.assertEqual((stopped.status, resumed.status, developer.calls),
                         ("budget_exhausted", "succeeded", ["TASK-001"]))

    def test_independent_validation_does_not_overwrite_integrated_proof(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        completed = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                                                 enable_final_validation=True))
        state = ProjectStateStore(completed.directory).load()
        proof = Path(state["final_validation"]["deterministic"]["path"])
        digest = hashlib.sha256(proof.read_bytes()).hexdigest()
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                     test_runner=Tests(self.root))
        independent = validator.validate(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(independent.report_path.name, "global-validation-independent.json")
        self.assertEqual(hashlib.sha256(proof.read_bytes()).hexdigest(), digest)

    def test_global_reviewer_refuses_foreign_deterministic_proof(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        validator = ProjectValidator(plans_dir=store.root, project_runs_dir=self.root / "project-runs", locks_dir=self.locks,
                                     test_runner=Tests(self.root))
        valid = validator.validate(completed.run_id, allow_local_test_execution=True)
        foreign = ProjectValidationResult("project-foreign", valid.status, valid.reason, valid.report_path, valid.report)
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        with ProjectLock(self.locks, self.project) as lock:
            result = reviewer.review_locked(completed.run_id, lock, deterministic_validation=foreign)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(agent.calls, 0)

    def test_final_configuration_state_mismatch_blocks_success(self) -> None:
        dependencies, _ = self._final_dependencies()
        store, plan_id = self.prepare(["TASK-001"])
        runner = self.project_runner(store, Developer(self.root), final_validation=dependencies)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        saved = json.loads((stopped.directory / "config.json").read_text(encoding="utf-8")); saved["enable_final_validation"] = False
        (stopped.directory / "config.json").write_text(json.dumps(saved), encoding="utf-8")
        resumed = runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)
        self.assertEqual(resumed.status, "failed")

    def test_resolution_uncertain_historical_problem_is_not_implicitly_blocking(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        context = json.loads((completed.directory / "context.json").read_text(encoding="utf-8"))
        context["open_problems"] = [{"task": "TASK-001", "problem": {"id": "ISSUE-1", "resolution": "resolution_uncertain"}}]
        save_context(completed.directory, context)
        state = ProjectStateStore(completed.directory).load(); state["context_sha256"] = hashlib.sha256((completed.directory / "context.json").read_bytes()).hexdigest(); ProjectStateStore(completed.directory).save(state)
        report = self._approved_global(("REQ-001",), ({"task_id":"TASK-001","problem_id":"ISSUE-1","status":"still_open","evidence":"unresolved"},))
        reviewer, _ = self._global_review_runner(store, report)
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status, "approved")

    def test_omitted_requirement_contract_allows_changes_required(self) -> None:
        from devloop.agents.global_reviewer import _parse
        value = {"verdict":"changes_required","summary":"missing","requirements":[{"requirement_id":"REQ-001","status":"passed","evidence":"ok"}],
                 "omitted_requirements":[{"specification_reference":"SPEC-9","status":"failed","evidence":"absent"}],
                 "blocking_problems":[],"non_blocking_problems":[],"recommendations":[],"historical_reassessment":[],"limitations":[]}
        self.assertEqual(_parse(value, ("REQ-001",)).verdict, "changes_required")

    def test_omitted_requirement_uses_global_reviewer_schema_contract(self) -> None:
        from devloop.agents.global_reviewer import GlobalReviewerAgent, global_reviewer_schema
        value = {"verdict":"changes_required","summary":"missing","requirements":[{"requirement_id":"REQ-001","status":"passed","evidence":"ok"}],
                 "omitted_requirements":[{"specification_reference":"SPEC-9","status":"failed","evidence":"absent"}],
                 "blocking_problems":[],"non_blocking_problems":[],"recommendations":[],"historical_reassessment":[],"limitations":[]}
        outer = self
        class SchemaClient:
            def run(inner, prompt, project, **kwargs):
                outer.assertEqual(kwargs["output_schema"], global_reviewer_schema())
                base = codex(outer.root, "schema-global-review")
                return CodexRunResult(base.status, base.final_response, base.exit_code, base.duration_seconds,
                    base.paths, base.error_message, value, base.usage)
        run = GlobalReviewerAgent(SchemaClient(), runs_dir=self.root / "agent-runs").review(
            self.project, {"evidence": "safe"}, ("REQ-001",))
        self.assertEqual(run.report.verdict if run.report else None, "changes_required")

    def test_independent_review_uses_distinct_report_path(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        reviewer, _ = self._global_review_runner(store, self._approved_global(("REQ-001",)))
        result = reviewer.review(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(result.report_path.name, "global-review-independent.json")

    def test_cli_project_run_enables_final_validation_without_agent_call(self) -> None:
        import devloop.__main__ as cli
        store, plan_id = self.prepare(["TASK-001"])
        observed = []
        class FakeProjectOrchestrator:
            def __init__(inner, *args, **kwargs): pass
            def run(inner, config):
                observed.append(config)
                return SimpleNamespace(run_id="project-test", status="succeeded", completed_tasks=(), directory=self.root)
        metadata = SimpleNamespace(multi_component=False, test_preset="python-unittest")
        with patch("devloop.__main__.ProjectOrchestrator", FakeProjectOrchestrator), \
             patch("devloop.__main__.PlanStore", return_value=store), \
             patch("devloop.planning.load_persisted_plan_metadata", return_value=metadata):
            self.assertEqual(cli.main(["project-run", "--plan", plan_id, "--project", str(self.project),
                                       "--allow-local-test-execution"]), 0)
        self.assertTrue(observed[0].enable_final_validation)

    def test_global_reviewer_failure_persists_integrity_block(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        reviewer, agent = self._global_review_runner(store, self._approved_global(("REQ-001",)), lambda path: (path / "altered.py").write_text("x\n"))
        result = reviewer.review(completed.run_id, allow_local_test_execution=True)
        self.assertEqual((result.status, agent.calls), ("blocked", 1))
        self.assertTrue(result.report_path.is_file())

    def test_global_reviewer_absence_is_not_counted_as_unknown_call(self) -> None:
        dependencies, _ = self._final_dependencies()
        outer = self
        class AbsentReviewer:
            def review_locked(inner, run_id, lock, **kwargs):
                path = outer.root / "project-runs" / run_id / "global-review.json"
                path.write_text(json.dumps({"run_id": run_id, "status": "blocked"}), encoding="utf-8")
                return GlobalReviewResult(run_id, "blocked", "refused before agent", path)
        dependencies = ProjectFinalValidationDependencies(dependencies.validator, AbsentReviewer())
        store, plan_id = self.prepare(["TASK-001"])
        result = self.project_runner(store, Developer(self.root), final_validation=dependencies).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                             enable_final_validation=True))
        state = ProjectStateStore(result.directory).load()
        self.assertEqual((result.status, state["budget"]["agent_calls"]), ("failed", 2))
        self.assertNotIn("agent_reference", state["final_validation"]["review"])

    def test_missing_global_review_proof_is_conservative(self) -> None:
        from devloop.project_orchestrator import _global_review_reference
        reference = _global_review_reference(self.root / "missing-global-review.json", "project-test")
        self.assertIsNotNone(reference)
        self.assertTrue(reference["evidence_missing"])

    def test_final_approval_requires_persisted_global_agent_evidence(self) -> None:
        dependencies, _ = self._final_dependencies()
        outer = self
        class ApprovedWithoutEvidence:
            def review_locked(inner, run_id, lock, **kwargs):
                path = outer.root / "project-runs" / run_id / "global-review.json"
                path.write_text(json.dumps({"run_id": run_id, "status": "approved"}), encoding="utf-8")
                return GlobalReviewResult(run_id, "approved", "simulated approval", path)
        store, plan_id = self.prepare(["TASK-001"])
        initial = self.project_runner(
            store, Developer(self.root),
            final_validation=ProjectFinalValidationDependencies(dependencies.validator, ApprovedWithoutEvidence()),
        ).run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                               enable_final_validation=True))
        state = ProjectStateStore(initial.directory).load()
        self.assertEqual((initial.status, state["final_validation"]["phase"]), ("failed", "review_evidence_missing"))

        store, plan_id = self.prepare(["TASK-001"])
        runner, agent, _, _ = self._final_resume_runner(store)
        completed = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=3,
                                                 enable_final_validation=True))
        state = ProjectStateStore(completed.directory).load()
        proof = completed.directory / "global-review.json"
        proof.write_text(json.dumps({"run_id": completed.run_id, "status": "approved"}), encoding="utf-8")
        state["status"] = state["terminal_status"] = "interrupted"
        state["final_validation"]["phase"] = "review_returned"
        state["final_validation"]["review"]["sha256"] = hashlib.sha256(proof.read_bytes()).hexdigest()
        ProjectStateStore(completed.directory).save(state)
        with self.assertRaisesRegex(ValueError, "global review usage evidence"):
            runner.resume(completed.run_id, allow_local_test_execution=True)
        self.assertEqual(agent.calls, 1)

    def test_unverifiable_omitted_requirement_preserves_blocked_verdict(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        completed = self.project_runner(store, Developer(self.root)).run(
            ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2))
        report = GlobalReviewerReport(
            "blocked", "cannot verify omitted requirement",
            (RequirementAssessment("REQ-001", "passed", "evidence"),),
            (), (), (), (), (),
            ({"specification_reference": "SPEC-OMITTED", "status": "unverifiable", "evidence": "missing source"},),
        )
        reviewer, _ = self._global_review_runner(store, report)
        self.assertEqual(reviewer.review(completed.run_id, allow_local_test_execution=True).status, "blocked")

    def test_resume_rejects_unknown_global_review_phase(self) -> None:
        store, plan_id = self.prepare(["TASK-001"])
        runner, _, _, _ = self._final_resume_runner(store)
        stopped = runner.run(ProjectRunConfig(plan_id, self.project, "python-unittest", True, max_agent_calls=2,
                                               enable_final_validation=True))
        state = ProjectStateStore(stopped.directory).load()
        state["final_validation"]["review"] = {"phase": "mystery"}
        ProjectStateStore(stopped.directory).save(state)
        with self.assertRaisesRegex(ValueError, "phase is unknown"):
            runner.resume(stopped.run_id, allow_local_test_execution=True, max_agent_calls=3)


if __name__ == "__main__":
    unittest.main()
