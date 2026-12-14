"""Opt-in real Docker check for the explicitly built web-static image.

Run manually only after building the local image:
``$env:DEVLOOP_DOCKER_WEB_STATIC_INTEGRATION='1'; python -m unittest tests.test_web_static_docker_integration``
"""
from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.docker_runner import DockerOptions
from devloop.test_runner import TestRunner, TestStatus, project_fingerprint


@unittest.skipUnless(os.environ.get("DEVLOOP_DOCKER_WEB_STATIC_INTEGRATION") == "1",
                     "set DEVLOOP_DOCKER_WEB_STATIC_INTEGRATION=1 to run real web-static Docker integration")
class WebStaticDockerIntegrationTests(unittest.TestCase):
    def _details(self, report) -> str:
        return json.dumps(report.as_evidence(), ensure_ascii=False) + "\nstdout:\n" + report.stdout_log.read_text(encoding="utf-8", errors="replace") + "\nstderr:\n" + report.stderr_log.read_text(encoding="utf-8", errors="replace")

    def _assert_container_removed(self, report) -> None:
        name = report.command[report.command.index("--name") + 1]
        listing = subprocess.run(["docker", "container", "ls", "--all", "--filter", f"name=^{name}$", "--format", "{{.Names}}"],
                                 text=True, encoding="utf-8", capture_output=True, check=True)
        self.assertEqual(listing.stdout.strip(), "", self._details(report))

    def test_embedded_validator_checks_html_css_javascript_without_executing_application_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "site"; project.mkdir()
            (project / "index.html").write_text(
                "<!doctype html><html><head><title>ok</title><link rel=\"stylesheet\" href=\"site.css\"></head><body><main>ok</main><script src=\"app.js\"></script></body></html>", encoding="utf-8")
            (project / "site.css").write_text("main { color: #123; }", encoding="utf-8")
            # This is syntactically valid but would mutate the project if Node
            # executed it. `node --check` must only parse it.
            (project / "app.js").write_text("require('fs').writeFileSync('executed-by-app.js', 'no');", encoding="utf-8")
            subprocess.run(["git", "-C", str(project), "init"], check=True, capture_output=True)
            image = os.environ.get("DEVLOOP_DOCKER_WEB_STATIC_IMAGE", "devloop-web-static:local")
            report = TestRunner(runs_dir=Path(directory) / "runs").run_preset(
                project, "web-static", allow_local_execution=False, backend="docker", docker_options=DockerOptions(image),
                allow_docker_execution=True, timeout_seconds=15)
            self.assertEqual(report.status, TestStatus.PASSED, self._details(report))
            self.assertIsNone(report.tests_run)
            self.assertEqual(report.cleanup, "removed")
            self.assertTrue(report.has_effective_validation)
            proof = json.loads(report.stdout_log.read_text(encoding="utf-8"))
            self.assertIn("javascript:app.js", proof["controls_passed"], self._details(report))
            self.assertFalse((project / "executed-by-app.js").exists(), self._details(report))
            self._assert_container_removed(report)

            before_failure = project_fingerprint(project)
            (project / "broken.js").write_text("const broken = ;", encoding="utf-8")
            failed = TestRunner(runs_dir=Path(directory) / "failed-runs").run_preset(
                project, "web-static", allow_local_execution=False, backend="docker", docker_options=DockerOptions(image),
                allow_docker_execution=True, timeout_seconds=15)
            self.assertEqual(failed.status, TestStatus.FAILED, self._details(failed))
            failed_proof = json.loads(failed.stdout_log.read_text(encoding="utf-8"))
            self.assertTrue(any(item["file"] == "broken.js" for item in failed_proof["controls_failed"]), self._details(failed))
            self.assertEqual(failed.project_fingerprint, project_fingerprint(project))
            self.assertNotEqual(before_failure, failed.project_fingerprint)
            self.assertFalse((project / "executed-by-app.js").exists(), self._details(failed))
            self._assert_container_removed(failed)


if __name__ == "__main__":
    unittest.main()
