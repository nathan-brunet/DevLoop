"""Opt-in real fullstack component validation; never pulls or builds images."""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.agents.developer import DeveloperReport, DeveloperRun
from devloop.agents.global_reviewer import (GlobalReviewerReport, GlobalReviewerRun,
                                             RequirementAssessment)
from devloop.agents.reviewer import ReviewCriterion, ReviewerReport, ReviewerRun
from devloop.docker_runner import DockerOptions
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.orchestrator import Orchestrator
from devloop.planning import (MULTICOMPONENT_PLAN_FORMAT_VERSION, PlanStore, _hash_json,
                              load_specification, project_fingerprint as plan_fingerprint, plan_from_json, plan_json,
                              validate_plan, validation_json)
from devloop.project_global_review import ProjectGlobalReviewer
from devloop.project_orchestrator import (ProjectFinalValidationDependencies,
                                          ProjectOrchestrator, ProjectRunConfig)
from devloop.project_validation import ProjectValidator
from devloop.task_generator import TaskGenerator
from devloop.test_runner import TestRunner, TestStatus, project_fingerprint
from devloop.workspace import WorkspaceManager
from tests.test_laravel_phpunit_docker_integration import _write_fixture as write_laravel


_ENABLED = os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1"
_ROOT = Path(__file__).resolve().parents[1]
_LARAVEL = os.environ.get("DEVLOOP_LARAVEL_API_IMAGE", "devloop-laravel-api:local")
_REACT = os.environ.get("DEVLOOP_REACT_VITE_IMAGE", "devloop-react-vite:local")
_MYSQL = os.environ.get("DEVLOOP_MYSQL_84_IMAGE", "mysql:8.4")


def _write_react(project: Path) -> None:
    toolchain = _ROOT / "docker" / "react-vite" / "toolchain"
    for name in ("package.json", "package-lock.json", "vite.config.js"):
        shutil.copyfile(toolchain / name, project / name)
    (project / "src").mkdir()
    (project / "index.html").write_text('<div id="root"></div><script type="module" src="/src/main.jsx"></script>', encoding="utf-8")
    (project / "src" / "index.css").write_text('@import "tailwindcss";', encoding="utf-8")
    (project / "src" / "main.jsx").write_text(
        "import React from 'react'; import {createRoot} from 'react-dom/client'; import './index.css';"
        "createRoot(document.getElementById('root')).render(<main className=\"p-2 sm:px-6 hover:bg-rose-50\">API client shell</main>);",
        encoding="utf-8")


