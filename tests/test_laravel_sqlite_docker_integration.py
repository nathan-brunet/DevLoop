"""Opt-in PDO SQLite capability test against the prepared Laravel image."""
from __future__ import annotations

import os
import json
import subprocess
import unittest
import uuid
from pathlib import Path


_IMAGE = os.environ.get("DEVLOOP_LARAVEL_API_IMAGE", "devloop-laravel-api:local")
_FIXTURE = Path(__file__).resolve().parents[1] / "docker" / "laravel-api" / "fixtures" / "sqlite_capability.php"


@unittest.skipUnless(os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1",
                     "set DEVLOOP_DOCKER_INTEGRATION=1 after preparing the Laravel image")
class LaravelSQLiteDockerIntegrationTests(unittest.TestCase):
    def test_trusted_pdo_sqlite_fixture_runs_isolated(self) -> None:
        inspect = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", _IMAGE], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=30)
        self.assertEqual(inspect.returncode, 0, inspect.stdout + "\n" + inspect.stderr)
        image_id = inspect.stdout.strip()
        self.assertTrue(image_id.startswith("sha256:"), image_id)
        name = f"devloop-sqlite-{uuid.uuid4().hex[:12]}"
        command = ["docker", "run", "--rm", "--pull=never", "--name", name, "--label", "devloop.managed=true",
                   "--network=none", "--read-only", "--cap-drop=ALL",
                   "--security-opt=no-new-privileges", "--pids-limit=64", "--memory=256m", "--cpus=1",
                   "--tmpfs=/tmp:rw,noexec,nosuid,size=32m", "--user=65534:65534",
                   "-v", f"{_FIXTURE}:/opt/devloop-fixtures/sqlite_capability.php:ro", image_id,
                   "php", "/opt/devloop-fixtures/sqlite_capability.php"]
        try:
            completed = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       check=False, timeout=30)
        finally:
            cleanup = subprocess.run(["docker", "rm", "-f", name], text=True, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, check=False, timeout=30)
            absent = subprocess.run(["docker", "container", "inspect", name], text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, check=False, timeout=30)
            self.assertNotEqual(absent.returncode, 0, cleanup.stdout + "\n" + cleanup.stderr)
        self.assertEqual(completed.returncode, 0, completed.stdout + "\n" + completed.stderr)
        evidence = json.loads(completed.stdout)
        expected = {"sqlite:available", "sqlite:foreign-keys", "sql:create-tables", "sql:insert-read-update",
                    "sql:not-null", "sql:unique", "sql:foreign-key", "sql:transaction-rollback", "sql:delete",
                    "sqlite:integrity-check", "sqlite:file-persistence"}
        self.assertEqual(evidence["format"], "devloop-sqlite-controls-v1")
        self.assertEqual(evidence["engine"], "sqlite")
        self.assertEqual(evidence["mode"], "file")
        self.assertEqual(set(evidence["controls_passed"]), expected)
        self.assertEqual(evidence["controls_executed"], len(expected))
        self.assertEqual(evidence["controls_failed"], [])
        self.assertEqual(evidence["integrity_check"], "ok")


if __name__ == "__main__":
    unittest.main()
