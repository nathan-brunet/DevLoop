from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.agents.developer import DeveloperReport, DeveloperRun
from devloop.agents.reviewer import ReviewCriterion, ReviewIssue, ReviewerReport, ReviewerRun
from devloop.checkpoints import CheckpointReport, CheckpointStatus
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.orchestrator import Orchestrator, OrchestratorConfig, ProjectLock, _correction_violation_reason
from devloop.run_state import WorkflowStatus
from devloop.test_runner import TestReport, TestRunPaths, TestStatus, project_fingerprint
from devloop.tasks import load_task
from devloop.workspace import WorkspaceInfo
from devloop.workspace import WorkspaceManager


class FakeDeveloper:
    def __init__(self, root: Path, *, fail: bool = False, change_task: Path | None = None,
                 change_test: Path | None = None, new_test: Path | None = None) -> None:
        self.root, self.fail, self.change_task, self.change_test, self.new_test = root, fail, change_task, change_test, new_test
        self.implement_calls = self.correction_calls = 0
        self.correction_kwargs: list[dict[str, object]] = []
        self.test_policies: list[object] = []
        self.projects: list[Path] = []

    def implement(self, task, project_dir, *, model, timeout_seconds, **kwargs):
        self.implement_calls += 1
        self.test_policies.append(kwargs.get("test_policy"))
        self.projects.append(project_dir)
        if self.change_task:
            self.change_task.write_text("# Changed\n\n## Critères d'acceptation\n- changed\n", encoding="utf-8")
        return _developer_run(self.root, RunStatus.CODEX_ERROR if self.fail else RunStatus.SUCCEEDED)

    def _correct_controlled(self, task, problems, project_dir, **kwargs):
        self.correction_calls += 1
        self.correction_kwargs.append(kwargs)
        self.test_policies.append(kwargs.get("test_policy"))
        if self.change_test:
            self.change_test.write_text("weakened", encoding="utf-8")
        if self.new_test:
            self.new_test.write_text("new test", encoding="utf-8")
        return _developer_run(self.root)


class FakeTests:
    def __init__(self, root: Path, statuses: list[TestStatus]) -> None:
        self.root, self.statuses, self.calls = root, statuses, 0

    def run_preset(self, project_dir, preset, *, allow_local_execution, timeout_seconds, **kwargs):
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        run_dir = self.root / f"test-{self.calls}"
        run_dir.mkdir(exist_ok=True)
        paths = TestRunPaths(run_dir, run_dir / "out", run_dir / "err", run_dir / "report")
        return TestReport(status, ("python",), 0 if status is TestStatus.PASSED else 1, 1.0, 1,
                          paths.stdout_log, paths.stderr_log, None, f"test-{self.calls}",
                          project_fingerprint(project_dir), paths)


class FakeReviewer:
    def __init__(self, root: Path, reports: list[ReviewerReport], *, fail: bool = False) -> None:
        self.root, self.reports, self.fail, self.calls = root, reports, fail, 0
        self.test_policies: list[object] = []

    def review(self, *args, **kwargs):
        self.test_policies.append(kwargs.get("test_policy"))
        report = self.reports[min(self.calls, len(self.reports) - 1)]
        self.calls += 1
        return _review_run(self.root, report, RunStatus.CODEX_ERROR if self.fail else RunStatus.SUCCEEDED)


def _paths(root: Path, name: str) -> RunPaths:
    run_dir = root / name
    run_dir.mkdir(exist_ok=True)
    return RunPaths(run_dir, run_dir / "prompt", run_dir / "events", run_dir / "stderr", run_dir / "response", run_dir / "metadata")


def _developer_run(root: Path, status: RunStatus = RunStatus.SUCCEEDED) -> DeveloperRun:
    result = CodexRunResult(status, None, 0, 1.0, _paths(root, "developer"), usage=CodexUsage(input_tokens=2))
    report = DeveloperReport("implemented", "done", (), (), (), ()) if status is RunStatus.SUCCEEDED else None
    return DeveloperRun(result, report)


def _review_run(root: Path, report: ReviewerReport, status: RunStatus = RunStatus.SUCCEEDED) -> ReviewerRun:
    result = CodexRunResult(status, None, 0, 1.0, _paths(root, "reviewer"), usage=CodexUsage(output_tokens=3))
    return ReviewerRun(result, report if status is RunStatus.SUCCEEDED else None)


