from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import subprocess

from devloop.agents.developer import DeveloperReport, DeveloperRun
from devloop.agents.reviewer import ReviewCriterion, ReviewerReport, ReviewerRun
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.orchestrator import Orchestrator, OrchestratorConfig
from devloop.orchestrator import _scope_tree, _scope_violations
from devloop.planning import (MULTICOMPONENT_PLAN_FORMAT_VERSION, PlanStore, load_specification,
                              plan_from_json, plan_json, validate_plan, validation_json, project_fingerprint as plan_fingerprint)
from devloop.project_orchestrator import ProjectOrchestrator, ProjectRunConfig
from devloop.task_generator import TaskGenerator
from devloop.workspace import WorkspaceManager

from devloop.multicomponent_execution import (ComponentValidation, ComponentValidationEvidence,
                                               MultiComponentTaskScope, ValidationBatch,
                                               scope_from_persisted, validate_changed_path)
from devloop.project_config import ProjectComponent
from devloop.test_runner import TestReport, TestRunPaths, TestStatus, project_fingerprint


def _component(identifier: str, path: str, *, backend: str = "local") -> ProjectComponent:
    return ProjectComponent(identifier, path, "python-unittest", backend, None, None, None, None, None, None, ())


def _report(root: Path, fingerprint: str, *, status: TestStatus = TestStatus.PASSED) -> TestReport:
    run = root / f"test-{root.name}"; run.mkdir(parents=True, exist_ok=True)
    stdout, stderr, report = run / "stdout.log", run / "stderr.log", run / "report.json"
    stdout.write_text("Ran 1 test in 0.001s\nOK\n", encoding="utf-8"); stderr.write_text("", encoding="utf-8")
    value = TestReport(status, ("python", "-m", "unittest"), 0 if status is TestStatus.PASSED else 1,
                      0.1, 1, stdout, stderr, None, run.name, fingerprint,
                      TestRunPaths(run, stdout, stderr, report), technical_profile="python-unittest",
                      evidence_kind="unittest-text", controls_executed=1)
    _persist_report(value)
    return value


def _persist_report(value: TestReport) -> None:
    value.paths.report.write_text(__import__("json").dumps(value.as_evidence()), encoding="utf-8")


def _git_head(root: Path) -> str:
    subprocess.run(["git", "-C", str(root), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "initial"], check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], text=True, encoding="utf-8", check=True, capture_output=True).stdout.strip()


