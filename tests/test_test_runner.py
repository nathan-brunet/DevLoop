from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.docker_runner import DockerExecution, DockerRunInterrupted
from devloop.test_runner import (MAX_FAILURE_DIAGNOSTIC_CHARS, TestReport, TestRunPaths, TestRunner,
                                 TestStatus, failure_diagnostic, project_fingerprint)


class TestRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.project = self.root / "target"
        self.project.mkdir()
        (self.project / "tests").mkdir()
        (self.project / "tests" / "test_example.py").write_text("# fixture\n", encoding="utf-8")
        self.runner = TestRunner(runs_dir=self.root / "devloop-runs", python_executable="test-python")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _git_target(self) -> patch:
        return patch("devloop.targets.subprocess_run", return_value=subprocess.CompletedProcess([], 0, "?? new.py\n", ""))

    def test_success_is_persisted_with_command_and_fingerprint(self) -> None:
        completed = subprocess.CompletedProcess([], 0, "Ran 3 tests in 0.012s\n\nOK\n", "")
        with self._git_target(), patch("devloop.test_runner.subprocess.run", return_value=completed) as run:
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True, timeout_seconds=4)
        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertEqual(report.tests_run, 3)
        self.assertTrue(report.has_effective_validation)
        self.assertEqual(report.technical_profile, "python-unittest")
        self.assertEqual(report.evidence_kind, "unittest-text")
        self.assertEqual(report.controls_executed, 3)
        self.assertEqual(report.command, ("test-python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"))
        self.assertEqual(run.call_args.kwargs["cwd"], self.project.resolve())
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(report.project_fingerprint, project_fingerprint(self.project))
        self.assertTrue(report.paths.report.is_file())
        persisted = json.loads(report.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(persisted["tests_run"], 3)
        self.assertEqual(persisted["technical_profile"], "python-unittest")
        self.assertEqual(persisted["evidence_kind"], "unittest-text")
        self.assertEqual(persisted["controls_executed"], 3)

    def test_failed_and_no_tests_are_not_successful(self) -> None:
        failed = subprocess.CompletedProcess([], 1, "Ran 2 tests in 0.1s\n", "failure")
        with self._git_target(), patch("devloop.test_runner.subprocess.run", return_value=failed):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True)
        self.assertEqual(report.status, TestStatus.FAILED)
        no_tests = subprocess.CompletedProcess([], 0, "Ran 0 tests in 0.0s\n\nOK\n", "")
        with self._git_target(), patch("devloop.test_runner.subprocess.run", return_value=no_tests):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True)
        self.assertEqual(report.status, TestStatus.FAILED)
        self.assertIn("No tests", report.error_message)

    def test_timeout_and_process_error_are_recorded(self) -> None:
        timeout = subprocess.TimeoutExpired(["test-python"], 2, output=b"Ran 1 test", stderr=b"slow")
        with self._git_target(), patch("devloop.test_runner.subprocess.run", side_effect=timeout):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True, timeout_seconds=2)
        self.assertEqual(report.status, TestStatus.TIMEOUT)
        self.assertIn("slow", report.stderr_log.read_text(encoding="utf-8"))
        with self._git_target(), patch("devloop.test_runner.subprocess.run", side_effect=FileNotFoundError("missing")):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True)
        self.assertEqual(report.status, TestStatus.ERROR)

    def test_execution_requires_explicit_authorization(self) -> None:
        with self._git_target(), patch("devloop.test_runner.subprocess.run") as run:
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=False)
        self.assertEqual(report.status, TestStatus.UNVERIFIED)
        self.assertTrue(report.paths.report.is_file())
        run.assert_not_called()

    def test_docker_requires_its_own_authorization_without_local_fallback(self) -> None:
        with self._git_target(), patch("devloop.test_runner.subprocess.run") as run:
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=True,
                backend="docker", allow_docker_execution=False)
        self.assertEqual(report.status, TestStatus.UNVERIFIED)
        run.assert_not_called()

    def test_docker_records_monotonic_durations_and_cleanup_after_timeout(self) -> None:
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        timeout = subprocess.TimeoutExpired(("docker", "run"), 2, output="partial", stderr="slow")
        timeout.cleanup, timeout.execution_duration_seconds, timeout.cleanup_duration_seconds = "removed", 2.0, 0.3
        with self._git_target(), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", side_effect=timeout):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=False,
                backend="docker", allow_docker_execution=True, timeout_seconds=2)
        self.assertEqual(report.status, TestStatus.TIMEOUT)
        self.assertEqual(report.cleanup, "removed")
        self.assertEqual(report.container_duration_seconds, 2.0)
        self.assertEqual(report.cleanup_duration_seconds, 0.3)
        self.assertGreaterEqual(report.duration_seconds, 0.0)
        persisted = json.loads(report.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(persisted["cleanup"], "removed")

    def test_docker_success_has_duration_breakdown(self) -> None:
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        execution = DockerExecution(("docker", "run"), 0, "Ran 1 test in 0.1s\nOK", "", "removed", "devloop-test-x", 0.2, 0.1)
        with self._git_target(), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", return_value=execution):
            report = self.runner.run_preset(self.project, "python-unittest", allow_local_execution=False,
                backend="docker", allow_docker_execution=True)
        # The runner is mocked here; production total time includes this stage.
        self.assertGreaterEqual(report.duration_seconds, 0.0)
        self.assertEqual(report.container_duration_seconds, 0.2)
        self.assertEqual(report.cleanup, "removed")

    def test_docker_interrupt_persists_cleanup_evidence_before_reraising(self) -> None:
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        interrupted = DockerRunInterrupted(cleanup="removed", execution_duration_seconds=0.5, cleanup_duration_seconds=0.1)
        with self._git_target(), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.runner.run_preset(self.project, "python-unittest", allow_local_execution=False,
                    backend="docker", allow_docker_execution=True)
        reports = list((self.root / "devloop-runs").glob("*/report.json"))
        self.assertEqual(len(reports), 1)
        persisted = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(persisted["cleanup"], "removed")
        self.assertEqual(persisted["error_message"], "Docker test execution was interrupted.")

    def test_fingerprint_includes_untracked_file_content(self) -> None:
        initial = project_fingerprint(self.project)
        (self.project / "untracked.py").write_text("first", encoding="utf-8")
        changed = project_fingerprint(self.project)
        self.assertNotEqual(initial, changed)

    def test_failure_diagnostic_is_bounded_filtered_and_marks_missing_logs(self) -> None:
        run_dir = self.root / "diagnostic-run"; run_dir.mkdir()
        paths = TestRunPaths(run_dir, run_dir / "stdout.log", run_dir / "stderr.log", run_dir / "report.json")
        paths.stderr_log.write_text(
            "Traceback (most recent call last):\x1b[31m\n"
            '  File "notes_manager/service.py", line 37\n'
            "TypeError: 'function' object is not subscriptable\n"
            + ("ignored line\n" * 2_000) + "password=super-secret\n", encoding="utf-8")
        report = TestReport(TestStatus.FAILED, ("python",), 1, 1.0, 1, paths.stdout_log, paths.stderr_log,
                            None, run_dir.name, project_fingerprint(self.project), paths)
        diagnostic = failure_diagnostic(report, expected_fingerprint=report.project_fingerprint)
        self.assertLessEqual(len(diagnostic), MAX_FAILURE_DIAGNOSTIC_CHARS)
        self.assertIn("notes_manager/service.py", diagnostic)
        self.assertIn("[REDACTED]", diagnostic)
        self.assertIn("[stdout indisponible]", diagnostic)
        self.assertIn("[sortie tronquée]", diagnostic)


if __name__ == "__main__":
    unittest.main()
