from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.docker_runner import DockerExecution, DockerOptions, DockerRunner
from devloop.technical_profiles import TECHNICAL_PROFILES
from devloop.test_runner import TestRunner, TestStatus


def _proof(*, failed: bool = False) -> str:
    return json.dumps({
        "format": "devloop-web-static-v1", "inspected_files": ["index.html"],
        "controls_executed": 1, "controls_passed": [] if failed else ["html:index.html"],
        "controls_failed": [{"file": "index.html", "message": "Structure HTML incomplète."}] if failed else [],
        "limitations": [],
    })


class WebStaticDockerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "site"; self.project.mkdir()
        (self.project / "index.html").write_text("<!doctype html><html><head></head><body></body></html>", encoding="utf-8")
        self.profile = TECHNICAL_PROFILES.resolve("web-static")
        self.options = DockerOptions("devloop-web-static:local")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_command_uses_embedded_validator_and_full_isolation(self) -> None:
        command = DockerRunner().command(self.root / "snapshot", self.options, "devloop-test-one",
                                         "sha256:image", profile=self.profile)

        self.assertIn("python3", command)
        self.assertIn("-I", command)
        self.assertIn("/opt/devloop", " ".join(command))
        self.assertIn("DEVLOOP_WEB_STATIC_CONTRACT=devloop-web-static-v1", command)
        for value in ("--network", "none", "--read-only", "--user", "65534:65534", "--cap-drop", "ALL",
                      "--security-opt", "no-new-privileges", "--pull", "never"):
            self.assertIn(value, command)
        self.assertIn("type=bind,src=" + str(self.root / "snapshot") + ",dst=/workspace,readonly", command)
        self.assertNotIn("node", command[:command.index("sha256:image")])

    def test_image_contract_is_verified_before_web_execution(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 0, '"npipe:////./pipe/docker_engine"', ""),
            subprocess.CompletedProcess([], 0, "sha256:image", ""),
            subprocess.CompletedProcess([], 0, "wrong-contract", ""),
        ]
        with patch.object(DockerRunner, "_run", side_effect=responses):
            with self.assertRaisesRegex(ValueError, "validator contract"):
                DockerRunner().verify(self.options, profile=self.profile)

    def test_web_docker_never_chooses_the_python_default_image(self) -> None:
        runner = TestRunner(runs_dir=self.root / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project):
            with self.assertRaisesRegex(ValueError, "explicit compatible image"):
                runner.run_preset(self.project, "web-static", allow_local_execution=False, backend="docker",
                                  allow_docker_execution=True)

    def test_docker_web_proof_is_persisted_without_automated_test_count(self) -> None:
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        execution = DockerExecution(("docker", "run"), 0, _proof(), "", "removed", "devloop-test-x", 0.2, 0.1)
        runner = TestRunner(runs_dir=self.root / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", return_value=execution):
            report = runner.run_preset(self.project, "web-static", allow_local_execution=False, backend="docker",
                                       docker_options=self.options, allow_docker_execution=True)

        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertIsNone(report.tests_run)
        self.assertEqual(report.controls_executed, 1)
        self.assertTrue(report.has_effective_validation)
        self.assertEqual(report.backend, "docker")
        self.assertEqual(report.snapshot_fingerprint, "snapshot")
        self.assertEqual(report.image_identity, "sha256:image")
        self.assertEqual(report.cleanup, "removed")

    def test_failed_proof_and_missing_authorization_never_fall_back_to_local(self) -> None:
        verification = type("Verification", (), {"image_id": "sha256:image", "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        failed = DockerExecution(("docker", "run"), 1, _proof(failed=True), "", "removed", "devloop-test-x", 0.2, 0.1)
        runner = TestRunner(runs_dir=self.root / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project), \
             patch("devloop.docker_runner.DockerRunner.verify", return_value=verification), \
             patch("devloop.docker_runner.build_snapshot", return_value=snapshot), \
             patch("devloop.docker_runner.remove_snapshot"), \
             patch("devloop.docker_runner.DockerRunner.run", return_value=failed):
            report = runner.run_preset(self.project, "web-static", allow_local_execution=True, backend="docker",
                                       docker_options=self.options, allow_docker_execution=True)
        self.assertEqual(report.status, TestStatus.FAILED)
        self.assertEqual(report.controls_executed, 1)
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project), \
             patch("devloop.docker_runner.DockerRunner.verify") as verify:
            denied = runner.run_preset(self.project, "web-static", allow_local_execution=True, backend="docker",
                                       docker_options=self.options, allow_docker_execution=False)
        self.assertEqual(denied.status, TestStatus.UNVERIFIED)
        verify.assert_not_called()

    def test_timeout_keeps_named_container_cleanup_evidence(self) -> None:
        runner = DockerRunner()
        with patch("devloop.docker_runner.subprocess.run", side_effect=subprocess.TimeoutExpired(["docker"], 1)), \
             patch.object(runner, "_cleanup", return_value=("removed", 0.1)):
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                runner.run(type("Snapshot", (), {"directory": self.root})(), self.options,
                           type("Verification", (), {"image_id": "sha256:image"})(), profile=self.profile,
                           timeout_seconds=1)
        self.assertEqual(raised.exception.cleanup, "removed")


if __name__ == "__main__":
    unittest.main()
