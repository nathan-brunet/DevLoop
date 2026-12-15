from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from devloop.agents.planner import PlannerAgent
from devloop.models import CodexRunResult, RunPaths, RunStatus
from devloop.planning import PlanStore, load_specification, plan_from_json, plan_json, validate_plan, validation_json
from devloop.project_orchestrator import ProjectOrchestrator
from devloop.project_planner import ProjectPlanner
from devloop.task_generator import TaskGenerator
from devloop.technical_profiles import PYTHON_UNITTEST_PROFILE, TechnicalProfileRegistry


def _plan_payload() -> dict[str, object]:
    return {
        "project_name": "Demo", "summary": "Plan de test", "objectives": ["Livrer"],
        "architecture": "stdlib", "technologies": ["Python"], "decisions": ["Simple"],
        "requirements": [{"id": "REQ-001", "text": "Fonctionne", "source": "specification"}],
        "assumptions": [], "blocking_questions": [], "risks": [], "validation_strategy": "controle",
        "tasks": [{"id": "TASK-001", "title": "Base", "description": "Implementer", "objective": "Base",
                   "scope": ["app.py"], "requirement_ids": ["REQ-001"], "dependencies": [],
                   "acceptance_criteria": ["Disponible"], "constraints": ["stdlib"],
                   "test_strategy": "controle gere par DevLoop"}],
    }


class _PlannerClient:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[dict[str, object]] = []

    def run(self, prompt: str, project_dir: Path, **kwargs: object) -> CodexRunResult:
        self.calls.append({"prompt": prompt, "project_dir": project_dir, **kwargs})
        run_dir = self.root / "runs" / "planner"
        run_dir.mkdir(parents=True, exist_ok=True)
        paths = RunPaths(run_dir, run_dir / "prompt.md", run_dir / "events.jsonl", run_dir / "stderr.log",
                         run_dir / "response.txt", run_dir / "metadata.json")
        return CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, paths,
                              structured_response=_plan_payload())


class TechnicalProfilePlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.specification = self.root / "PROJECT.md"
        self.specification.write_text("# Demo\n\nDescription", encoding="utf-8")
        self.client = _PlannerClient(self.root)
        self.plans = self.root / "plans"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _planner(self) -> ProjectPlanner:
        return ProjectPlanner(PlannerAgent(self.client, runs_dir=self.root / "runs"), plans_dir=self.plans)

    def test_planning_selects_persists_and_transmits_registered_profile(self) -> None:
        with patch("devloop.project_planner.validate_git_target_project", return_value=self.project), \
             patch("devloop.project_planner.git_head", return_value="head"), \
             patch("devloop.project_planner.project_fingerprint", return_value="fingerprint"):
            result = self._planner().create(self.project, self.specification, test_preset="python-unittest")

        config = (result.paths.config).read_text(encoding="utf-8")
        self.assertEqual(result.status, "valid")
        self.assertIn('"test_preset": "python-unittest"', config)
        self.assertEqual(self.client.calls[0]["sandbox"], "read-only")
        self.assertIn("Profil technique DevLoop : python-unittest", self.client.calls[0]["prompt"])
        self.assertIn("commande r", self.client.calls[0]["prompt"])

    def test_unknown_profile_is_refused_before_the_planner_call(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported test preset"):
            self._planner().create(self.project, self.specification, test_preset="unknown")
        self.assertEqual(self.client.calls, [])

    def test_planner_receives_utf8_and_transversal_constraint_instructions(self) -> None:
        with patch("devloop.project_planner.validate_git_target_project", return_value=self.project), \
             patch("devloop.project_planner.git_head", return_value="head"), \
             patch("devloop.project_planner.project_fingerprint", return_value="fingerprint"):
            self._planner().create(self.project, self.specification)

        prompt = self.client.calls[0]["prompt"]
        self.assertIn("Get-Content -Encoding UTF8", prompt)
        self.assertIn("contraintes transversales", prompt)

    def test_legacy_plan_defaults_to_python_profile_for_tasks_and_project_run(self) -> None:
        store = PlanStore(self.plans)
        specification = load_specification(self.specification)
        paths = store.create(specification, self.project, "head", "fingerprint", {})
        plan = plan_from_json(_plan_payload())
        store.write(paths.plan, plan_json(plan))
        store.write(paths.validation, validation_json(validate_plan(plan)))
        store.write(paths.report, {"status": "valid"})

        generated = TaskGenerator(plans_dir=self.plans).generate(paths.directory.name)
        orchestrator = ProjectOrchestrator(lambda manager, runs: None, plans_dir=self.plans,
                                           project_runs_dir=self.root / "project-runs")
        orchestrator._verify_plan_profile(paths.directory.name, "python-unittest")

        self.assertEqual(generated.test_preset, "python-unittest")
        self.assertEqual(store.summary(paths.directory.name)["test_preset"], "python-unittest")

    def test_project_run_refuses_a_profile_incompatible_with_its_plan(self) -> None:
        store = PlanStore(self.plans)
        specification = load_specification(self.specification)
        paths = store.create(specification, self.project, "head", "fingerprint", {"test_preset": "python-unittest"})
        orchestrator = ProjectOrchestrator(lambda manager, runs: None, plans_dir=self.plans,
                                           project_runs_dir=self.root / "project-runs")

        synthetic = replace(PYTHON_UNITTEST_PROFILE, identifier="synthetic-controls", technology="synthetic")
        registry = TechnicalProfileRegistry((PYTHON_UNITTEST_PROFILE, synthetic))
        with patch("devloop.project_orchestrator.TECHNICAL_PROFILES", registry), \
             self.assertRaisesRegex(ValueError, "incompatible"):
            orchestrator._verify_plan_profile(paths.directory.name, "synthetic-controls")


if __name__ == "__main__":
    unittest.main()