@unittest.skipUnless(_ENABLED, "set DEVLOOP_DOCKER_INTEGRATION=1 after preparing local images")
class MultiComponentDockerIntegrationTests(unittest.TestCase):
    def test_laravel_sqlite_and_react_vite_have_real_durable_evidence(self) -> None:
        """Foundation fixture used by the ProjectOrchestrator fullstack scenario.

        A successful Vite build is deliberately asserted only as compilation/Tailwind
        evidence, never as a proof of a real API interaction.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); backend = root / "backend"; frontend = root / "frontend"
            backend.mkdir(); frontend.mkdir(); write_laravel(backend); _write_react(frontend)
            for project in (backend, frontend):
                subprocess.run(["git", "init", "--quiet", str(project)], check=True, capture_output=True)
            runner = TestRunner(runs_dir=root / "runs")
            backend_before, frontend_before = project_fingerprint(backend), project_fingerprint(frontend)
            api = runner.run_preset(backend, "laravel-api", backend="docker", allow_local_execution=False,
                                    allow_docker_execution=True, docker_options=DockerOptions(_LARAVEL),
                                    laravel_database_engine="sqlite", timeout_seconds=180)
            ui = runner.run_preset(frontend, "react-vite", backend="docker", allow_local_execution=False,
                                   allow_docker_execution=True, docker_options=DockerOptions(_REACT), timeout_seconds=180)
            self.assertEqual(api.status, TestStatus.PASSED, api.as_evidence())
            self.assertEqual(ui.status, TestStatus.PASSED, ui.as_evidence())
            self.assertGreater(api.tests_run or 0, 0)
            self.assertGreater(ui.controls_executed or 0, 0)
            self.assertEqual((api.cleanup, ui.cleanup), ("removed", "removed"))
            self.assertEqual((project_fingerprint(backend), project_fingerprint(frontend)),
                             (backend_before, frontend_before))
            self.assertNotEqual(api.run_id, ui.run_id)

    def _run_project_scenario(self, database_engine: str, *, initial_max_agent_calls: int = 7,
                              resume_max_agent_calls: int | None = None,
                              interrupt_after_task: str | None = None) -> None:
        """Run three simulated-agent tasks through the real Docker TestRunner.

        The six reports are intentionally distinct: four task-scoped component
        reports and two final global-validation reports.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); project = root / "project"
            backend = project / "backend"; frontend = project / "frontend"
            backend.mkdir(parents=True); frontend.mkdir(); write_laravel(backend); _write_react(frontend)
            (project / "PROJECT.md").write_text("# Application full-stack\n", encoding="utf-8")

            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(project), *args], check=True, text=True,
                                      encoding="utf-8", capture_output=True).stdout.strip()

            git("init"); git("config", "user.email", "test@example.invalid"); git("config", "user.name", "Test")
            git("add", "."); git("commit", "-m", "initial")
            original_head, original_fingerprint = git("rev-parse", "HEAD"), project_fingerprint(project)

            components = [
                {"id": "backend", "path": "backend", "test_preset": "laravel-api", "test_backend": "docker",
                 "docker_image": _LARAVEL, "docker_memory": "640m", "docker_cpus": "0.75",
                 "docker_pids_limit": 96, "laravel_database_engine": database_engine,
                 **({"mysql_image": _MYSQL} if database_engine == "mysql" else {}), "depends_on": []},
                {"id": "frontend", "path": "frontend", "test_preset": "react-vite", "test_backend": "docker",
                 "docker_image": _REACT, "depends_on": ["backend"]},
            ]
            store = PlanStore(root / "plans")
            paths = store.create(
                load_specification(project / "PROJECT.md"), project, original_head, plan_fingerprint(project),
                {"format_version": MULTICOMPONENT_PLAN_FORMAT_VERSION, "multi_component": True,
                 "components": components, "components_fingerprint": _hash_json(components)},
            )
            plan = plan_from_json({
                "project_name": "fullstack", "summary": "x", "objectives": ["x"], "architecture": "x",
                "technologies": ["Laravel", "React"], "decisions": [],
                "requirements": [{"id": "REQ-1", "text": "x", "source": "spec"}], "assumptions": [],
                "blocking_questions": [], "risks": [], "validation_strategy": "x", "tasks": [
                    {"id": "TASK-BACKEND", "title": "Backend", "description": "x", "objective": "x",
                     "scope": ["backend"], "scope_kind": "components", "component_ids": ["backend"],
                     "requirement_ids": ["REQ-1"], "dependencies": [], "acceptance_criteria": ["x"],
                     "constraints": [], "test_strategy": "x"},
                    {"id": "TASK-FRONTEND", "title": "Frontend", "description": "x", "objective": "x",
                     "scope": ["frontend"], "scope_kind": "components", "component_ids": ["frontend"],
                     "requirement_ids": ["REQ-1"], "dependencies": ["TASK-BACKEND"], "acceptance_criteria": ["x"],
                     "constraints": [], "test_strategy": "x"},
                    {"id": "TASK-TRANSVERSE", "title": "Contrat", "description": "x", "objective": "x",
                     "scope": ["backend", "frontend"], "scope_kind": "components",
                     "component_ids": ["backend", "frontend"], "requirement_ids": ["REQ-1"],
                     "dependencies": ["TASK-FRONTEND"], "acceptance_criteria": ["x"],
                     "constraints": [], "test_strategy": "x"},
                ],
            })
            store.write(paths.plan, plan_json(plan))
            store.write(paths.validation, validation_json(validate_plan(
                plan, component_ids=("backend", "frontend"), require_component_attributions=True)))
            store.write(paths.report, {"status": "valid"})
            TaskGenerator(plans_dir=store.root).generate(paths.directory.name)

            agent_calls: list[str] = []

            def simulated_codex(name: str) -> CodexRunResult:
                agent_calls.append(name)
                run = root / "agents" / name; run.mkdir(parents=True, exist_ok=True)
                return CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0,
                    RunPaths(run, run / "prompt", run / "events", run / "stderr", run / "response", run / "metadata"),
                    usage=CodexUsage(input_tokens=1, output_tokens=1))

            class Developer:
                def implement(self, task, worktree, **kwargs):
                    target = Path(worktree)
                    if task.identifier == "TASK-BACKEND":
                        (target / "backend" / "DEVLOOP.md").write_text("backend\n", encoding="utf-8")
                    elif task.identifier == "TASK-FRONTEND":
                        (target / "frontend" / "DEVLOOP.md").write_text("frontend\n", encoding="utf-8")
                    else:
                        (target / "backend" / "CONTRACT.md").write_text("contract\n", encoding="utf-8")
                        (target / "frontend" / "CONTRACT.md").write_text("contract\n", encoding="utf-8")
                    return DeveloperRun(simulated_codex("developer-" + task.identifier),
                                        DeveloperReport("implemented", "ok", (), (), (), ()))

            class Reviewer:
                def review(self, task, worktree, **kwargs):
                    criteria = tuple(ReviewCriterion(item.id, "passed", "ok")
                                     for item in task.identified_acceptance_criteria)
                    return ReviewerRun(simulated_codex("reviewer-" + task.identifier),
                                       ReviewerReport("approved", "ok", criteria, (), (), (), ()))

            class GlobalAgent:
                def review(self, worktree, evidence, requirement_ids, **kwargs):
                    requirements = tuple(RequirementAssessment(item, "passed", "evidence") for item in requirement_ids)
                    return GlobalReviewerRun(simulated_codex("global-reviewer"),
                                             GlobalReviewerReport("approved", "ok", requirements, (), (), (), (), ()))

            tests = TestRunner(runs_dir=root / "test-runs")
            validator = ProjectValidator(plans_dir=store.root, project_runs_dir=root / "project-runs",
                                         locks_dir=root / "locks", test_runner=tests)
            final_validation = ProjectFinalValidationDependencies(
                validator, ProjectGlobalReviewer(GlobalAgent(), validator, project_runs_dir=root / "project-runs",
                                                  locks_dir=root / "locks"))

            def factory(manager, runs):
                return Orchestrator(Developer(), Reviewer(), tests, runs_dir=runs, workspace_manager=manager)

            orchestrator = ProjectOrchestrator(
                factory, plans_dir=store.root, project_runs_dir=root / "project-runs",
                workspace_manager=WorkspaceManager(workspaces_dir=root / "workspaces"), locks_dir=root / "locks",
                final_validation=final_validation,
            )
            if interrupt_after_task is not None:
                run_task = orchestrator._run_task

                def interrupt_after_checkpoint(config, project_dir, task_path, *args, **kwargs):
                    child_result = run_task(config, project_dir, task_path, *args, **kwargs)
                    if task_path.stem == interrupt_after_task:
                        raise KeyboardInterrupt
                    return child_result

                orchestrator._run_task = interrupt_after_checkpoint
            result = orchestrator.run(ProjectRunConfig(
                paths.directory.name, project, "multi-component", allow_docker_test_execution=True,
                enable_final_validation=True, max_agent_calls=initial_max_agent_calls, test_timeout_seconds=180,
            ))
            if resume_max_agent_calls is not None:
                stopped = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
                stopped_run_id = result.run_id
                first_checkpoint = stopped["tasks"]["TASK-BACKEND"].get("checkpoint")
                first_evidence = list(stopped["validation_evidence_registry"])
                worktree = stopped["workspace"]
                completed_agent_calls = list(agent_calls)
                child_checkpoint = None
                if initial_max_agent_calls == 2:
                    # D.1: the first durable task is the only safe boundary
                    # reached before the budget prevents its reviewer.
                    self.assertEqual((result.status, stopped["status"]), ("budget_exhausted", "budget_exhausted"))
                    self.assertEqual(stopped["completed"], ["TASK-BACKEND"])
                    self.assertTrue(first_checkpoint)
                    self.assertEqual(len(first_evidence), 1)
                elif interrupt_after_task is None:
                    # D.2: tasks and the official deterministic validation
                    # completed; the seventh call is only the global review.
                    self.assertEqual((result.status, stopped["status"]), ("budget_exhausted", "budget_exhausted"))
                    self.assertEqual(stopped["completed"], ["TASK-BACKEND", "TASK-FRONTEND", "TASK-TRANSVERSE"])
                    self.assertEqual(len(first_evidence), 6)
                    official_validation = result.directory / "global-validation.json"
                    self.assertTrue(official_validation.is_file())
                    official_validation_bytes = official_validation.read_bytes()
                else:
                    # D.3: parent finalisation has not happened, but the
                    # second child's checkpoint is already durable.
                    self.assertEqual((result.status, stopped["status"]), ("interrupted", "interrupted"))
                    workflow_id = stopped["active_workflow_id"]
                    child_path = result.directory.parent / "workflows" / workflow_id / "report.json"
                    child_report = json.loads(child_path.read_text(encoding="utf-8"))
                    self.assertEqual(child_report["checkpoint"]["status"], "created")
                    child_checkpoint = child_report["checkpoint"]
                result = orchestrator.resume(result.run_id, allow_docker_test_execution=True,
                                             max_agent_calls=resume_max_agent_calls)
                resumed = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
                self.assertEqual(result.run_id, stopped_run_id)
                self.assertEqual(resumed["workspace"], worktree)
                self.assertEqual(resumed["tasks"]["TASK-BACKEND"].get("checkpoint"), first_checkpoint)
                self.assertEqual(resumed["validation_evidence_registry"][:len(first_evidence)], first_evidence)
                if initial_max_agent_calls == 2:
                    self.assertEqual(resumed["tasks"]["TASK-BACKEND"].get("checkpoint"), first_checkpoint)
                    self.assertFalse(any(call.endswith("TASK-BACKEND") for call in agent_calls[len(completed_agent_calls):]))
                elif interrupt_after_task is None:
                    self.assertEqual((result.directory / "global-validation.json").read_bytes(), official_validation_bytes)
                    self.assertEqual(agent_calls[len(completed_agent_calls):], ["global-reviewer"])
                else:
                    workflow_id = stopped["active_workflow_id"]
                    child_path = result.directory.parent / "workflows" / workflow_id / "report.json"
                    after_child = json.loads(child_path.read_text(encoding="utf-8"))["checkpoint"]
                    self.assertEqual(after_child, child_checkpoint)
                    self.assertEqual(resumed["tasks"]["TASK-FRONTEND"].get("checkpoint"), child_checkpoint["commit_hash"])
                    self.assertFalse(any(call.endswith("TASK-BACKEND") or call.endswith("TASK-FRONTEND")
                                         for call in agent_calls[len(completed_agent_calls):]))

            state = json.loads((result.directory / "project-state.json").read_text(encoding="utf-8"))
            self.assertEqual(result.status, "succeeded", result.reason)
            self.assertEqual(result.completed_tasks, ("TASK-BACKEND", "TASK-FRONTEND", "TASK-TRANSVERSE"))
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(len([item for item in state["tasks"].values() if item["checkpoint"]]), 3)
            registry = state["validation_evidence_registry"]
            reports = sorted((root / "test-runs").glob("*/report.json"))
            self.assertEqual(len(registry), 6)
            self.assertEqual(len(reports), 6)
            self.assertEqual({Path(item["report_path"]).resolve() for item in registry},
                             {path.resolve() for path in reports})
            self.assertEqual(len({item["run_id"] for item in registry}), 6)
            self.assertTrue(all(json.loads(path.read_text(encoding="utf-8"))["backend"] == "docker"
                                for path in reports))
            evidence = [json.loads(path.read_text(encoding="utf-8")) for path in reports]
            laravel = [item for item in evidence if item["technical_profile"] == "laravel-api"]
            react = [item for item in evidence if item["technical_profile"] == "react-vite"]
            laravel_proofs = [json.loads((path.parent / "stdout.log").read_text(encoding="utf-8"))
                              for path, item in zip(reports, evidence)
                              if item["technical_profile"] == "laravel-api"]
            self.assertEqual((len(laravel), len(react)), (3, 3))
            self.assertTrue(all(item["database_engine"] == database_engine for item in laravel))
            self.assertTrue(all(proof["database_engine"] == database_engine for proof in laravel_proofs))
            self.assertTrue(all(item["cleanup"] == "removed" for item in evidence))
            self.assertEqual(state["components"][0]["docker_memory"], "640m")
            self.assertEqual(state["components"][0]["docker_cpus"], "0.75")
            self.assertEqual(state["components"][0]["docker_pids_limit"], 96)
            if database_engine == "mysql":
                self.assertTrue(all(item["mysql_image_identity"] for item in laravel))
                self.assertTrue(all(item["isolation"] == {"network": "internal", "database": "mysql", "cleanup": True}
                                    for item in laravel))
                mysql_identity, client_identity = state["component_mysql_image_identities"]["backend"]
                self.assertTrue(mysql_identity)
                self.assertEqual(client_identity, state["component_image_identities"]["backend"])
                global_evidence = json.loads((result.directory / "global-validation.json").read_text(encoding="utf-8"))
                mysql_global = next(item["report"] for item in global_evidence["global_tests"]["results"]
                                    if item["component_id"] == "backend")
                self.assertEqual(mysql_global["mysql_image_identity"], mysql_identity)
            self.assertEqual(len(agent_calls), 7)
            self.assertEqual(state["budget"]["agent_calls"], 7)
            self.assertEqual(git("rev-parse", "HEAD"), original_head)
            self.assertEqual(project_fingerprint(project), original_fingerprint)

    def test_project_run_validates_laravel_react_and_transverse_work(self) -> None:
        self._run_project_scenario("sqlite")

    def test_project_run_mysql_validates_laravel_react_and_transverse_work(self) -> None:
        self._run_project_scenario("mysql")

    def test_project_run_resumes_sqlite_between_tasks(self) -> None:
        self._run_project_scenario("sqlite", initial_max_agent_calls=2, resume_max_agent_calls=7)

    def test_project_run_resumes_sqlite_before_global_review(self) -> None:
        self._run_project_scenario("sqlite", initial_max_agent_calls=6, resume_max_agent_calls=7)

    def test_project_run_reconciles_mysql_child_checkpoint(self) -> None:
        self._run_project_scenario("mysql", initial_max_agent_calls=6, resume_max_agent_calls=7,
                                   interrupt_after_task="TASK-FRONTEND")

