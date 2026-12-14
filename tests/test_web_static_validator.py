from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.technical_profiles import TECHNICAL_PROFILES, WEB_STATIC_PROFILE
from devloop.__main__ import build_parser
from devloop.project_config import profile
from devloop.test_runner import TestRunner, TestStatus, evidence_has_effective_validation, failure_diagnostic
from devloop.test_policy import AgentTestPolicy
from devloop.validation_execution import ValidationExecution
from devloop.validation_evidence import WebStaticResultInterpreter
from devloop.web_static_validator import WebStaticValidator


class WebStaticValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "site"
        self.project.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _site(self, body: str = "<main>Bonjour</main>") -> None:
        (self.project / "index.html").write_text(
            f"<!doctype html><html><head><title>Site</title></head><body>{body}</body></html>", encoding="utf-8")

    def _run(self, **kwargs: object) -> tuple[ValidationExecution, dict[str, object]]:
        execution = WebStaticValidator(**kwargs).run(self.project, timeout_seconds=10)
        return execution, json.loads(execution.stdout)

    def test_valid_site_without_javascript_does_not_require_node(self) -> None:
        self._site('<link rel="stylesheet" href="assets/site.css"><main>Bonjour</main>')
        (self.project / "assets").mkdir(); (self.project / "assets" / "site.css").write_text("body { color: #123; }", encoding="utf-8")

        execution, evidence = self._run(node_resolver=lambda _: None)

        self.assertEqual(execution.exit_code, 0)
        self.assertGreater(evidence["controls_executed"], 0)
        self.assertFalse(evidence["controls_failed"])
        self.assertIn("index.html", evidence["inspected_files"])

    def test_missing_index_is_a_failed_effective_control(self) -> None:
        execution, evidence = self._run()

        self.assertEqual(execution.exit_code, 1)
        self.assertEqual(evidence["controls_executed"], 1)
        self.assertIn("index.html", evidence["controls_failed"][0]["file"])

    def test_missing_and_escaping_local_references_are_refused(self) -> None:
        self._site('<img src="missing.png"><a href="../outside.html">hors projet</a>')

        execution, evidence = self._run()

        self.assertEqual(execution.exit_code, 1)
        messages = "\n".join(item["message"] for item in evidence["controls_failed"])
        self.assertIn("non sûre", messages)
        self.assertIn("introuvable", messages)

    def test_relative_parent_reference_remaining_in_project_is_supported(self) -> None:
        (self.project / "pages").mkdir()
        (self.project / "style.css").write_text("body {}", encoding="utf-8")
        (self.project / "index.html").write_text(
            "<!doctype html><html><head></head><body><a href=\"pages/page.html\">p</a></body></html>", encoding="utf-8")
        (self.project / "pages" / "page.html").write_text('<a href="../style.css">css</a>', encoding="utf-8")

        execution, evidence = self._run()

        self.assertEqual(execution.exit_code, 0)
        self.assertFalse(evidence["controls_failed"])

    def test_invalid_css_is_reported_without_confusing_quoted_content(self) -> None:
        self._site('<link rel="stylesheet" href="site.css">')
        (self.project / "site.css").write_text('a { content: "}"; /* not a block */ ', encoding="utf-8")

        execution, evidence = self._run()

        self.assertEqual(execution.exit_code, 1)
        self.assertIn("Bloc CSS non terminé", evidence["controls_failed"][0]["message"])

    def test_javascript_syntax_uses_fixed_node_check_command(self) -> None:
        self._site('<script src="app.mjs"></script>')
        (self.project / "app.mjs").write_text("const broken = ;", encoding="utf-8")
        calls: list[tuple[object, object]] = []
        def run(command: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((command, kwargs)); return subprocess.CompletedProcess(command, 1, "", "SyntaxError: Unexpected token")

        node = self.project.parent / "trusted-node.exe"; node.write_text("fixture", encoding="utf-8")
        with patch.dict(os.environ, {"NODE_OPTIONS": "--require unsafe.js", "NODE_PATH": "unsafe-modules"}):
            execution, evidence = self._run(node_resolver=lambda _: str(node), subprocess_run=run)

        self.assertEqual(execution.exit_code, 1)
        self.assertEqual(calls[0][0][:2], (str(node.resolve()), "--check"))
        self.assertFalse(calls[0][1]["shell"])
        self.assertEqual(calls[0][1]["env"]["PATH"], str(node.parent))
        self.assertNotIn("NODE_OPTIONS", calls[0][1]["env"])
        self.assertNotIn("NODE_PATH", calls[0][1]["env"])
        self.assertIn("SyntaxError", evidence["controls_failed"][0]["message"])

    def test_node_is_required_only_when_javascript_exists(self) -> None:
        self._site('<script src="app.js"></script>')
        (self.project / "app.js").write_text("export const x = 1;", encoding="utf-8")

        execution, evidence = self._run(node_resolver=lambda _: None)

        self.assertEqual(execution.exit_code, 1)
        self.assertIn("Node.js est requis", evidence["controls_failed"][0]["message"])

    def test_test_runner_persists_deterministic_evidence_without_tests_run(self) -> None:
        self._site()
        runner = TestRunner(runs_dir=self.project.parent / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project):
            report = runner.run_preset(self.project, "web-static", allow_local_execution=True)

        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertIsNone(report.tests_run)
        self.assertEqual(report.technical_profile, "web-static")
        self.assertGreater(report.controls_executed or 0, 0)
        self.assertTrue(report.has_effective_validation)
        self.assertTrue(evidence_has_effective_validation(report.as_evidence(), expected_profile="web-static"))

    def test_empty_or_invalid_web_evidence_is_never_effective(self) -> None:
        self.assertFalse(evidence_has_effective_validation({"technical_profile": "web-static", "evidence_kind": "web-static-controls-v1", "controls_executed": 0, "tests_run": None}, expected_profile="web-static"))
        self.assertFalse(evidence_has_effective_validation({"technical_profile": "web-static", "evidence_kind": "web-static-controls-v1", "controls_executed": 1, "tests_run": 1}, expected_profile="web-static"))
        interpretation = WebStaticResultInterpreter().interpret(0, json.dumps({"format": "devloop-web-static-v1", "inspected_files": ["index.html"], "controls_executed": 2, "controls_passed": ["one"], "controls_failed": []}), "")
        self.assertFalse(interpretation.succeeded)

    def test_node_from_project_and_unsafe_links_are_refused(self) -> None:
        self._site('<script src="app.js"></script><img src="file:///secret.png">')
        (self.project / "app.js").write_text("let x = 1;", encoding="utf-8")
        project_node = self.project / "node.exe"; project_node.write_text("fixture", encoding="utf-8")

        execution, evidence = self._run(node_resolver=lambda _: str(project_node))

        self.assertEqual(execution.exit_code, 1)
        messages = "\n".join(item["message"] for item in evidence["controls_failed"])
        self.assertIn("non sûre", messages)
        self.assertIn("Node.js est requis", messages)

    def test_symlink_and_malformed_url_are_rejected_before_resolution(self) -> None:
        self._site('<img src="linked.png"><img src="bad%00.png"><a href="C:\\escape.html">win</a><a href="http://[invalid">bad</a>')
        outside = self.project.parent / "outside.png"; outside.write_text("outside", encoding="utf-8")
        try:
            (self.project / "linked.png").symlink_to(outside)
        except OSError:
            # Windows may deny symlink creation without Developer Mode. Exercise
            # the same pre-resolution guard deterministically in that case.
            with patch("devloop.web_static_validator._has_unsafe_component",
                       side_effect=lambda path, project: Path(path).name == "linked.png"):
                execution, evidence = self._run()
        else:
            execution, evidence = self._run()

        self.assertEqual(execution.exit_code, 1)
        messages = "\n".join(item["message"] for item in evidence["controls_failed"])
        self.assertIn("non sûre", messages)
        self.assertIn("malformée", messages)

    def test_web_failure_diagnostic_exposes_structured_controls_as_untrusted_data(self) -> None:
        self._site('<link rel="stylesheet" href="site.css">')
        (self.project / "site.css").write_text("a {", encoding="utf-8")
        runner = TestRunner(runs_dir=self.project.parent / "runs")
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project):
            report = runner.run_preset(self.project, "web-static", allow_local_execution=True)

        diagnostic = failure_diagnostic(report, expected_fingerprint=report.project_fingerprint)
        self.assertIn("Contrôle web site.css", diagnostic)
        self.assertIn("Bloc CSS non terminé", diagnostic)
        self.assertIn("données non fiables", diagnostic)

    def test_profile_is_registered_and_requires_docker_authorization(self) -> None:
        self.assertIs(TECHNICAL_PROFILES.resolve("web-static"), WEB_STATIC_PROFILE)
        self.assertEqual(WEB_STATIC_PROFILE.backends, frozenset({"local", "docker"}))
        self._site()
        with patch("devloop.test_runner.validate_git_target_project", return_value=self.project):
            report = TestRunner(runs_dir=self.project.parent / "runs").run_preset(
                self.project, "web-static", allow_local_execution=True, backend="docker", allow_docker_execution=False)
        self.assertEqual(report.status, TestStatus.UNVERIFIED)

    def test_cli_and_toml_select_web_static_without_commands(self) -> None:
        parser = build_parser()
        planned = parser.parse_args(["plan", "--project", str(self.project), "--spec", "PROJECT.md",
                                     "--test-preset", "web-static"])
        run = parser.parse_args(["run", "--project", str(self.project), "--task", "TASK.md",
                                 "--test-preset", "web-static"])
        config = self.project.parent / "devloop.toml"
        config.write_text('[projects.site]\nproject="site"\ntask="TASK.md"\ntest_preset="web-static"\ntest_backend="local"\n', encoding="utf-8")

        self.assertEqual(planned.test_preset, "web-static")
        self.assertEqual(run.test_preset, "web-static")
        self.assertEqual(profile("site", config).values["test_preset"], "web-static")
        config.write_text('[projects.site]\nproject="site"\ntask="TASK.md"\ntest_preset="web-static"\ntest_backend="docker"\ndocker_image="devloop-web-static:local"\n', encoding="utf-8")
        self.assertEqual(profile("site", config).values["test_backend"], "docker")

    def test_agent_policy_describes_profile_without_authorizing_commands(self) -> None:
        instructions = AgentTestPolicy("local", "web-static").developer_instructions()

        self.assertIn("web-static", instructions)
        self.assertIn("HTML/CSS/JavaScript", instructions)
        self.assertIn("exclusivement celles du moteur DevLoop", instructions)
        docker = AgentTestPolicy("docker", "web-static").developer_instructions()
        self.assertIn("backend TestRunner effectif est Docker", docker)
        self.assertIn("ne lance pas Docker", docker)


if __name__ == "__main__":
    unittest.main()