def _report(status: str, blocking: bool = False) -> ReviewerReport:
    issues = (ReviewIssue("REV-1", "high", "bug", True, "a.py", "broken", "proof", "fix it"),) if blocking else ()
    return ReviewerReport(status, "summary", (ReviewCriterion("AC-001", "passed", "proof"),), issues, (), (), ())


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.task = self.root / "TASK.md"
        self.task.write_text("# Work\n\nDescription.\n\n## Critères d'acceptation\n- works\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_correction_scope_violation_is_not_reported_as_a_protected_test_change(self) -> None:
        scope_reason = _correction_violation_reason(["README.md"], ["README.md"], [])
        test_reason = _correction_violation_reason(["tests/test_existing.py"], [], [])
        self.assertEqual(scope_reason, "task scope violation during correction: README.md")
        self.assertEqual(test_reason, "protected pre-existing tests changed during correction: tests/test_existing.py")

    def _run(self, developer, reviewer, tests, workspace_manager=None, checkpoint_manager=None, **kwargs):
        test_preset = kwargs.pop("test_preset", "python-unittest")
        config = OrchestratorConfig(self.project, self.task, test_preset, True, **kwargs)
        orchestrator = Orchestrator(developer, reviewer, tests, runs_dir=self.root / "runs",
                                    workspace_manager=workspace_manager, checkpoint_manager=checkpoint_manager,
                                    locks_dir=self.root / "runs" / "locks")
        with patch("devloop.orchestrator.validate_target_project", side_effect=lambda path: Path(path).resolve()), \
             patch("devloop.orchestrator._git_head", return_value="head"), \
             patch("devloop.orchestrator._git_status", return_value=[]), \
             patch.object(Orchestrator, "_preflight_tests", return_value="sha256:image"):
            return orchestrator.run(config)

    def test_worktree_mode_uses_isolated_project_for_develop_and_repair(self) -> None:
        workspace = self.root / "isolated"
        workspace.mkdir()
        task_in_original = self.project / "TASK.md"
        task_in_original.write_text(self.task.read_text(encoding="utf-8"), encoding="utf-8")
        (workspace / "TASK.md").write_text(task_in_original.read_text(encoding="utf-8"), encoding="utf-8")
        info = WorkspaceInfo("workspace-one", self.project, workspace, "devloop/workspace-one", "head")
        class FakeWorkspaceManager:
            def create(self, project):
                return info
        developer = FakeDeveloper(self.root)
        original_task = self.task
        self.task = task_in_original
        try:
            result = self._run(developer, FakeReviewer(self.root, [_report("approved")]),
                               FakeTests(self.root, [TestStatus.PASSED]), workspace_manager=FakeWorkspaceManager(),
                               workspace_mode="worktree")
            self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
            self.assertEqual(developer.projects, [workspace])
            self.assertEqual(result.workspace, info)
            config = json.loads(result.paths.config.read_text(encoding="utf-8"))
            self.assertEqual(config["workspace_dir"], str(workspace))
            repair_developer = FakeDeveloper(self.root)
            result = self._run(repair_developer, FakeReviewer(self.root, [_report("approved")]),
                               FakeTests(self.root, [TestStatus.PASSED]), workspace_manager=FakeWorkspaceManager(),
                               workspace_mode="worktree", mode="repair")
            self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
            self.assertEqual(repair_developer.implement_calls, 0)
        finally:
            self.task = original_task

    def test_checkpoint_is_skipped_by_default_and_refused_in_direct_mode(self) -> None:
        class FakeCheckpoint:
            def __init__(self): self.calls = 0
            def create(self, *args, **kwargs): self.calls += 1; raise AssertionError("must not be called")
        checkpoint = FakeCheckpoint()
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]), checkpoint_manager=checkpoint)
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(result.checkpoint.status, CheckpointStatus.SKIPPED)
        self.assertEqual(checkpoint.calls, 0)
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]), checkpoint=True)
        self.assertEqual(result.status, WorkflowStatus.FAILED)
        self.assertIn("workspace worktree", result.reason)

    def test_approved_worktree_checkpoint_is_persisted(self) -> None:
        workspace = self.root / "checkpoint-workspace"
        workspace.mkdir()
        info = WorkspaceInfo("workspace-checkpoint", self.project, workspace, "devloop/workspace-checkpoint", "head")
        class FakeWorkspaceManager:
            def create(self, project): return info
        class FakeCheckpoint:
            def create(self, *args, **kwargs):
                return CheckpointReport(CheckpointStatus.CREATED, "new-head", "head", info.workspace_branch,
                                        "devloop: complete task", ("app.py",), kwargs["approved_fingerprint"], 1.0)
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]), workspace_manager=FakeWorkspaceManager(),
                           checkpoint_manager=FakeCheckpoint(), workspace_mode="worktree", checkpoint=True)
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(result.checkpoint.commit_hash, "new-head")
        payload = json.loads(result.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(payload["checkpoint"]["commit_hash"], "new-head")

    def test_failed_tests_do_not_create_checkpoint(self) -> None:
        class FakeCheckpoint:
            def create(self, *args, **kwargs): raise AssertionError("must not be called")
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("changes_required", True)]),
                           FakeTests(self.root, [TestStatus.FAILED]), checkpoint_manager=FakeCheckpoint(), checkpoint=True,
                           max_corrections=0)
        self.assertEqual(result.status, WorkflowStatus.MAX_CORRECTIONS_REACHED)

    def test_checkpoint_refuses_incoherent_docker_evidence(self) -> None:
        run_dir = self.root / "docker-evidence"; run_dir.mkdir()
        paths = TestRunPaths(run_dir, run_dir / "out", run_dir / "err", run_dir / "report")
        tests = TestReport(TestStatus.PASSED, ("docker",), 0, 1.0, 1, paths.stdout_log, paths.stderr_log,
            None, "docker-evidence", project_fingerprint(self.project), paths, backend="docker",
            image_identity="sha256:image", snapshot_fingerprint="snapshot", cleanup="unconfirmed")
        config = OrchestratorConfig(self.project, self.task, "python-unittest", False, test_backend="docker",
                                    docker_image="python:3.12-slim", checkpoint=True)
        workspace = WorkspaceInfo("docker", self.project, self.project, "devloop/docker", "head")
        report = Orchestrator(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]), FakeTests(self.root, [TestStatus.PASSED]),
                              runs_dir=self.root / "runs")._checkpoint(config, workspace, load_task(self.task), "head",
                                  tests.project_fingerprint, 0, tests, "approved", "workflow-test", [])
        self.assertEqual(report.status, CheckpointStatus.FAILED)
        self.assertIn("Docker evidence", report.error_message)

    def test_docker_policy_reaches_initial_correction_and_reviewer(self) -> None:
        developer = FakeDeveloper(self.root)
        reviewer = FakeReviewer(self.root, [_report("changes_required", True), _report("approved")])
        result = self._run(developer, reviewer, FakeTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]),
            test_backend="docker", docker_image="python:3.12-slim", allow_docker_test_execution=True)
        # Fake test evidence is intentionally local, so Docker checkpoint validation rejects it.
        self.assertEqual(result.status, WorkflowStatus.FAILED)
        self.assertEqual([policy.backend for policy in developer.test_policies], ["docker", "docker"])
        self.assertEqual([policy.backend for policy in reviewer.test_policies], ["docker", "docker"])

    def test_web_static_docker_workflow_corrects_and_accepts_deterministic_controls(self) -> None:
        class WebTests(FakeTests):
            def run_preset(inner, project_dir, preset, **kwargs):
                status = inner.statuses[min(inner.calls, len(inner.statuses) - 1)]
                inner.calls += 1
                run_dir = inner.root / f"web-test-{inner.calls}"; run_dir.mkdir(exist_ok=True)
                paths = TestRunPaths(run_dir, run_dir / "out", run_dir / "err", run_dir / "report")
                return TestReport(status, ("docker", "run"), 0 if status is TestStatus.PASSED else 1, 1.0, None,
                    paths.stdout_log, paths.stderr_log, None, f"web-test-{inner.calls}", project_fingerprint(project_dir), paths,
                    backend="docker", image_identity="sha256:web", snapshot_fingerprint="snapshot", cleanup="removed",
                    technical_profile="web-static", evidence_kind="web-static-controls-v1", controls_executed=1)
        developer = FakeDeveloper(self.root)
        reviewer = FakeReviewer(self.root, [_report("changes_required", True), _report("approved")])
        result = self._run(developer, reviewer, WebTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]),
            test_preset="web-static", test_backend="docker", docker_image="devloop-web-static:local",
            allow_docker_test_execution=True, max_corrections=1)

        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual([policy.test_preset for policy in developer.test_policies], ["web-static", "web-static"])
        self.assertEqual([policy.backend for policy in reviewer.test_policies], ["docker", "docker"])

    def test_react_vite_docker_workflow_corrects_with_build_controls(self) -> None:
        class ReactTests(FakeTests):
            def run_preset(inner, project_dir, preset, **kwargs):
                status = inner.statuses[min(inner.calls, len(inner.statuses) - 1)]
                inner.calls += 1
                run_dir = inner.root / f"react-test-{inner.calls}"; run_dir.mkdir(exist_ok=True)
                paths = TestRunPaths(run_dir, run_dir / "out", run_dir / "err", run_dir / "report")
                return TestReport(status, ("docker", "run"), 0 if status is TestStatus.PASSED else 1, 1.0, None,
                    paths.stdout_log, paths.stderr_log, None, f"react-test-{inner.calls}", project_fingerprint(project_dir), paths,
                    backend="docker", image_identity="sha256:react", snapshot_fingerprint="snapshot", cleanup="removed",
                    technical_profile="react-vite", evidence_kind="react-vite-build-v1", controls_executed=2)
        developer = FakeDeveloper(self.root)
        reviewer = FakeReviewer(self.root, [_report("changes_required", True), _report("approved")])
        result = self._run(developer, reviewer, ReactTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]),
            test_preset="react-vite", test_backend="docker", docker_image="devloop-react-vite:local",
            allow_docker_test_execution=True, max_corrections=1)

        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual([policy.test_preset for policy in developer.test_policies], ["react-vite", "react-vite"])
        self.assertEqual([policy.backend for policy in reviewer.test_policies], ["docker", "docker"])

    def test_budget_exhaustion_then_resume_reaches_checkpoint_with_simulated_agents(self) -> None:
        """Exercise the persisted orchestrator path, not budget helpers in isolation."""
        subprocess = __import__("subprocess")
        subprocess.run(["git", "-C", str(self.project), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.name", "DevLoop Tests"], check=True)
        (self.project / "app.py").write_text("value = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(self.project), "commit", "-m", "initial"], check=True, capture_output=True)
        class Checkpoint:
            def create(self, workspace, task, **kwargs):
                return CheckpointReport(CheckpointStatus.CREATED, "synthetic-head", kwargs["expected_head"], workspace.workspace_branch,
                    "devloop checkpoint", (), kwargs["approved_fingerprint"], 0.0)
        developer, reviewer = FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")])
        runs = self.root / "runs-budget"
        manager = WorkspaceManager(workspaces_dir=self.root / "workspaces-budget")
        orchestrator = Orchestrator(developer, reviewer, FakeTests(self.root, [TestStatus.PASSED]), runs_dir=runs,
                                    workspace_manager=manager, checkpoint_manager=Checkpoint())
        config = OrchestratorConfig(self.project, self.task, "python-unittest", True, workspace_mode="worktree",
                                    checkpoint=True, max_agent_calls=1)
        first = orchestrator.run(config)
        self.assertEqual(first.status, WorkflowStatus.BUDGET_EXHAUSTED)
        resumed = orchestrator.resume(first.paths.run_dir.name, allow_local_test_execution=True, max_agent_calls=2)
        self.assertEqual(resumed.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(resumed.checkpoint.status, CheckpointStatus.CREATED)

    def test_docker_policy_reaches_correction_after_resume(self) -> None:
        subprocess = __import__("subprocess")
        subprocess.run(["git", "-C", str(self.project), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.name", "DevLoop Tests"], check=True)
        (self.project / "app.py").write_text("value = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(self.project), "commit", "-m", "initial"], check=True, capture_output=True)
        developer = FakeDeveloper(self.root)
        reviewer = FakeReviewer(self.root, [_report("changes_required", True), _report("approved")])
        orchestrator = Orchestrator(developer, reviewer, FakeTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]),
            runs_dir=self.root / "runs-resume-docker", workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces-resume-docker"))
        config = OrchestratorConfig(self.project, self.task, "python-unittest", False, workspace_mode="worktree",
            test_backend="docker", docker_image="python:3.12-slim", allow_docker_test_execution=True, max_agent_calls=2)
        with patch.object(Orchestrator, "_preflight_tests", return_value="sha256:image"):
            first = orchestrator.run(config)
            self.assertEqual(first.status, WorkflowStatus.BUDGET_EXHAUSTED)
            resumed = orchestrator.resume(first.paths.run_dir.name, allow_local_test_execution=False,
                                          allow_docker_test_execution=True, max_agent_calls=4)
        self.assertEqual(resumed.status, WorkflowStatus.FAILED)
        self.assertEqual([policy.backend for policy in developer.test_policies], ["docker", "docker"])

    def test_resume_reuses_verified_failure_diagnostic_for_correction(self) -> None:
        subprocess = __import__("subprocess")
        subprocess.run(["git", "-C", str(self.project), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.project), "config", "user.name", "DevLoop Tests"], check=True)
        (self.project / "app.py").write_text("value = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(self.project), "commit", "-m", "initial"], check=True, capture_output=True)
        class TraceTests(FakeTests):
            def run_preset(inner, project_dir, preset, **kwargs):
                report = super().run_preset(project_dir, preset, **kwargs)
                if report.status is TestStatus.FAILED:
                    (report.paths.run_dir / "stderr.log").write_text(
                        'Traceback (most recent call last):\n  File "notes_manager/service.py", line 37\n'
                        "TypeError: 'function' object is not subscriptable\n", encoding="utf-8")
                return report
        developer = FakeDeveloper(self.root)
        reviewer = FakeReviewer(self.root, [_report("changes_required", True), _report("approved")])
        orchestrator = Orchestrator(developer, reviewer, TraceTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]),
            runs_dir=self.root / "runs-resume-diagnostic",
            workspace_manager=WorkspaceManager(workspaces_dir=self.root / "workspaces-resume-diagnostic"))
        first = orchestrator.run(OrchestratorConfig(self.project, self.task, "python-unittest", True,
            workspace_mode="worktree", max_agent_calls=2))
        self.assertEqual(first.status, WorkflowStatus.BUDGET_EXHAUSTED)
        orchestrator.resume(first.paths.run_dir.name, allow_local_test_execution=True, max_agent_calls=4)
        diagnostic = developer.correction_kwargs[0]["test_diagnostic"]
        self.assertIn("notes_manager/service.py", diagnostic)
        self.assertIn("function' object is not subscriptable", diagnostic)

    def test_immediate_success_persists_state_report_and_usage(self) -> None:
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertTrue(result.paths.task.is_file())
        payload = json.loads(result.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(payload["usage"]["input_tokens"], 2)
        self.assertEqual(payload["usage"]["output_tokens"], 3)

    def test_correction_and_test_failure_can_lead_to_success(self) -> None:
        developer = FakeDeveloper(self.root)
        result = self._run(developer, FakeReviewer(self.root, [_report("changes_required", True), _report("approved")]),
                           FakeTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(developer.correction_calls, 1)
        self.assertEqual(result.corrections, 1)

    def test_max_corrections_and_blocked_reviewer_stop_cleanly(self) -> None:
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("changes_required", True)]),
                           FakeTests(self.root, [TestStatus.PASSED]), max_corrections=0)
        self.assertEqual(result.status, WorkflowStatus.MAX_CORRECTIONS_REACHED)
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("blocked")]),
                           FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.BLOCKED)

    def test_agent_error_timeout_interruption_and_task_change(self) -> None:
        result = self._run(FakeDeveloper(self.root, fail=True), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.FAILED)
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]), run_timeout_seconds=0.0000001)
        self.assertEqual(result.status, WorkflowStatus.TIMED_OUT)
        result = self._run(FakeDeveloper(self.root, change_task=self.task), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.FAILED)

    def test_project_lock_refuses_parallel_run(self) -> None:
        locks = self.root / "runs" / "locks"
        with ProjectLock(locks, self.project):
            result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                               FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.FAILED)

    def test_interruption_is_persisted(self) -> None:
        class InterruptingDeveloper(FakeDeveloper):
            def implement(self, *args, **kwargs):
                raise KeyboardInterrupt
        result = self._run(InterruptingDeveloper(self.root), FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.INTERRUPTED)
        self.assertTrue(result.paths.report.is_file())

    def test_repair_approves_existing_implementation_without_developer(self) -> None:
        developer = FakeDeveloper(self.root)
        result = self._run(developer, FakeReviewer(self.root, [_report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED]), mode="repair")
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(developer.implement_calls, 0)
        self.assertEqual(developer.correction_calls, 0)
        config = json.loads(result.paths.config.read_text(encoding="utf-8"))
        self.assertEqual(config["mode"], "repair")

    def test_repair_corrects_failed_tests_and_enforces_limit(self) -> None:
        developer = FakeDeveloper(self.root)
        result = self._run(developer, FakeReviewer(self.root, [_report("changes_required", True), _report("approved")]),
                           FakeTests(self.root, [TestStatus.FAILED, TestStatus.PASSED]), mode="repair")
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)
        self.assertEqual(developer.correction_calls, 1)
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("changes_required", True)]),
                           FakeTests(self.root, [TestStatus.FAILED]), mode="repair", max_corrections=0)
        self.assertEqual(result.status, WorkflowStatus.MAX_CORRECTIONS_REACHED)

    def test_repair_rejects_changes_to_preexisting_tests(self) -> None:
        protected = self.project / "tests" / "test_existing.py"
        protected.parent.mkdir()
        protected.write_text("original", encoding="utf-8")
        developer = FakeDeveloper(self.root, change_test=protected)
        result = self._run(developer,
                           FakeReviewer(self.root, [_report("changes_required", True)]),
                           FakeTests(self.root, [TestStatus.PASSED]), mode="repair")
        self.assertEqual(result.status, WorkflowStatus.FAILED)
        self.assertIn("protected pre-existing tests", result.reason)
        self.assertEqual(developer.correction_kwargs[0]["protected_paths"], ("tests/test_existing.py",))
        payload = json.loads(result.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(payload["protected_files_modified"], ["tests/test_existing.py"])
        self.assertEqual(payload["usage"]["input_tokens"], 2)
        self.assertTrue(any(item["stage"] == "correction" for item in payload["steps"]))

    def test_repair_allows_a_new_nonprotected_test_file(self) -> None:
        protected = self.project / "tests" / "test_existing.py"
        protected.parent.mkdir()
        protected.write_text("original", encoding="utf-8")
        new_test = self.project / "tests" / "test_added.py"
        developer = FakeDeveloper(self.root, new_test=new_test)
        result = self._run(developer, FakeReviewer(self.root, [_report("changes_required", True), _report("approved")]),
                           FakeTests(self.root, [TestStatus.PASSED, TestStatus.PASSED]), mode="repair")
        self.assertEqual(result.status, WorkflowStatus.SUCCEEDED)

    def test_repair_stops_on_reviewer_technical_error(self) -> None:
        result = self._run(FakeDeveloper(self.root), FakeReviewer(self.root, [_report("approved")], fail=True),
                           FakeTests(self.root, [TestStatus.PASSED]), mode="repair")
        self.assertEqual(result.status, WorkflowStatus.FAILED)

    def test_invalid_reviewer_report_keeps_logs_and_usage(self) -> None:
        class InvalidReviewer:
            def review(self, *args, **kwargs):
                result = CodexRunResult(RunStatus.SUCCEEDED, '{"invalid": true}', 0, 2.0,
                    _paths(self_root, "invalid-review"), usage=CodexUsage(input_tokens=11, output_tokens=7))
                return ReviewerRun(result, None, "unknown acceptance criterion identifier")
        self_root = self.root
        result = self._run(FakeDeveloper(self.root), InvalidReviewer(), FakeTests(self.root, [TestStatus.PASSED]))
        self.assertEqual(result.status, WorkflowStatus.FAILED)
        payload = json.loads(result.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(payload["last_reviewer_validation_error"], "unknown acceptance criterion identifier")
        self.assertEqual(payload["usage"]["input_tokens"], 13)
        review = next(item for item in payload["steps"] if item["stage"] == "review")
        self.assertTrue(review["raw_response"].endswith("response"))


if __name__ == "__main__":
    unittest.main()