class MultiComponentExecutionContractsTests(unittest.TestCase):
    def test_scope_uses_only_persisted_attribution_and_project_selects_all(self) -> None:
        components = (_component("api", "services/api"), _component("ui", "clients/ui"))
        scope = scope_from_persisted("plan-x", "TASK-1", "project", (), "f" * 64, components)
        self.assertEqual(tuple(item.identifier for item in scope.validations), ("api", "ui"))
        self.assertEqual(scope.allowed_paths, ())
        with self.assertRaises(ValueError):
            scope_from_persisted("plan-x", "TASK-1", "components", ("unknown",), "f" * 64, components)

    def test_component_scope_path_policy_does_not_use_prefix_matching(self) -> None:
        scope = MultiComponentTaskScope("plan", "TASK", "a" * 64, "components", ("api",),
                                        (ComponentValidation.from_component(_component("api", "backend")),))
        self.assertTrue(validate_changed_path(scope, "backend/app.py"))
        self.assertFalse(validate_changed_path(scope, "backend-copy/app.py"))
        self.assertFalse(validate_changed_path(scope, "../backend/app.py"))
        self.assertFalse(validate_changed_path(scope, "README.md"))

    def test_project_scope_allows_common_ancestor_but_not_component_files(self) -> None:
        components = (_component("api", "services/api"), _component("ui", "services/frontend"))
        scope = scope_from_persisted("plan", "TASK", "project", (), "d" * 64, components)
        self.assertTrue(validate_changed_path(scope, "services/README.md"))
        self.assertFalse(validate_changed_path(scope, "services/api/app.php"))
        self.assertFalse(validate_changed_path(scope, "services/frontend/src/main.js"))

    def test_scope_rejects_direct_validation_mismatch(self) -> None:
        with self.assertRaises(ValueError):
            MultiComponentTaskScope("plan", "TASK", "a" * 64, "components", ("api",),
                                    (ComponentValidation.from_component(_component("ui", "ui")),))

    def test_tasks_only_is_refused_for_historical_single_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                ProjectRunConfig("plan", Path(directory), "python-unittest", tasks_only=True)

    def test_multi_component_api_refuses_global_technical_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                ProjectRunConfig("plan", Path(directory), "multi-component", tasks_only=True,
                                 docker_image="untrusted:tag")

    def test_multi_component_requires_global_validation_without_tasks_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "requires global validation"):
                ProjectRunConfig("plan", Path(directory), "multi-component", tasks_only=False,
                                 enable_final_validation=False)

    def test_batch_requires_one_real_coherent_report_for_each_component(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory); root = outer / "project"; root.mkdir(); logs = outer / "runs"; logs.mkdir()
            (root / "api").mkdir(); (root / "ui").mkdir()
            (root / "api" / "a.py").write_text("x=1\n", encoding="utf-8")
            (root / "ui" / "b.py").write_text("x=2\n", encoding="utf-8")
            head = _git_head(root)
            components = (_component("api", "api"), _component("ui", "ui"))
            scope = MultiComponentTaskScope("plan", "TASK", "b" * 64, "components", ("api", "ui"),
                                            tuple(ComponentValidation.from_component(item) for item in components))
            api = project_fingerprint(root / "api"); ui = project_fingerprint(root / "ui")
            batch = ValidationBatch("plan", "TASK", "b" * 64, project_fingerprint(root), ("api", "ui"),
                (ComponentValidationEvidence("api", "api", api, _report(logs / "api", api)),
                 ComponentValidationEvidence("ui", "ui", ui, _report(logs / "ui", ui))), (), "workflow", 1, head, "master")
            self.assertTrue(batch.coherent(scope, root))
            missing = ValidationBatch("plan", "TASK", "b" * 64, project_fingerprint(root), ("api", "ui"), batch.results[:1], (), "workflow", 1, head, "master")
            self.assertFalse(missing.coherent(scope, root))

    def test_batch_refuses_missing_or_reused_durable_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"; root.mkdir(); logs = Path(directory) / "runs"; logs.mkdir()
            for name in ("api", "ui"):
                (root / name).mkdir(); (root / name / "source.py").write_text("x=1\n", encoding="utf-8")
            head = _git_head(root)
            components = (_component("api", "api"), _component("ui", "ui"))
            scope = MultiComponentTaskScope("plan", "TASK", "e" * 64, "components", ("api", "ui"),
                                            tuple(ComponentValidation.from_component(item) for item in components))
            api_fp, ui_fp = project_fingerprint(root / "api"), project_fingerprint(root / "ui")
            api = _report(logs / "api", api_fp); ui = _report(logs / "ui", ui_fp)
            api.paths.report.unlink()
            missing = ValidationBatch("plan", "TASK", "e" * 64, project_fingerprint(root), ("api", "ui"),
                (ComponentValidationEvidence("api", "api", api_fp, api), ComponentValidationEvidence("ui", "ui", ui_fp, ui)), (), "workflow", 1, head, "master")
            self.assertFalse(missing.provenance_coherent(scope, root))
            _persist_report(api)
            reused = ValidationBatch("plan", "TASK", "e" * 64, project_fingerprint(root), ("api", "ui"),
                (ComponentValidationEvidence("api", "api", api_fp, api), ComponentValidationEvidence("ui", "ui", ui_fp, api)), (), "workflow", 1, head, "master")
            self.assertFalse(reused.provenance_coherent(scope, root))

    def test_batch_refuses_changed_report_missing_logs_and_reordered_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"; root.mkdir(); logs = Path(directory) / "runs"; logs.mkdir()
            for name in ("api", "ui"):
                (root / name).mkdir(); (root / name / "source.py").write_text("x=1\n", encoding="utf-8")
            head = _git_head(root)
            components = (_component("api", "api"), _component("ui", "ui"))
            scope = MultiComponentTaskScope("plan", "TASK", "9" * 64, "components", ("api", "ui"),
                                            tuple(ComponentValidation.from_component(item) for item in components))
            api_fp, ui_fp = project_fingerprint(root / "api"), project_fingerprint(root / "ui")
            api, ui = _report(logs / "api", api_fp), _report(logs / "ui", ui_fp)
            normal = ValidationBatch("plan", "TASK", "9" * 64, project_fingerprint(root), ("api", "ui"),
                (ComponentValidationEvidence("api", "api", api_fp, api), ComponentValidationEvidence("ui", "ui", ui_fp, ui)),
                (), "workflow", 1, head, "master")
            self.assertTrue(normal.provenance_coherent(scope, root))
            api.paths.report.write_text("{}", encoding="utf-8")
            self.assertFalse(normal.provenance_coherent(scope, root))
            _persist_report(api)
            fresh = ComponentValidationEvidence("api", "api", api_fp, api)
            api.paths.stdout_log.unlink()
            missing_log = ValidationBatch("plan", "TASK", "9" * 64, project_fingerprint(root), ("api", "ui"),
                (fresh, ComponentValidationEvidence("ui", "ui", ui_fp, ui)), (), "workflow", 1, head, "master")
            self.assertFalse(missing_log.provenance_coherent(scope, root))
            api.paths.stdout_log.write_text("Ran 1 test\nOK\n", encoding="utf-8")
            reordered = ValidationBatch("plan", "TASK", "9" * 64, project_fingerprint(root), ("api", "ui"),
                (ComponentValidationEvidence("ui", "ui", ui_fp, ui), fresh), (), "workflow", 1, head, "master")
            self.assertFalse(reordered.provenance_coherent(scope, root))

    def test_batch_refuses_docker_identity_mismatch_with_durable_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"; root.mkdir(); logs = Path(directory) / "runs"; logs.mkdir()
            (root / "web").mkdir(); (root / "web" / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
            head = _git_head(root); fingerprint = project_fingerprint(root / "web")
            component = ProjectComponent("web", "web", "web-static", "docker", "devloop-web-static:local",
                                         "512m", "1", 128, None, None, ())
            scope = MultiComponentTaskScope("plan", "TASK", "8" * 64, "components", ("web",),
                                            (ComponentValidation.from_component(component),))
            report = _report(logs / "web", fingerprint)
            docker = TestReport(report.status, report.command, report.exit_code, report.duration_seconds, None,
                                report.stdout_log, report.stderr_log, report.error_message, report.run_id,
                                report.project_fingerprint, report.paths, backend="docker", image_identity="sha256:" + "a" * 64,
                                snapshot_fingerprint="b" * 64, isolation={"network": "none"}, cleanup="removed",
                                technical_profile="web-static", evidence_kind="web-static-controls-v1", controls_executed=1)
            _persist_report(docker)
            batch = ValidationBatch("plan", "TASK", "8" * 64, project_fingerprint(root), ("web",),
                (ComponentValidationEvidence("web", "web", fingerprint, docker),), (), "workflow", 1, head, "master",
                (("web", "sha256:" + "c" * 64),))
            self.assertFalse(batch.provenance_coherent(scope, root))

    def test_runner_rejects_reused_validation_across_iterations_and_prior_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"; (root / "api").mkdir(parents=True)
            (root / "api" / "source.py").write_text("x=1\n", encoding="utf-8")
            head = _git_head(root); fingerprint = project_fingerprint(root / "api")
            scope = MultiComponentTaskScope("plan", "TASK", "a" * 64, "components", ("api",),
                                            (ComponentValidation.from_component(_component("api", "api")),))
            report = _report(Path(directory) / "runs", fingerprint)
            class Tests:
                def run_preset(self, *args, **kwargs): return report
            worker = Orchestrator(object(), object(), Tests(), runs_dir=Path(directory) / "workflow")
            worker._current_workflow_id = "workflow"; worker._current_iteration = 1
            config = OrchestratorConfig(root, root / "task.md", "multi-component", True,
                                        workspace_mode="worktree", checkpoint=True,
                                        parent_lock=object(), lock_is_inherited=True,
                                        multi_component_scope=scope)
            worker._run_tests(root, config, 10.0)
            worker._current_iteration = 2
            repeated = worker._run_tests(root, config, 10.0)
            self.assertEqual(repeated.status, TestStatus.ERROR)
            self.assertEqual(repeated.unexecuted[0][0], "api")
            second = Orchestrator(object(), object(), Tests(), runs_dir=Path(directory) / "workflow-2")
            second._current_workflow_id = "other"; second._current_iteration = 1
            prior = OrchestratorConfig(root, root / "task.md", "multi-component", True,
                workspace_mode="worktree", checkpoint=True, parent_lock=object(), lock_is_inherited=True,
                multi_component_scope=scope, prior_validation_refs=((report.run_id, str(report.paths.report.resolve())),))
            reused_from_prior_task = second._run_tests(root, prior, 10.0)
            self.assertEqual(reused_from_prior_task.status, TestStatus.ERROR)
            self.assertIn("already received", reused_from_prior_task.unexecuted[0][1])

    def test_child_preflight_rejects_changed_docker_tag_identity(self) -> None:
        component = ProjectComponent("web", "web", "web-static", "docker", "devloop-web-static:local",
                                     "512m", "1", 128, None, None, ())
        scope = MultiComponentTaskScope("plan", "TASK", "a" * 64, "components", ("web",),
                                        (ComponentValidation.from_component(component),))
        config = OrchestratorConfig(Path("."), Path("task.md"), "multi-component", False,
            allow_docker_test_execution=True, workspace_mode="worktree", checkpoint=True,
            parent_lock=object(), lock_is_inherited=True, multi_component_scope=scope,
            component_image_identities=(("web", "sha256:" + "a" * 64),))
        class Verification:
            image_id = "sha256:" + "b" * 64
        with patch("devloop.docker_runner.DockerRunner.verify", return_value=Verification()):
            with self.assertRaisesRegex(ValueError, "identity"):
                Orchestrator(object(), object(), object())._preflight_tests(config)

    def test_scope_snapshot_detects_external_content_and_nested_git(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / "api").mkdir(); (root / "other").mkdir()
            (root / "api" / "app.py").write_text("x=1\n", encoding="utf-8")
            (root / "other" / "readme.txt").write_text("safe\n", encoding="utf-8")
            scope = MultiComponentTaskScope("plan", "TASK", "f" * 64, "components", ("api",),
                                            (ComponentValidation.from_component(_component("api", "api")),))
            before = _scope_tree(root)
            (root / "other" / "readme.txt").write_text("changed\n", encoding="utf-8")
            self.assertEqual(_scope_violations(root, before, scope), ["other/readme.txt"])
            (root / "api" / ".git").mkdir()
            with self.assertRaises(ValueError):
                _scope_tree(root)

    def test_batch_rejects_wrong_preset_and_stale_component_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory); root = outer / "project"; root.mkdir(); logs = outer / "runs"; logs.mkdir()
            (root / "api").mkdir(); (root / "api" / "a.py").write_text("x=1\n", encoding="utf-8")
            head = _git_head(root)
            component = _component("api", "api"); scope = MultiComponentTaskScope("plan", "TASK", "c" * 64, "components", ("api",),
                (ComponentValidation.from_component(component),))
            fingerprint = project_fingerprint(root / "api"); report = _report(logs, fingerprint)
            bad = TestReport(report.status, report.command, report.exit_code, report.duration_seconds, report.tests_run,
                report.stdout_log, report.stderr_log, report.error_message, report.run_id, report.project_fingerprint, report.paths,
                technical_profile="web-static", evidence_kind=report.evidence_kind, controls_executed=report.controls_executed)
            batch = ValidationBatch("plan", "TASK", "c" * 64, project_fingerprint(root), ("api",),
                                    (ComponentValidationEvidence("api", "api", fingerprint, bad),), (), "workflow", 1, head, "master")
            self.assertFalse(batch.coherent(scope, root))

    def test_v2_task_runs_in_one_worktree_and_finishes_tasks_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); project = root / "project"; (project / "api" / "tests").mkdir(parents=True); (project / "ui").mkdir()
            (project / "PROJECT.md").write_text("# Projet\n", encoding="utf-8")
            (project / "api" / "tests" / "test_base.py").write_text("# protected\n", encoding="utf-8")
            (project / "ui" / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(project), *args], text=True, encoding="utf-8", capture_output=True, check=True).stdout.strip()
            git("init"); git("config", "user.email", "test@example.invalid"); git("config", "user.name", "Test")
            git("add", "."); git("commit", "-m", "initial"); head = git("rev-parse", "HEAD")
            store = PlanStore(root / "plans")
            components = [{"id": "api", "path": "api", "test_preset": "python-unittest", "test_backend": "local", "depends_on": []},
                          {"id": "ui", "path": "ui", "test_preset": "web-static", "test_backend": "local", "depends_on": []}]
            from devloop.planning import _hash_json
            paths = store.create(load_specification(project / "PROJECT.md"), project, head, plan_fingerprint(project),
                {"format_version": MULTICOMPONENT_PLAN_FORMAT_VERSION, "multi_component": True,
                 "components": components, "components_fingerprint": _hash_json(components)})
            payload = {"project_name": "x", "summary": "x", "objectives": ["x"], "architecture": "x", "technologies": ["x"],
                       "decisions": [], "requirements": [{"id": "REQ-1", "text": "x", "source": "spec"}], "assumptions": [],
                       "blocking_questions": [], "risks": [], "validation_strategy": "x", "tasks": [
                           {"id": "TASK-1", "title": "API", "description": "x", "objective": "x", "scope": ["api"], "scope_kind": "components", "component_ids": ["api"], "requirement_ids": ["REQ-1"], "dependencies": [], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                           {"id": "TASK-2", "title": "UI", "description": "x", "objective": "x", "scope": ["ui"], "scope_kind": "components", "component_ids": ["ui"], "requirement_ids": ["REQ-1"], "dependencies": ["TASK-1"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                           {"id": "TASK-3", "title": "Contrat", "description": "x", "objective": "x", "scope": ["api", "ui"], "scope_kind": "components", "component_ids": ["api", "ui"], "requirement_ids": ["REQ-1"], "dependencies": ["TASK-2"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"},
                           {"id": "TASK-4", "title": "Documentation", "description": "x", "objective": "x", "scope": ["PROJECT_NOTES.md"], "scope_kind": "project", "component_ids": [], "requirement_ids": ["REQ-1"], "dependencies": ["TASK-3"], "acceptance_criteria": ["x"], "constraints": [], "test_strategy": "x"}]}
            plan = plan_from_json(payload); store.write(paths.plan, plan_json(plan)); store.write(paths.validation, validation_json(validate_plan(plan, component_ids=("api", "ui"), require_component_attributions=True))); store.write(paths.report, {"status": "valid"})
            TaskGenerator(plans_dir=store.root).generate(paths.directory.name)
            def codex(name: str) -> CodexRunResult:
                run = root / "agents" / name; run.mkdir(parents=True, exist_ok=True); paths = RunPaths(run, run / "p", run / "e", run / "s", run / "r", run / "m")
                return CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, paths, usage=CodexUsage(input_tokens=1, output_tokens=1))
            class Developer:
                def implement(self, task, worktree, **kwargs):
                    if task.identifier == "TASK-4":
                        Path(worktree, "PROJECT_NOTES.md").write_text("transverse\n", encoding="utf-8")
                        changed = ("PROJECT_NOTES.md",)
                    elif task.identifier == "TASK-3":
                        Path(worktree, "api", "contract.py").write_text("x=1\n", encoding="utf-8")
                        Path(worktree, "ui", "contract.js").write_text("export {}\n", encoding="utf-8")
                        changed = ("api/contract.py", "ui/contract.js")
                    else:
                        component = "api" if task.identifier == "TASK-1" else "ui"
                        Path(worktree, component, "feature.py").write_text("x=1\n", encoding="utf-8")
                        changed = (f"{component}/feature.py",)
                    return DeveloperRun(codex("developer-" + task.identifier), DeveloperReport("implemented", "ok", changed, (), (), ()))
                def _correct_controlled(self, task, problems, worktree, **kwargs):
                    Path(worktree, "ui", "contract.js").write_text("export const fixed = true\n", encoding="utf-8")
                    return DeveloperRun(codex("correct-" + task.identifier), DeveloperReport("implemented", "fixed", ("ui/contract.js",), (), (), ()))
            class Tests:
                calls: list[tuple[str, str]] = []
                def run_preset(self, component, preset, **kwargs):
                    self.calls.append((Path(component).name, preset))
                    run = root / "tests" / f"validation-{len(self.calls):02d}-{Path(component).name}"; run.mkdir(parents=True, exist_ok=False)
                    test_paths = TestRunPaths(run, run / "stdout.log", run / "stderr.log", run / "report.json")
                    web = preset == "web-static"
                    failed = len(self.calls) == 4 and Path(component).name == "ui"
                    result = TestReport(TestStatus.FAILED if failed else TestStatus.PASSED, ("fixed",), 1 if failed else 0, 0.1, None if web else 1, test_paths.stdout_log, test_paths.stderr_log,
                                      None, run.name, project_fingerprint(component), test_paths, technical_profile=preset,
                                      evidence_kind="web-static-controls-v1" if web else "unittest-text", controls_executed=1)
                    test_paths.stdout_log.write_text("Ran 1 test\nOK\n", encoding="utf-8")
                    test_paths.stderr_log.write_text("", encoding="utf-8")
                    _persist_report(result)
                    return result
            class Reviewer:
                calls: dict[str, int] = {}
                def review(self, task, worktree, **kwargs):
                    criteria = tuple(ReviewCriterion(item.id, "passed", "ok") for item in task.identified_acceptance_criteria)
                    self.calls[task.identifier] = self.calls.get(task.identifier, 0) + 1
                    changes = task.identifier == "TASK-3" and self.calls[task.identifier] == 1
                    return ReviewerRun(codex("reviewer-" + task.identifier + str(self.calls[task.identifier])), ReviewerReport("changes_required" if changes else "approved", "ok", criteria, (), (), (), ()))
            tests = Tests()
            def factory(manager, runs): return Orchestrator(Developer(), Reviewer(), tests, runs_dir=runs, workspace_manager=manager)
            runner = ProjectOrchestrator(factory, plans_dir=store.root, project_runs_dir=root / "project-runs",
                workspace_manager=WorkspaceManager(workspaces_dir=root / "workspaces"), locks_dir=root / "locks")
            result = runner.run(ProjectRunConfig(paths.directory.name, project, "multi-component", True,
                allow_docker_test_execution=False, tasks_only=True, enable_final_validation=False))
            self.assertEqual(result.status, "tasks_completed", result.reason)
            self.assertEqual(result.completed_tasks, ("TASK-1", "TASK-2", "TASK-3", "TASK-4"))
            self.assertFalse((project / "api" / "feature.py").exists())
            self.assertTrue((result.workspace.workspace_dir / "api" / "feature.py").is_file())
            self.assertTrue((result.workspace.workspace_dir / "ui" / "feature.py").is_file())
            self.assertEqual(tests.calls, [("api", "python-unittest"), ("ui", "web-static"),
                                           ("api", "python-unittest"), ("ui", "web-static"),
                                           ("api", "python-unittest"), ("ui", "web-static"),
                                           ("api", "python-unittest"), ("ui", "web-static")])
            self.assertTrue((result.workspace.workspace_dir / "api" / "tests" / "test_base.py").is_file())
            self.assertTrue((result.workspace.workspace_dir / "PROJECT_NOTES.md").is_file())
            state = __import__("json").loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["budget"]["agent_calls"], 10)
            self.assertEqual(len(state["tasks"]["TASK-3"]["validation_batches"]), 2)
            self.assertEqual(len([item for item in state["tasks"].values() if item["checkpoint"]]), 4)
            self.assertEqual(len(state["validation_evidence_registry"]), 8)
            self.assertEqual(len({(item["run_id"], item["report_path"])
                                  for item in state["validation_evidence_registry"]}), 8)
            reports = sorted((root / "tests").glob("*/report.json"))
            self.assertEqual(len(reports), 8)
            self.assertEqual(len({path.parent.name for path in reports}), 8)

