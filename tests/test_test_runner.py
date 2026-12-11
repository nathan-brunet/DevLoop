from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.test_runner import TestRunner, TestStatus, project_fingerprint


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
        self.assertEqual(report.command, ("test-python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"))
        self.assertEqual(run.call_args.kwargs["cwd"], self.project.resolve())
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(report.project_fingerprint, project_fingerprint(self.project))
        self.assertTrue(report.paths.report.is_file())
        self.assertEqual(json.loads(report.paths.report.read_text(encoding="utf-8"))["tests_run"], 3)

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

    def test_fingerprint_includes_untracked_file_content(self) -> None:
        initial = project_fingerprint(self.project)
        (self.project / "untracked.py").write_text("first", encoding="utf-8")
        changed = project_fingerprint(self.project)
        self.assertNotEqual(initial, changed)


if __name__ == "__main__":
    unittest.main()
