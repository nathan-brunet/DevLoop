from __future__ import annotations

import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from devloop.__main__ import build_parser
from devloop.orchestrator import _config_from_persistence
from devloop.project_config import profile
from devloop.technical_profiles import TECHNICAL_PROFILES
from devloop.test_runner import TestRunner, TestStatus


class TechnicalProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        (self.project / "tests").mkdir(parents=True)
        (self.project / "tests" / "test_example.py").write_text("# fixture\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git_target(self):
        return patch("devloop.targets.subprocess_run", return_value=subprocess.CompletedProcess([], 0, "", ""))

    def test_resolves_python_unittest_profile_with_existing_contract(self) -> None:
        technical = TECHNICAL_PROFILES.resolve("python-unittest")

        self.assertEqual(technical.identifier, "python-unittest")
        self.assertEqual(technical.technology, "python")
        self.assertEqual(technical.command("test-python"),
                         ("test-python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"))
        self.assertEqual(technical.container_entrypoint, "python")
        self.assertEqual(technical.container_command,
                         ("-B", "-m", "unittest", "discover", "-s", "tests", "-v"))
        self.assertEqual(technical.backends, frozenset({"local", "docker"}))
        self.assertEqual(technical.protected_test_roots, ("tests",))
        self.assertEqual(technical.snapshot_required_paths, ("tests",))

    def test_web_static_profile_declares_the_fixed_docker_contract(self) -> None:
        technical = TECHNICAL_PROFILES.resolve("web-static")

        self.assertEqual(technical.backends, frozenset({"local", "docker"}))
        self.assertEqual(technical.container_entrypoint, "python3")
        self.assertEqual(technical.snapshot_required_paths, ("index.html",))
        self.assertEqual(technical.container_contract, "devloop-web-static-v1")

    def test_rejects_unknown_technical_profile(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported test preset: unknown"):
            TECHNICAL_PROFILES.resolve("unknown")

    def test_toml_profile_uses_registered_preset_and_rejects_unknown_one(self) -> None:
        config = self.root / "devloop.toml"
        config.write_text('[projects.ok]\nproject="project"\ntask="TASK.md"\ntest_preset="python-unittest"\n', encoding="utf-8")
        self.assertEqual(profile("ok", config).values["test_preset"], "python-unittest")
        config.write_text('[projects.bad]\nproject="project"\ntask="TASK.md"\ntest_preset="unknown"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unsupported test preset: unknown"):
            profile("bad", config)

    def test_persisted_workflow_configuration_keeps_python_unittest_compatible(self) -> None:
        saved = {
            "original_project_dir": str(self.project),
            "task": str(self.project / "TASK.md"),
            "test_preset": "python-unittest",
            "test_backend": "local",
            "max_corrections": 3,
            "agent_timeout_seconds": 60.0,
            "test_timeout_seconds": 30.0,
            "run_timeout_seconds": 120.0,
            "mode": "develop",
        }

        restored = _config_from_persistence(saved, allow_local_test_execution=True)

        self.assertEqual(restored.test_preset, "python-unittest")
        self.assertEqual(restored.test_backend, "local")
        saved["test_preset"] = "unknown"
        with self.assertRaisesRegex(ValueError, "workflow configuration is incomplete or invalid"):
            _config_from_persistence(saved, allow_local_test_execution=True)

    def test_cli_accepts_only_registered_profiles_with_the_existing_default(self) -> None:
        parser = build_parser()
        values = parser.parse_args(["project-run", "--plan", "plan-1", "--project", str(self.project)])

        self.assertEqual(values.test_preset, "python-unittest")
        plan = parser.parse_args(["plan", "--project", str(self.project), "--spec", "PROJECT.md",
                                  "--test-preset", "python-unittest"])
        self.assertEqual(plan.test_preset, "python-unittest")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["run", "--test-preset", "unknown"])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["plan", "--project", str(self.project), "--spec", "PROJECT.md",
                               "--test-preset", "unknown"])

    def test_test_runner_uses_registered_command_and_existing_authorization(self) -> None:
        runner = TestRunner(runs_dir=self.root / "runs", python_executable="test-python")
        completed = subprocess.CompletedProcess([], 0, "Ran 1 test in 0.1s\nOK\n", "")

        with self._git_target(), patch("devloop.test_runner.subprocess.run", return_value=completed) as run:
            report = runner.run_preset(self.project, "python-unittest", allow_local_execution=True)

        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertEqual(run.call_args.args[0], TECHNICAL_PROFILES.resolve("python-unittest").command("test-python"))
        with self._git_target(), patch("devloop.test_runner.subprocess.run") as denied:
            report = runner.run_preset(self.project, "python-unittest", allow_local_execution=False)
        self.assertEqual(report.status, TestStatus.UNVERIFIED)
        denied.assert_not_called()


if __name__ == "__main__":
    unittest.main()
