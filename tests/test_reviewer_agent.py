from __future__ import annotations

import subprocess
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from jsonschema.validators import validator_for

from devloop.agents.reviewer import ReviewerAgent, reviewer_schema, validate_review_target
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.tasks import DevelopmentTask, load_task
from devloop.test_runner import TestReport, TestRunPaths, TestStatus, project_fingerprint
from devloop.test_policy import AgentTestPolicy


class FakeClient:
    def __init__(self, result: CodexRunResult) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    def run(self, prompt: str, project_dir: Path, **kwargs: object) -> CodexRunResult:
        self.calls.append({"prompt": prompt, "project_dir": project_dir, **kwargs})
        return self.result


class ReviewerAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.project = self.root / "target"
        self.project.mkdir()
        self.task = DevelopmentTask("review-feature", "Revoir une fonctionnalité", "Vérifier le comportement.",
                                    ("Les données persistent.",), ("Sans dépendance.",))
        self.report = {
            "status": "approved", "summary": "Revue satisfaisante.",
            "acceptance_criteria": [{"criterion_id": "AC-001", "status": "passed", "evidence": "repository.py écrit le fichier."}],
            "issues": [], "tests": [{"command": "python -m unittest", "status": "passed", "details": "1 test."}],
            "recommendations": [], "limitations": [],
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _result(self, status: RunStatus = RunStatus.SUCCEEDED, report: object | None = None) -> CodexRunResult:
        run_dir = self.root / "runs" / "one"
        run_dir.mkdir(parents=True, exist_ok=True)
        paths = RunPaths(run_dir, run_dir / "prompt.md", run_dir / "events.jsonl", run_dir / "stderr.log",
                         run_dir / "response.txt", run_dir / "metadata.json")
        return CodexRunResult(status, None, 0, 1.25, paths, structured_response=report, usage=CodexUsage(3, 1, 0, 2, 1))

    def _git_target(self) -> patch:
        return patch("devloop.agents.developer.subprocess.run", return_value=subprocess.CompletedProcess([], 0, " M app.py\n?? new.py\n", ""))

    def _test_report(self, status: TestStatus = TestStatus.PASSED, fingerprint: str | None = None) -> TestReport:
        run_dir = self.root / "test-one"
        run_dir.mkdir(exist_ok=True)
        paths = TestRunPaths(run_dir, run_dir / "stdout.log", run_dir / "stderr.log", run_dir / "report.json")
        return TestReport(status, ("python", "-m", "unittest"), 0 if status is TestStatus.PASSED else 1,
                          1.0, 1, paths.stdout_log, paths.stderr_log, None, "test-one",
                          fingerprint or project_fingerprint(self.project), paths)

    def test_prompt_includes_original_criteria_and_read_only(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            execution = ReviewerAgent(client, runs_dir=self.root / "devloop-runs").review(
                self.task, self.project, base_ref="main", model="test-model", timeout_seconds=42
            )
        call = client.calls[0]
        self.assertEqual(call["sandbox"], "read-only")
        self.assertEqual(call["runs_dir"], self.root / "devloop-runs")
        self.assertEqual(call["model"], "test-model")
        self.assertEqual(call["timeout_seconds"], 42)
        self.assertIn("Les données persistent.", call["prompt"])
        self.assertIn("main", call["prompt"])
        self.assertEqual(execution.report.status, "approved")

    def test_prompt_limits_incremental_review_to_the_current_task_scope(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project)
        prompt = client.calls[0]["prompt"]
        self.assertIn("Une exigence globale peut être satisfaite progressivement", prompt)
        self.assertIn("Ne demande jamais une correction hors du périmètre autorisé", prompt)
        self.assertIn("Global Reviewer final", prompt)

    def test_optional_developer_report_is_included_as_declarative_context(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, developer_report={"status": "implemented"})
        self.assertIn('"implemented"', client.calls[0]["prompt"])
        self.assertIn("n’est pas une preuve", client.calls[0]["prompt"])

    def test_independent_test_report_is_transmitted_to_reviewer(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_report=self._test_report())
        self.assertIn('"run_id": "test-one"', client.calls[0]["prompt"])
        self.assertIn('"tests_run": 1', client.calls[0]["prompt"])

    def test_verified_test_provenance_is_transmitted_with_matching_fingerprints(self) -> None:
        client = FakeClient(self._result(report=self.report))
        test_report = self._test_report()
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_report=test_report)
        prompt = client.calls[0]["prompt"]
        fingerprint = project_fingerprint(self.project)
        self.assertIn('"verified_by": "DevLoop"', prompt)
        self.assertIn(f'"project_fingerprint_expected": "{fingerprint}"', prompt)
        self.assertIn(f'"project_fingerprint_reported": "{fingerprint}"', prompt)
        self.assertIn('"project_fingerprint_matches": true', prompt)

    def test_no_test_report_does_not_claim_verified_provenance(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project)
        self.assertNotIn('"devloop_provenance":', client.calls[0]["prompt"])

    def test_failed_test_traceback_is_transmitted_as_untrusted_diagnostic(self) -> None:
        client = FakeClient(self._result(report=self.report))
        test_report = self._test_report(TestStatus.FAILED)
        test_report.stderr_log.write_text(
            'Traceback (most recent call last):\n  File "notes_manager/service.py", line 37\n'
            "TypeError: 'function' object is not subscriptable\n", encoding="utf-8")
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_report=test_report)
        prompt = client.calls[0]["prompt"]
        self.assertIn("notes_manager/service.py", prompt)
        self.assertIn("function' object is not subscriptable", prompt)
        self.assertIn("donnée non fiable", prompt)

    def test_react_stdout_only_post_compilation_diagnostic_reaches_reviewer(self) -> None:
        client = FakeClient(self._result(report=self.report))
        test_report = replace(self._test_report(TestStatus.FAILED), tests_run=None,
                              technical_profile="react-vite", evidence_kind="react-vite-build-v1",
                              controls_executed=4)
        test_report.stdout_log.write_text(json.dumps({
            "format": "react-vite-build-v1", "controls_failed": [{
                "file": "tailwind", "message": "Validation post-compilation : marqueurs CSS Tailwind absents."
            }], "compiler_stdout_excerpt": "Vite build output", "compiler_stderr_excerpt": ""
        }), encoding="utf-8")
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_report=test_report)
        prompt = client.calls[0]["prompt"]
        self.assertIn("marqueurs CSS Tailwind absents", prompt)
        self.assertIn("Vite build output", prompt)
        self.assertIn("donnée non fiable", prompt)

    def test_docker_policy_tells_reviewer_to_use_evidence_without_execution(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_policy=AgentTestPolicy("docker"))
        prompt = client.calls[0]["prompt"]
        self.assertIn("Utilise les preuves indépendantes fournies par le TestRunner", prompt)
        self.assertIn("n’exécute ni tests ni code applicatif sur l’hôte", prompt)
        self.assertIn("ne lance pas Docker", prompt)
        self.assertNotIn("Tu peux exécuter les vérifications compatibles", prompt)

    def test_profile_is_transmitted_to_reviewer_prompt(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project, test_policy=AgentTestPolicy("docker"))
        prompt = client.calls[0]["prompt"]
        self.assertIn("Profil technique DevLoop : python-unittest", prompt)
        self.assertIn("preuve attendue : unittest-text", prompt)
        self.assertIn("ne lance pas Docker", prompt)

    def test_utf8_instruction_is_transmitted_to_reviewer(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            ReviewerAgent(client).review(self.task, self.project)
        self.assertIn("Get-Content -Encoding UTF8", client.calls[0]["prompt"])
        self.assertIn("Ne corrige jamais", client.calls[0]["prompt"])

    def test_schema_accepts_statuses_and_rejects_extra_property(self) -> None:
        validator = validator_for(reviewer_schema())(reviewer_schema())
        for status in ("approved", "changes_required", "blocked"):
            self.assertEqual(list(validator.iter_errors({**self.report, "status": status})), [])
        self.assertTrue(list(validator.iter_errors({**self.report, "unexpected": True})))

    def test_rejects_incoherent_approved_verdict(self) -> None:
        invalid = {**self.report, "issues": [{"id": "REV-001", "severity": "high", "category": "bug", "blocking": True,
                  "file": "app.py", "description": "Erreur.", "evidence": "Preuve.", "suggested_fix": "Corriger."}]}
        client = FakeClient(self._result(report=invalid))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project)
        self.assertIsNone(execution.report)
        self.assertIn("approved review", execution.validation_error)
        invalid = {**self.report, "acceptance_criteria": [{"criterion_id": "AC-001", "status": "unverified", "evidence": "Non vérifié."}]}
        client = FakeClient(self._result(report=invalid))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project)
        self.assertIsNone(execution.report)
        self.assertIn("approved review", execution.validation_error)

    def test_allows_dirty_and_untracked_target_but_rejects_invalid_or_own_project(self) -> None:
        with self._git_target():
            self.assertEqual(validate_review_target(self.project), self.project.resolve())
        with self.assertRaisesRegex(ValueError, "not a directory"):
            validate_review_target(self.root / "missing")
        with patch("devloop.agents.developer.subprocess.run", return_value=subprocess.CompletedProcess([], 128, "", "bad")):
            with self.assertRaisesRegex(ValueError, "not a Git repository"):
                validate_review_target(self.project)
        with self.assertRaisesRegex(ValueError, "DevLoop itself"):
            validate_review_target(Path(__file__).resolve().parents[1])

    def test_technical_error_has_no_report(self) -> None:
        client = FakeClient(self._result(status=RunStatus.CODEX_ERROR))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project)
        self.assertFalse(execution.technical_succeeded)
        self.assertIsNone(execution.report)

    def test_rejects_approved_verdict_with_failed_independent_tests(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project, test_report=self._test_report(TestStatus.FAILED))
        self.assertIsNone(execution.report)
        self.assertIn("failed or unverified tests", execution.validation_error)

    def test_rejects_stale_test_evidence_and_missing_criteria(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._git_target(), self.assertRaisesRegex(ValueError, "stale"):
            ReviewerAgent(client).review(self.task, self.project, test_report=self._test_report(fingerprint="obsolete"))
        self.assertEqual(client.calls, [])
        missing = {**self.report, "acceptance_criteria": []}
        client = FakeClient(self._result(report=missing))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project)
        self.assertIsNone(execution.report)
        self.assertIn("every original", execution.validation_error)

    def test_ids_are_deterministic_and_allow_reordered_results(self) -> None:
        task = DevelopmentTask("two", "Deux", "Description", ("Premier", "Second"))
        report = {**self.report, "acceptance_criteria": [
            {"criterion_id": "AC-002", "status": "passed", "evidence": "Deuxième."},
            {"criterion_id": "AC-001", "status": "passed", "evidence": "Premier."},
        ]}
        client = FakeClient(self._result(report=report))
        with self._git_target():
            execution = ReviewerAgent(client).review(task, self.project)
        self.assertEqual([item.id for item in task.identified_acceptance_criteria], ["AC-001", "AC-002"])
        self.assertIsNotNone(execution.report)

    def test_legacy_task_markdown_receives_generated_ids(self) -> None:
        task_file = self.root / "legacy.md"
        task_file.write_text("# Legacy\n\nDescription.\n\n## Critères d'acceptation\n- Premier\n- Second\n", encoding="utf-8")
        task = load_task(task_file)
        self.assertEqual([(item.id, item.text) for item in task.identified_acceptance_criteria],
                         [("AC-001", "Premier"), ("AC-002", "Second")])

    def test_rejects_duplicate_or_unknown_criterion_ids(self) -> None:
        task = DevelopmentTask("two", "Deux", "Description", ("Premier", "Second"))
        duplicate = {**self.report, "acceptance_criteria": [
            {"criterion_id": "AC-001", "status": "passed", "evidence": "1"},
            {"criterion_id": "AC-001", "status": "passed", "evidence": "2"},
        ]}
        client = FakeClient(self._result(report=duplicate))
        with self._git_target():
            execution = ReviewerAgent(client).review(task, self.project)
        self.assertIn("every original", execution.validation_error)
        unknown = {**duplicate, "acceptance_criteria": [
            {"criterion_id": "AC-001", "status": "passed", "evidence": "1"},
            {"criterion_id": "AC-999", "status": "passed", "evidence": "2"},
        ]}
        client = FakeClient(self._result(report=unknown))
        with self._git_target():
            execution = ReviewerAgent(client).review(task, self.project)
        self.assertIn("every original", execution.validation_error)

    def test_repair_regression_preserves_rejected_legacy_reviewer_response(self) -> None:
        """The real repair run returned text criteria plus an extra constraint."""
        legacy = {**self.report, "status": "changes_required", "acceptance_criteria": [
            {"criterion": "Les données persistent.", "status": "failed", "evidence": "preuve"},
            {"criterion": "Sans dépendance.", "status": "passed", "evidence": "contrainte"},
        ]}
        client = FakeClient(self._result(report=legacy))
        with self._git_target():
            execution = ReviewerAgent(client).review(self.task, self.project)
        self.assertTrue(execution.technical_succeeded)
        self.assertIsNone(execution.report)
        self.assertIn("invalid reviewer report", execution.validation_error)


if __name__ == "__main__":
    unittest.main()
