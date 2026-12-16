from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from devloop.agents.planner import PlannerAgent
from devloop.models import CodexRunResult, RunPaths, RunStatus
from devloop.planning import (MULTICOMPONENT_PLAN_FORMAT_VERSION, PlanStore, load_specification,
                              plan_from_json, plan_json, validate_plan, validation_json)
from devloop.project_config import load_profiles
from devloop.project_orchestrator import ProjectOrchestrator
from devloop.project_orchestrator import ProjectRunConfig
from devloop.project_planner import ProjectPlanner
from devloop.task_generator import TaskGenerator
from devloop.__main__ import build_parser, main


def _payload() -> dict[str, object]:
    return {"project_name": "Fullstack", "summary": "Deux composants", "objectives": ["Livrer"],
            "architecture": "séparée", "technologies": ["Laravel", "React"], "decisions": ["API JSON"],
            "requirements": [{"id": "REQ-001", "text": "Fonctionne", "source": "specification"}],
            "assumptions": [], "blocking_questions": [], "risks": [], "validation_strategy": "contrôles",
            "tasks": [
                {"id": "TASK-001", "title": "API", "description": "Créer API", "objective": "API",
                 "scope": ["backend"], "scope_kind": "components", "component_ids": ["service"],
                 "requirement_ids": ["REQ-001"], "dependencies": [], "acceptance_criteria": ["API prête"],
                 "constraints": ["Docker"], "test_strategy": "PHPUnit DevLoop"},
                {"id": "TASK-002", "title": "Interface", "description": "Créer interface", "objective": "UI",
                 "scope": ["frontend"], "scope_kind": "components", "component_ids": ["client"],
                 "requirement_ids": ["REQ-001"], "dependencies": ["TASK-001"], "acceptance_criteria": ["UI prête"],
                 "constraints": ["Docker"], "test_strategy": "build DevLoop"},
                {"id": "TASK-003", "title": "Guide", "description": "Documenter", "objective": "Guide",
                 "scope": ["README.md"], "scope_kind": "project", "component_ids": [],
                 "requirement_ids": ["REQ-001"], "dependencies": ["TASK-002"], "acceptance_criteria": ["Guide prêt"],
                 "constraints": [], "test_strategy": "revue déterministe"},
            ]}


class _Client:
    def __init__(self, root: Path, payload: dict[str, object]) -> None:
        self.root, self.payload, self.calls = root, payload, []

    def run(self, prompt: str, project_dir: Path, **kwargs: object) -> CodexRunResult:
        self.calls.append((prompt, project_dir, kwargs))
        directory = self.root / "runs" / "planner"; directory.mkdir(parents=True, exist_ok=True)
        paths = RunPaths(directory, directory / "prompt.md", directory / "events.jsonl", directory / "stderr.log",
                         directory / "response.txt", directory / "metadata.json")
        return CodexRunResult(RunStatus.SUCCEEDED, None, 0, 0.0, paths, structured_response=self.payload)


class MultiComponentPlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.project = self.root / "project"; (self.project / "backend").mkdir(parents=True); (self.project / "frontend").mkdir()
        self.spec = self.root / "PROJECT.md"; self.spec.write_text("# Projet\n\nDescription", encoding="utf-8")
        self.config = self.root / "devloop.toml"
        self.config.write_text("""[projects.fullstack]
project = "project"
task = "TASK.md"

[projects.fullstack.components.client]
path = "frontend"
test_preset = "react-vite"
test_backend = "docker"
docker_image = "devloop-react-vite:local"

[projects.fullstack.components.service]
path = "backend"
test_preset = "laravel-api"
test_backend = "docker"
docker_image = "devloop-laravel-api:local"
laravel_database_engine = "sqlite"
depends_on = []
""", encoding="utf-8")
        self.profile = load_profiles(self.config)["fullstack"]
        self.client = _Client(self.root, _payload()); self.plans = self.root / "plans"

    def tearDown(self) -> None: self.temp.cleanup()

    def _create(self, payload: dict[str, object] | None = None):
        if payload is not None: self.client.payload = payload
        planner = ProjectPlanner(PlannerAgent(self.client, runs_dir=self.root / "runs"), plans_dir=self.plans)
        with patch("devloop.project_planner.validate_git_target_project", return_value=self.project), \
             patch("devloop.project_planner.git_head", return_value="head"), \
             patch("devloop.project_planner.project_fingerprint", return_value="fingerprint"):
            return planner.create(self.project, self.spec, project_profile=self.profile)

    def test_planner_receives_deterministic_component_context_and_persists_v2(self) -> None:
        result = self._create(); config = json.loads(result.paths.config.read_text(encoding="utf-8"))
        self.assertEqual(result.status, "valid"); self.assertEqual(config["format_version"], MULTICOMPONENT_PLAN_FORMAT_VERSION)
        self.assertTrue(config["multi_component"]); self.assertEqual([row["id"] for row in config["components"]], ["client", "service"])
        prompt, _, kwargs = self.client.calls[0]
        self.assertIn("Projet multi-composants", prompt); self.assertIn("service", prompt); self.assertIn("client", prompt)
        self.assertEqual(kwargs["sandbox"], "read-only"); self.assertIn("scope_kind", kwargs["output_schema"]["properties"]["tasks"]["items"]["required"])

    def test_rejects_missing_or_incoherent_component_attributions(self) -> None:
        data = _payload(); data["tasks"][0].pop("scope_kind")
        self.assertEqual(self._create(data).status, "invalid")
        data = _payload(); data["tasks"][0]["component_ids"] = ["missing"]
        self.assertEqual(self._create(data).status, "invalid")
        data = _payload(); data["tasks"][2]["component_ids"] = ["client"]
        self.assertEqual(self._create(data).status, "invalid")

    def test_v2_schema_omits_unique_items_but_python_rejects_duplicate_attribution(self) -> None:
        self._create()
        schema = self.client.calls[0][2]["output_schema"]
        component_ids = schema["properties"]["tasks"]["items"]["properties"]["component_ids"]
        self.assertNotIn("uniqueItems", component_ids)
        self.assertEqual(component_ids["items"]["enum"], ["client", "service"])

        duplicate = _payload()
        duplicate["tasks"][0]["component_ids"] = ["service", "service"]
        result = self._create(duplicate)
        self.assertEqual(result.status, "invalid")
        self.assertIn("task TASK-001 has duplicate component attribution", result.validation.errors)

    def test_v2_task_generation_is_idempotent_and_preserves_component_context(self) -> None:
        result = self._create(); generated = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        again = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        self.assertEqual(generated.manifest.read_bytes(), again.manifest.read_bytes())
        text = generated.task_paths[0].read_text(encoding="utf-8")
        self.assertIn("service : chemin relatif racine dépôt `backend`", text); self.assertIn("PHP/Laravel/API REST JSON", text)
        manifest = json.loads(generated.manifest.read_text(encoding="utf-8")); self.assertTrue(manifest["multi_component"])
        manifest["tasks"][0]["component_ids"] = ["client"]
        generated.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "modified|incoherent"):
            TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)

    def test_v2_manifest_rejects_all_reproduced_structural_corruptions(self) -> None:
        result = self._create(); generated = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        original = json.loads(generated.manifest.read_text(encoding="utf-8"))
        corruptions = []
        changed = json.loads(json.dumps(original)); changed["components_fingerprint"] = "0" * 64; corruptions.append(changed)
        changed = json.loads(json.dumps(original)); changed["tasks"].pop(); corruptions.append(changed)
        changed = json.loads(json.dumps(original)); changed["tasks"].reverse(); corruptions.append(changed)
        changed = json.loads(json.dumps(original)); changed["tasks"][1]["dependencies"] = []; corruptions.append(changed)
        changed = json.loads(json.dumps(original)); changed["tasks"][1]["path"] = changed["tasks"][0]["path"]; changed["tasks"][1]["sha256"] = changed["tasks"][0]["sha256"]; corruptions.append(changed)
        changed = json.loads(json.dumps(original)); changed["tasks"][1]["id"] = changed["tasks"][0]["id"]; corruptions.append(changed)
        for value in corruptions:
            generated.manifest.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaises(ValueError):
                TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        generated.manifest.write_text(json.dumps(original), encoding="utf-8")

    def test_v2_manifest_rejects_bad_types_and_missing_project_component_ids(self) -> None:
        data = _payload(); data["tasks"][2].pop("component_ids")
        self.assertEqual(self._create(data).status, "invalid")
        self.client.payload = _payload()
        result = self._create(); generated = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        manifest = json.loads(generated.manifest.read_text(encoding="utf-8")); manifest["tasks"] = "not-a-list"
        generated.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ValueError): TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)

    def test_v2_rejects_null_order_and_case_ambiguous_task_identifiers(self) -> None:
        result = self._create(); generated = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        manifest = json.loads(generated.manifest.read_text(encoding="utf-8")); manifest["task_order"] = None
        generated.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ValueError): TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        data = _payload(); data["tasks"][1]["id"] = "task-001"
        self.assertEqual(self._create(data).status, "invalid")

    def test_invalid_missing_component_ids_stays_invalid_after_save_reload_and_generation(self) -> None:
        data = _payload(); data["tasks"][2].pop("component_ids")
        result = self._create(data)
        persisted = json.loads(result.paths.plan.read_text(encoding="utf-8"))
        self.assertNotIn("component_ids", persisted["tasks"][2])
        self.assertEqual(ProjectPlanner(PlannerAgent(self.client), plans_dir=self.plans).validate(result.paths.directory.name).status, "invalid")
        with self.assertRaisesRegex(ValueError, "not valid"):
            TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)

    def test_true_historical_v1_document_and_manifest_remain_readable(self) -> None:
        store = PlanStore(self.plans); paths = store.create(load_specification(self.spec), self.project, "head", "fingerprint", {})
        legacy = _payload(); legacy["tasks"] = [{key: value for key, value in legacy["tasks"][0].items() if key not in {"scope_kind", "component_ids"}}]
        plan = plan_from_json(legacy); store.write(paths.plan, plan_json(plan)); store.write(paths.validation, validation_json(validate_plan(plan))); store.write(paths.report, {"status": "valid"})
        text = """# API

Identifiant: TASK-001

## Contexte du projet

Deux composants

## Description

Créer API

Objectif : API

## Périmètre

- backend

## Exigences couvertes

- REQ-001: Fonctionne

## Dépendances

- Aucun.

## Décisions architecturales

- API JSON

## Hypothèses

- Aucun.

## Critères d'acceptation

- API prête

## Contraintes

- Laravel
- React
- Docker

## Profil technique de validation

Profil technique DevLoop : python-unittest ; technologie : python ; preuve attendue : unittest-text (tests automatisés avec un compteur strictement positif) ; commande réservée au moteur : `<runtime-géré> -B -m unittest discover -s tests -v` ; prérequis : python ; racines protégées : tests.

## Stratégie de validation

PHPUnit DevLoop
"""
        destination = paths.directory / "tasks"; destination.mkdir(); document = destination / "TASK-001.md"; document.write_text(text, encoding="utf-8")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        (destination / "manifest.json").write_text(json.dumps({"format_version": 1, "plan_id": paths.directory.name,
            "plan_sha256": hashlib.sha256(json.dumps(plan_json(plan), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "task_order": ["TASK-001"], "tasks": [{"id": "TASK-001", "dependencies": [], "path": "TASK-001.md", "sha256": digest}]}), encoding="utf-8")
        generated = TaskGenerator(plans_dir=self.plans).generate(paths.directory.name)
        self.assertEqual(generated.task_paths, (document,)); self.assertNotIn("Périmètre structuré", document.read_text(encoding="utf-8"))

    def test_profile_components_are_rechecked_before_planner_call(self) -> None:
        (self.project / "frontend").rmdir()
        with self.assertRaises(ValueError): self._create()
        self.assertEqual(self.client.calls, [])

    def test_v2_rejects_contradictory_metadata_and_toml_change_does_not_change_plan(self) -> None:
        result = self._create(); original_config = json.loads(result.paths.config.read_text(encoding="utf-8"))
        self.config.write_text(self.config.read_text(encoding="utf-8").replace("frontend", "changed"), encoding="utf-8")
        self.assertEqual(ProjectPlanner(PlannerAgent(self.client), plans_dir=self.plans).validate(result.paths.directory.name).status, "valid")
        contradictory = dict(original_config); contradictory["format_version"] = 1
        result.paths.config.write_text(json.dumps(contradictory), encoding="utf-8")
        with self.assertRaises(ValueError): ProjectPlanner(PlannerAgent(self.client), plans_dir=self.plans).validate(result.paths.directory.name)

    def test_component_context_includes_laravel_mysql_and_markdown_only_selected_component(self) -> None:
        self.config.write_text(self.config.read_text(encoding="utf-8").replace('laravel_database_engine = "sqlite"', 'laravel_database_engine = "mysql"\nmysql_image = "mysql:8.4"'), encoding="utf-8")
        self.profile = load_profiles(self.config)["fullstack"]
        result = self._create(); prompt = self.client.calls[0][0]
        self.assertIn("base Laravel=mysql", prompt); self.assertIn("image MySQL=mysql:8.4", prompt); self.assertIn("backend=Docker", prompt)
        generated = TaskGenerator(plans_dir=self.plans).generate(result.paths.directory.name)
        backend_task = generated.task_paths[0].read_text(encoding="utf-8")
        frontend_task = generated.task_paths[1].read_text(encoding="utf-8")
        self.assertIn("moteur DB=mysql", backend_task); self.assertNotIn("moteur DB=mysql", frontend_task)

    def test_persisted_component_configuration_is_revalidated(self) -> None:
        result = self._create(); config = json.loads(result.paths.config.read_text(encoding="utf-8"))
        config["components"][0]["path"] = "missing"
        result.paths.config.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "incoherent"):
            ProjectPlanner(PlannerAgent(self.client), plans_dir=self.plans).validate(result.paths.directory.name)

    def test_orchestrator_refuses_v2_before_generation_or_side_effects(self) -> None:
        result = self._create(); runner = ProjectOrchestrator(lambda manager, runs: self.fail("factory must not run"),
                                                               plans_dir=self.plans, project_runs_dir=self.root / "runs-project")
        with self.assertRaisesRegex(ValueError, "multi-component"):
            runner._verify_plan_profile(result.paths.directory.name, "python-unittest")
        self.assertFalse((self.root / "runs-project").exists())

    def test_orchestrator_public_run_refuses_v2_before_task_generation(self) -> None:
        result = self._create(); runner = ProjectOrchestrator(lambda manager, runs: self.fail("factory must not run"),
                                                               plans_dir=self.plans, project_runs_dir=self.root / "runs-project")
        config = ProjectRunConfig(result.paths.directory.name, self.project, "python-unittest", True)
        with patch("devloop.project_orchestrator.ProjectLock") as lock, \
             patch("devloop.project_orchestrator.validate_git_target_project", return_value=self.project), \
             patch("devloop.project_orchestrator.TaskGenerator.generate") as generate:
            lock.return_value.__enter__.return_value = object()
            with self.assertRaisesRegex(ValueError, "multi-component"):
                runner.run(config)
        generate.assert_not_called(); self.assertFalse((self.root / "runs-project").exists())

    def test_legacy_v1_plan_remains_valid_without_attribution(self) -> None:
        plan = plan_from_json({**_payload(), "tasks": [{key: value for key, value in _payload()["tasks"][0].items() if key not in {"scope_kind", "component_ids"}}]})
        self.assertEqual(validate_plan(plan).status, "valid")

    def test_plan_cli_enforces_profile_project_conflicts_before_planner(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["plan", "--project", "one", "--profile", "two", "--spec", "SPEC.md"])
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(["plan", "--project", str(self.project), "--config", str(self.config), "--spec", str(self.spec)])
        self.assertEqual(code, 2); self.assertIn("--config requires --profile", output.getvalue())

    def test_plan_cli_rejects_explicit_preset_for_multi_profile_before_agent(self) -> None:
        output = StringIO()
        with redirect_stdout(output):
            code = main(["plan", "--profile", "fullstack", "--config", str(self.config), "--spec", str(self.spec),
                         "--test-preset", "python-unittest"])
        self.assertEqual(code, 2); self.assertIn("multi-component", output.getvalue())

    def test_planner_accepts_legacy_toml_profile(self) -> None:
        self.config.write_text(
            '[projects.legacy]\n'
            'project = "project"\n'
            'task = "TASK.md"\n'
            'test_preset = "web-static"\n'
            'test_backend = "local"\n',
            encoding="utf-8",
        )

        selected = load_profiles(self.config)["legacy"]

        payload = _payload()
        for task in payload["tasks"]:
            task.pop("scope_kind")
            task.pop("component_ids")

        self.client.payload = payload

        planner = ProjectPlanner(
            PlannerAgent(self.client, runs_dir=self.root / "runs"),
            plans_dir=self.plans,
        )

        with patch(
            "devloop.project_planner.validate_git_target_project",
            return_value=self.project,
        ), patch(
            "devloop.project_planner.git_head",
            return_value="head",
        ), patch(
            "devloop.project_planner.project_fingerprint",
            return_value="fingerprint",
        ):
            result = planner.create(
                self.project,
                self.spec,
                project_profile=selected,
            )

        self.assertEqual(result.status, "valid")

        config = json.loads(
            result.paths.config.read_text(encoding="utf-8")
        )

        self.assertEqual(config["format_version"], 1)
        self.assertEqual(config["test_preset"], "web-static")
        self.assertNotIn("components", config)
        self.assertEqual(len(self.client.calls), 1)


if __name__ == "__main__": unittest.main()
