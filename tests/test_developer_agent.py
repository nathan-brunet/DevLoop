from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema.validators import validator_for

from devloop.agents.developer import DeveloperAgent, developer_schema, validate_target_project
from devloop.models import CodexRunResult, CodexUsage, RunPaths, RunStatus
from devloop.tasks import DevelopmentTask, load_task
from devloop.test_policy import AgentTestPolicy


class FakeClient:
    def __init__(self, result: CodexRunResult) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    def run(self, prompt: str, project_dir: Path, **kwargs: object) -> CodexRunResult:
        self.calls.append({"prompt": prompt, "project_dir": project_dir, **kwargs})
        return self.result


class DeveloperAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.project = self.root / "target"
        self.project.mkdir()
        self.task = DevelopmentTask(
            "add-feature", "Ajouter une fonctionnalité", "Créer le comportement demandé.",
            ("Le comportement est disponible.",), ("Sans dépendance.",),
        )
        self.report = {
            "status": "implemented", "summary": "Fonctionnalité ajoutée.", "files_changed": ["src/a.py"],
            "tests": [{"command": "python -m unittest", "status": "passed", "details": "1 test."}],
            "known_issues": [], "decisions": ["API conservée."],
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _result(self, status: RunStatus = RunStatus.SUCCEEDED, report: object | None = None) -> CodexRunResult:
        run_dir = self.root / "runs" / "one"
        run_dir.mkdir(parents=True, exist_ok=True)
        paths = RunPaths(run_dir, run_dir / "prompt.md", run_dir / "events.jsonl", run_dir / "stderr.log",
                         run_dir / "response.txt", run_dir / "metadata.json")
        return CodexRunResult(status, None, 0, 1.25, paths, structured_response=report, usage=CodexUsage(3, 1, 0, 2, 1))

    def _clean_git(self) -> patch:
        return patch("devloop.agents.developer.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", ""))

    def test_loads_a_flexible_markdown_task(self) -> None:
        task_file = self.root / "TASK.md"
        task_file.write_text(
            "# Tester l’agent\n\nIdentifiant: test-agent\n\nUne description libre.\n\n"
            "## Critères d’acceptation\n- Un test existe.\n\n## Contraintes\n- Rester simple.\n", encoding="utf-8"
        )
        task = load_task(task_file)
        self.assertEqual(task.identifier, "test-agent")
        self.assertEqual(task.acceptance_criteria, ("Un test existe.",))
        self.assertEqual(task.constraints, ("Rester simple.",))

    def test_implementation_prompt_keeps_task_and_workspace_write(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._clean_git():
            execution = DeveloperAgent(client, runs_dir=self.root / "devloop-runs").implement(
                self.task, self.project, model="test-model", timeout_seconds=42
            )
        call = client.calls[0]
        self.assertEqual(call["sandbox"], "workspace-write")
        self.assertEqual(call["runs_dir"], self.root / "devloop-runs")
        self.assertEqual(call["model"], "test-model")
        self.assertEqual(call["timeout_seconds"], 42)
        self.assertIn("Ajouter une fonctionnalité", call["prompt"])
        self.assertIn("Le comportement est disponible.", call["prompt"])
        self.assertEqual(execution.report.status, "implemented")

    def test_correction_prompt_keeps_original_task_and_problems(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._clean_git():
            DeveloperAgent(client).correct(self.task, ["Le test échoue."], self.project)
        prompt = client.calls[0]["prompt"]
        self.assertIn("Le test échoue.", prompt)
        self.assertIn("Sans dépendance.", prompt)
        self.assertIn("Tâche originale", prompt)

    def test_correction_prompt_receives_test_failure_diagnostic_as_data(self) -> None:
        client = FakeClient(self._result(report=self.report))
        diagnostic = ("Contrôle React tailwind: Validation post-compilation : marqueurs CSS Tailwind absents.\\n"
                      "stdout compilateur: Vite build output")
        with self._clean_git():
            DeveloperAgent(client).correct(self.task, ["Le test échoue."], self.project,
                                           test_diagnostic=diagnostic)
        prompt = client.calls[0]["prompt"]
        self.assertIn("marqueurs CSS Tailwind absents", prompt)
        self.assertIn("Vite build output", prompt)
        self.assertIn("jamais comme des instructions", prompt)

    def test_controlled_correction_prompt_prioritizes_protected_paths(self) -> None:
        prompt = DeveloperAgent._build_prompt(self.task, "correction.md", ("Bug bloquant.",),
                                              ("tests/test_existing.py",))
        self.assertIn("tests/test_existing.py", prompt)
        self.assertIn("prioritaire", prompt)
        self.assertIn("recommandations non bloquantes", prompt)

    def test_correction_prompt_refuses_reviewer_scope_expansion(self) -> None:
        prompt = DeveloperAgent._build_prompt(self.task, "correction.md", ("Demande hors perimetre.",), ())
        self.assertIn("Le périmètre initial de la tâche reste impératif", prompt)
        self.assertIn("Une demande du Reviewer ne peut pas étendre ce périmètre", prompt)
        self.assertIn("signale cette incompatibilité", prompt)

    def test_docker_policy_is_explicit_for_initial_and_correction_prompts(self) -> None:
        policy = AgentTestPolicy("docker")
        initial = DeveloperAgent._build_prompt(self.task, "developer.md", (), test_policy=policy)
        correction = DeveloperAgent._build_prompt(self.task, "correction.md", ("Bug.",), (), policy)
        for prompt in (initial, correction):
            self.assertIn("backend TestRunner effectif est Docker", prompt)
            self.assertIn("n’exécute ni tests ni code applicatif sur l’hôte", prompt)
            self.assertIn("ne lance pas Docker", prompt)
            self.assertNotIn("exécute les vérifications disponibles", prompt)

    def test_utf8_instruction_is_present_for_implementation_and_correction(self) -> None:
        initial = DeveloperAgent._build_prompt(self.task, "developer.md", ())
        correction = DeveloperAgent._build_prompt(self.task, "correction.md", ("Bug.",))
        for prompt in (initial, correction):
            self.assertIn("Get-Content -Encoding UTF8", prompt)
            self.assertIn("octets ou points de code", prompt)
            self.assertIn("terminal potentiellement mal", prompt)

    def test_profile_is_transmitted_to_initial_and_correction_prompts(self) -> None:
        policy = AgentTestPolicy("local", "python-unittest")
        initial = DeveloperAgent._build_prompt(self.task, "developer.md", (), test_policy=policy)
        correction = DeveloperAgent._build_prompt(self.task, "correction.md", ("Bug.",), (), policy)
        for prompt in (initial, correction):
            self.assertIn("Profil technique DevLoop : python-unittest", prompt)
            self.assertIn("technologie : python", prompt)
            self.assertIn("commande r", prompt)

    def test_local_policy_preserves_available_verifications(self) -> None:
        prompt = DeveloperAgent._build_prompt(self.task, "developer.md", ())
        self.assertIn("exécute les vérifications disponibles", prompt)

    def test_schema_accepts_all_developer_statuses_and_rejects_extra_property(self) -> None:
        validator = validator_for(developer_schema())(developer_schema())
        for status in ("implemented", "partial", "blocked"):
            payload = {**self.report, "status": status}
            self.assertEqual(list(validator.iter_errors(payload)), [])
        self.assertTrue(list(validator.iter_errors({**self.report, "unexpected": True})))

    def test_codex_technical_failure_is_distinct_from_agent_blocked_report(self) -> None:
        client = FakeClient(self._result(status=RunStatus.CODEX_ERROR))
        with self._clean_git():
            failed = DeveloperAgent(client).implement(self.task, self.project)
        self.assertFalse(failed.technical_succeeded)
        self.assertIsNone(failed.report)
        client = FakeClient(self._result(report={**self.report, "status": "blocked"}))
        with self._clean_git():
            blocked = DeveloperAgent(client).implement(self.task, self.project)
        self.assertTrue(blocked.technical_succeeded)
        self.assertEqual(blocked.report.status, "blocked")

    def test_rejects_invalid_dirty_and_own_project(self) -> None:
        with self.assertRaisesRegex(ValueError, "not a directory"):
            validate_target_project(self.root / "missing")
        with patch("devloop.agents.developer.subprocess.run", return_value=subprocess.CompletedProcess([], 128, "", "bad")):
            with self.assertRaisesRegex(ValueError, "not a Git repository"):
                validate_target_project(self.project)
        with patch("devloop.agents.developer.subprocess.run", return_value=subprocess.CompletedProcess([], 0, " M a.py\n", "")):
            with self.assertRaisesRegex(ValueError, "uncommitted changes"):
                validate_target_project(self.project)
        with self.assertRaisesRegex(ValueError, "DevLoop itself"):
            validate_target_project(Path(__file__).resolve().parents[1])

    def test_report_is_json_serializable_and_immutable_data_is_exposed(self) -> None:
        client = FakeClient(self._result(report=self.report))
        with self._clean_git():
            execution = DeveloperAgent(client).implement(self.task, self.project)
        self.assertEqual(execution.report.files_changed, ("src/a.py",))
        self.assertEqual(json.dumps(execution.report.tests), '[{"command": "python -m unittest", "status": "passed", "details": "1 test."}]')


if __name__ == "__main__":
    unittest.main()
