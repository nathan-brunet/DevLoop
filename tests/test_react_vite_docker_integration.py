"""Opt-in real Docker checks for the explicitly prepared React toolchain."""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.docker_runner import DockerOptions
from devloop.test_runner import TestRunner, TestStatus, project_fingerprint


_ENABLED = os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1"
_IMAGE = os.environ.get("DEVLOOP_REACT_VITE_IMAGE", "devloop-react-vite:local")
_ROOT = Path(__file__).resolve().parents[1]
_TOOLCHAIN = _ROOT / "docker" / "react-vite" / "toolchain"


@unittest.skipUnless(_ENABLED, "set DEVLOOP_DOCKER_INTEGRATION=1 after explicitly preparing the local React image")
class ReactViteDockerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        if not (_TOOLCHAIN / "package-lock.json").is_file():
            self.skipTest("the reviewed React toolchain package-lock.json is required")
        self.temp = tempfile.TemporaryDirectory()
        # Cleanups run in LIFO order: diagnostics registered by _run() are
        # therefore still readable when this temporary directory is removed.
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "app"; self.project.mkdir()
        shutil.copyfile(_TOOLCHAIN / "package.json", self.project / "package.json")
        shutil.copyfile(_TOOLCHAIN / "package-lock.json", self.project / "package-lock.json")
        shutil.copyfile(_TOOLCHAIN / "vite.config.js", self.project / "vite.config.js")
        (self.project / "src").mkdir()
        (self.project / "index.html").write_text('<div id="root"></div><script type="module" src="/src/main.jsx"></script>', encoding="utf-8")
        (self.project / "src" / "index.css").write_text('@import "tailwindcss";', encoding="utf-8")
        (self.project / "src" / "main.jsx").write_text(
            "import React from 'react'; import { createRoot } from 'react-dom/client'; import './index.css'; "
            "createRoot(document.getElementById('root')).render(<main className=\"p-2 sm:px-6 hover:bg-rose-50 bg-slate-950/40 placeholder:text-slate-400 last:border-b-0\">OK</main>);", encoding="utf-8")
        subprocess.run(["git", "init", str(self.project)], check=True, capture_output=True)

    def _run(self):
        before = project_fingerprint(self.project)
        report = TestRunner(runs_dir=Path(self.temp.name) / "runs").run_preset(
            self.project, "react-vite", allow_local_execution=False, backend="docker",
            docker_options=DockerOptions(_IMAGE), allow_docker_execution=True, timeout_seconds=90)
        self.addCleanup(self._print_report_diagnostics, report)
        self.assertEqual(project_fingerprint(self.project), before, "Docker validation modified the target")
        return report

    @staticmethod
    def _print_report_diagnostics(report) -> None:
        """Best-effort diagnostics must never replace the original assertion failure."""
        try:
            stdout = report.stdout_log.read_text(encoding="utf-8", errors="replace")
            stderr = report.stderr_log.read_text(encoding="utf-8", errors="replace")
            print({"evidence": report.as_evidence(), "stdout": stdout, "stderr": stderr})
        except Exception as exc:  # Diagnostics must not mask the test result.
            try:
                print({"diagnostic_error": str(exc)})
            except Exception:
                pass

    def test_compiles_jsx_tailwind_without_running_project_scripts(self) -> None:
        package = json.loads((self.project / "package.json").read_text(encoding="utf-8"))
        package["scripts"] = {"build": "touch SHOULD_NOT_EXIST"}
        (self.project / "package.json").write_text(json.dumps(package), encoding="utf-8")
        report = self._run()
        self.assertEqual(report.status, TestStatus.PASSED, report.as_evidence())
        self.assertIsNone(report.tests_run); self.assertGreater(report.controls_executed or 0, 0)
        self.assertEqual(report.cleanup, "removed")
        self.assertFalse((self.project / "SHOULD_NOT_EXIST").exists())
        proof = json.loads(report.stdout_log.read_text(encoding="utf-8"))
        self.assertTrue({"p-2", "sm:px-6", "hover:bg-rose-50", "bg-slate-950/40"}
                        .issubset(set(proof.get("tailwind_classes", []))), proof)
        self.assertTrue({"sm:px-6", "hover:bg-rose-50", "bg-slate-950/40"}
                        .issubset(set(proof.get("tailwind_selectors_observed", []))), proof)

    def test_rejects_a_real_jsx_syntax_error(self) -> None:
        (self.project / "src" / "main.jsx").write_text("const = ;", encoding="utf-8")
        report = self._run()
        self.assertEqual(report.status, TestStatus.FAILED, report.as_evidence())
        self.assertEqual(report.cleanup, "removed")
        diagnostic = report.stderr_log.read_text(encoding="utf-8", errors="replace")
        self.assertRegex(diagnostic, r'(?i)(unexpected|syntax|expression|expected identifier but found ["\']?=["\']?)')

    def test_rejects_an_unresolved_import(self) -> None:
        (self.project / "src" / "main.jsx").write_text("import './missing.css';", encoding="utf-8")
        report = self._run()
        self.assertEqual(report.status, TestStatus.FAILED, report.as_evidence())
        self.assertEqual(report.cleanup, "removed")
        diagnostic = report.stderr_log.read_text(encoding="utf-8", errors="replace")
        self.assertRegex(diagnostic, r"(?i)(resolve|missing\.css|import)")

    def test_rejects_a_modified_lock_before_vite(self) -> None:
        lock = json.loads((self.project / "package-lock.json").read_text(encoding="utf-8"))
        lock["packages"]["node_modules/react"]["version"] = "0.0.0"
        (self.project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
        report = self._run()
        self.assertEqual(report.status, TestStatus.FAILED, report.as_evidence())
        proof = json.loads(report.stdout_log.read_text(encoding="utf-8"))
        self.assertTrue(any("verrouill" in item["message"].lower() or "graphe" in item["message"].lower()
                            for item in proof["controls_failed"]), proof)


if __name__ == "__main__":
    unittest.main()
