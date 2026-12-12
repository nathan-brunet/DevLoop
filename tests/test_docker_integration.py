"""Opt-in end-to-end checks for the local, already-present Docker image.

Run explicitly (never in the default unit suite):
``$env:DEVLOOP_DOCKER_INTEGRATION='1'; python -m unittest tests.test_docker_integration``
``DEVLOOP_DOCKER_IMAGE`` may select another already-local image.  This module
never pulls or builds an image and creates only disposable Git repositories.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.docker_runner import DockerOptions
from devloop.test_runner import TestRunner, TestStatus, project_fingerprint


_ENABLED = os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1"
_IMAGE = os.environ.get("DEVLOOP_DOCKER_IMAGE", "python:3.12-slim")


@unittest.skipUnless(_ENABLED, "set DEVLOOP_DOCKER_INTEGRATION=1 to run real Docker integration checks")
class DockerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "innocuous-project"
        self.project.mkdir()
        (self.project / "tests").mkdir()
        # This file is deliberately outside the project and is never passed to Docker.
        (self.root / "host-witness.txt").write_text("not mounted", encoding="utf-8")
        self._git("init")
        self._git("config", "user.email", "integration@example.invalid")
        self._git("config", "user.name", "DevLoop Integration")
        self._write_secure_test()
        self._git("add", ".")
        self._git("commit", "-m", "fixture")
        self.runner = TestRunner(runs_dir=self.root / "runs")
        self.options = DockerOptions(_IMAGE)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.project), *args], check=True, text=True,
                       encoding="utf-8", capture_output=True)

    def _write_secure_test(self) -> None:
        (self.project / "tests" / "test_isolation.py").write_text('''import os, pathlib, socket, unittest
class Isolation(unittest.TestCase):
 def test_controls(self):
  self.assertNotEqual(os.geteuid(), 0)
  self.assertFalse(pathlib.Path("/devloop-host-witness.txt").exists())
  pathlib.Path("/tmp/devloop-write-check").write_text("ok")
  self.assertEqual(pathlib.Path("/tmp/devloop-write-check").read_text(), "ok")
  status = pathlib.Path("/proc/self/status").read_text()
  self.assertIn("CapEff:\\t0000000000000000", status)
  self.assertIn("NoNewPrivs:\\t1", status)
  mounts = pathlib.Path("/proc/mounts").read_text()
  self.assertTrue(any(" /workspace " in line and " ro," in line for line in mounts.splitlines()))
  self.assertEqual(os.environ.get("PYTHONDONTWRITEBYTECODE"), "1")
  with self.assertRaises(OSError): socket.create_connection(("1.1.1.1", 53), timeout=1)
  self.assertEqual(pathlib.Path("/sys/fs/cgroup/memory.max").read_text().strip(), "536870912")
  self.assertEqual(pathlib.Path("/sys/fs/cgroup/pids.max").read_text().strip(), "128")
  self.assertEqual(pathlib.Path("/sys/fs/cgroup/cpu.max").read_text().split()[0], "100000")
''', encoding="utf-8")

    def _run(self, timeout: float = 8.0):
        return self.runner.run_preset(self.project, "python-unittest", allow_local_execution=False,
            backend="docker", docker_options=self.options, allow_docker_execution=True, timeout_seconds=timeout)

    def _assert_no_named_container(self, report) -> None:
        name = report.command[report.command.index("--name") + 1]
        listing = subprocess.run(["docker", "container", "ls", "--all", "--filter", f"name=^{name}$", "--format", "{{.Names}}"],
                                 text=True, encoding="utf-8", capture_output=True, check=True)
        self.assertEqual(listing.stdout.strip(), "")

    def test_real_controls_failure_timeout_and_cleanup(self) -> None:
        report = self._run()
        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertEqual(report.cleanup, "removed")
        self.assertIsNotNone(report.snapshot_fingerprint)
        self.assertEqual(report.project_fingerprint, project_fingerprint(self.project))
        self.assertGreater(report.duration_seconds, 0.0)
        self.assertGreater(report.container_duration_seconds or 0.0, 0.0)
        self.assertGreaterEqual(report.cleanup_duration_seconds or -1.0, 0.0)
        self._assert_no_named_container(report)

        (self.project / "tests" / "test_failure.py").write_text("import unittest\nclass F(unittest.TestCase):\n def test_f(self): self.fail('expected')\n", encoding="utf-8")
        failed = self._run()
        self.assertEqual(failed.status, TestStatus.FAILED)
        self.assertEqual(failed.cleanup, "removed")
        self.assertGreater(failed.duration_seconds, 0.0)
        self._assert_no_named_container(failed)

        (self.project / "tests" / "test_failure.py").unlink()
        (self.project / "tests" / "test_timeout.py").write_text("import time, unittest\nclass T(unittest.TestCase):\n def test_t(self): time.sleep(30)\n", encoding="utf-8")
        timed_out = self._run(timeout=2.0)
        self.assertEqual(timed_out.status, TestStatus.TIMEOUT)
        self.assertEqual(timed_out.cleanup, "removed")
        self.assertGreater(timed_out.duration_seconds, 0.0)
        self.assertIsNotNone(timed_out.container_duration_seconds)
        self._assert_no_named_container(timed_out)

