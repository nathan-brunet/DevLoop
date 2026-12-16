from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.docker_runner import DockerExecution, DockerOptions
from devloop.docker_services import MySQLClientExecution, ServiceCleanup
from devloop.laravel import LARAVEL_API_EVIDENCE, LARAVEL_API_PROFILE_IDENTIFIER
from devloop.orchestrator import OrchestratorConfig, _config_from_persistence, _config_json
from devloop.project_orchestrator import ProjectRunConfig
from devloop.technical_profiles import TECHNICAL_PROFILES
from devloop.test_runner import TestRunner, TestStatus, evidence_has_effective_validation
from devloop.test_policy import AgentTestPolicy
from devloop.validation_evidence import LaravelPhpunitResultInterpreter
from devloop.__main__ import build_parser


def _proof(*, tests: int = 3, failures: int = 0, errors: int = 0, skipped: int = 0,
           incomplete: int = 0, code: int = 0, engine: str = "sqlite") -> str:
    passed = ["preflight:laravel-api", "workspace:prepared", "database:connected", "phpunit:junit"]
    failed = [] if code == 0 else [{"control": "phpunit", "message": "failure"}]
    if failed:
        passed.remove("phpunit:junit")
    return json.dumps({
        "format": LARAVEL_API_EVIDENCE, "toolchain_contract": "devloop-laravel-api-toolchain-v1",
        "phpunit_exit_code": code, "controls_executed": len(passed) + len(failed),
        "controls_passed": passed, "controls_failed": failed, "tests": tests, "failures": failures,
        "errors": errors, "skipped": skipped, "incomplete": incomplete, "database_engine": engine,
        "database_connection_verified": True, "junit_report_bytes": 42,
        "junit_report_sha256": "a" * 64,
    })


class LaravelPhpunitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.project = self.root / "api"; self.project.mkdir()
        repo = Path(__file__).resolve().parents[1]
        shutil.copyfile(repo / "docker" / "laravel-api" / "toolchain" / "composer.json", self.project / "composer.json")
        shutil.copyfile(repo / "docker" / "laravel-api" / "toolchain" / "composer.lock", self.project / "composer.lock")
        for relative in ("artisan", "bootstrap/app.php", "public/index.php", "routes/api.php"):
            path = self.project / relative; path.parent.mkdir(parents=True, exist_ok=True); path.write_text("<?php", encoding="utf-8")
        for relative in ("app", "database/factories", "database/seeders", "tests"):
            (self.project / relative).mkdir(parents=True, exist_ok=True)
        (self.project / "tests" / "ExampleTest.php").write_text("<?php", encoding="utf-8")
        self.profile = TECHNICAL_PROFILES.resolve(LARAVEL_API_PROFILE_IDENTIFIER)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_profile_is_docker_only_and_uses_fixed_php_launcher(self) -> None:
        self.assertEqual(self.profile.backends, frozenset({"docker"}))
        self.assertEqual(self.profile.container_entrypoint, "php")
        self.assertEqual(self.profile.container_command, ("/opt/devloop/laravel_phpunit_runner.php",))
        self.assertEqual(self.profile.protected_test_roots, ("tests",))
        dockerfile = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("laravel_phpunit_runner.php", dockerfile)
        policy = AgentTestPolicy("docker", LARAVEL_API_PROFILE_IDENTIFIER)
        self.assertIn("laravel-api", policy.developer_instructions())
        self.assertIn("SQLite ou MySQL", policy.reviewer_instructions())

    def test_launcher_owns_autoload_phpunit_and_test_environment(self) -> None:
        launcher = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" /
                    "laravel_phpunit_runner.php").read_text(encoding="utf-8")
        self.assertIn("/opt/devloop-laravel-toolchain/vendor/autoload.php", launcher)
        self.assertIn("spl_autoload_register", launcher)
        self.assertIn("--log-junit", launcher)
        self.assertIn("--configuration", launcher)
        self.assertIn("database:connected", launcher)
        self.assertIn("PDO('sqlite:'", launcher)
        self.assertIn("random_bytes(32)", launcher)
        self.assertIn("stream_select", launcher)
        self.assertIn("<!DOCTYPE", launcher)
        self.assertIn("['testsuites','testsuite']", launcher)
        self.assertIn("REDACTION_OVERLAP_BYTES", launcher)
        self.assertIn("$knownSecrets", launcher)
        self.assertIn("APP_ENV'=>'testing", launcher)
        self.assertIn("DB_URL'=>'", launcher)
        self.assertNotIn("composer install", launcher)
        self.assertNotIn("artisan migrate", launcher)

    def test_launcher_emits_a_structured_failure_without_argument_shift(self) -> None:
        launcher = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" /
                    "laravel_phpunit_runner.php").read_text(encoding="utf-8")
        self.assertIn("'','',$category,$databaseEngine,$databaseVerified", launcher)
        self.assertIn("JSON_INVALID_UTF8_SUBSTITUTE", launcher)
        self.assertIn("safeExcerpt($exception->getMessage())", launcher)

    def test_project_phpunit_configuration_cannot_replace_the_controlled_one(self) -> None:
        (self.project / "phpunit.xml").write_text(
            '<phpunit bootstrap="evil.php"><php><env name="DB_CONNECTION" value="mysql"/></php></phpunit>',
            encoding="utf-8")
        launcher = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" /
                    "laravel_phpunit_runner.php").read_text(encoding="utf-8")
        self.assertIn("$configuration=$reports.'/phpunit.xml'", launcher)
        self.assertIn("--configuration',$configuration", launcher)
        self.assertNotIn("$application.'/phpunit.xml'", launcher)

    def test_phpunit_proof_requires_real_non_skipped_tests_and_junit_control(self) -> None:
        interpreter = LaravelPhpunitResultInterpreter()
        self.assertTrue(interpreter.interpret(0, _proof(), "").succeeded)
        self.assertTrue(interpreter.interpret(0, _proof(tests=7), "").succeeded)
        for payload in (_proof(tests=0), _proof(skipped=1), _proof(failures=1), _proof(code=1)):
            with self.subTest(payload=payload):
                self.assertFalse(interpreter.interpret(0, payload, "").succeeded)

        malformed = json.dumps({"format": LARAVEL_API_EVIDENCE, "controls_executed": 3,
                                "controls_passed": [{"not": "a control"}], "controls_failed": [],
                                "tests": 1, "phpunit_exit_code": 0, "failures": 0, "errors": 0,
                                "skipped": 0, "incomplete": 0, "database_engine": "sqlite",
                                "database_connection_verified": True, "junit_report_bytes": 1,
                                "junit_report_sha256": "a" * 64})
        self.assertFalse(interpreter.interpret(0, malformed, "").succeeded)

        incompatible_configuration = _proof().replace('"database_connection_verified": true',
                                                       '"database_connection_verified": false')
        self.assertFalse(interpreter.interpret(0, incompatible_configuration, "").succeeded)

    def test_runner_preflights_trusted_graph_and_persists_phpunit_evidence(self) -> None:
        options = DockerOptions("devloop-laravel-api:local")
        runner = TestRunner(runs_dir=self.root / "runs")
        verification = type("Verification", (), {"image_id": "sha256:" + "a" * 64, "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        execution = DockerExecution(("docker", "run"), 0, _proof(), "", "removed", "devloop-laravel", .1, .1)
        with (patch("devloop.test_runner.validate_git_target_project", return_value=self.project),
              patch("devloop.docker_runner.DockerRunner.verify", return_value=verification),
              patch("devloop.docker_runner.build_snapshot", return_value=snapshot),
              patch("devloop.docker_runner.remove_snapshot"),
              patch("devloop.docker_runner.DockerRunner.run", return_value=execution)):
            report = runner.run_preset(self.project, LARAVEL_API_PROFILE_IDENTIFIER, allow_local_execution=False,
                                       backend="docker", docker_options=options, allow_docker_execution=True)
        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertEqual(report.tests_run, 3)
        self.assertEqual(report.database_engine, "sqlite")
        saved = json.loads(report.paths.report.read_text(encoding="utf-8"))
        self.assertEqual(saved["database_engine"], "sqlite")
        self.assertTrue(evidence_has_effective_validation(report.as_evidence(), expected_profile=LARAVEL_API_PROFILE_IDENTIFIER))

    def test_runner_refuses_a_proof_for_a_different_database_engine(self) -> None:
        runner = TestRunner(runs_dir=self.root / "runs")
        options = DockerOptions("devloop-laravel-api:local")
        verification = type("Verification", (), {"image_id": "sha256:" + "a" * 64, "endpoint": "npipe://local"})()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot"})()
        mysql_proof = json.loads(_proof()); mysql_proof["database_engine"] = "mysql"
        execution = DockerExecution(("docker", "run"), 0, json.dumps(mysql_proof), "", "removed", "devloop-laravel", .1, .1)
        with (patch("devloop.test_runner.validate_git_target_project", return_value=self.project),
              patch("devloop.docker_runner.DockerRunner.verify", return_value=verification),
              patch("devloop.docker_runner.build_snapshot", return_value=snapshot),
              patch("devloop.docker_runner.remove_snapshot"),
              patch("devloop.docker_runner.DockerRunner.run", return_value=execution)):
            report = runner.run_preset(self.project, LARAVEL_API_PROFILE_IDENTIFIER, allow_local_execution=False,
                backend="docker", docker_options=options, allow_docker_execution=True)
        self.assertEqual(report.status, TestStatus.FAILED)

    def test_incompatible_project_lock_is_refused_before_docker(self) -> None:
        self.project.joinpath("composer.lock").write_text("{}", encoding="utf-8")
        runner = TestRunner(runs_dir=self.root / "runs")
        with (patch("devloop.test_runner.validate_git_target_project", return_value=self.project),
              patch("devloop.docker_runner.DockerRunner.verify") as verify):
            report = runner.run_preset(self.project, LARAVEL_API_PROFILE_IDENTIFIER, allow_local_execution=False,
                                       backend="docker", docker_options=DockerOptions("devloop-laravel-api:local"),
                                       allow_docker_execution=True)
        self.assertEqual(report.status, TestStatus.ERROR)
        verify.assert_not_called()

    def test_mysql_path_uses_owned_service_without_persisting_its_command(self) -> None:
        options = DockerOptions("devloop-laravel-api:local", "640m", "0.75", 96)
        runner = TestRunner(runs_dir=self.root / "runs")
        snapshot_dir = self.root / "devloop-docker-snapshot"; snapshot_dir.mkdir()
        snapshot = type("Snapshot", (), {"fingerprint": "snapshot", "directory": snapshot_dir})()
        verification = type("Verification", (), {"image_id": "sha256:" + "a" * 64, "endpoint": "npipe://local"})()
        service = type("Service", (), {
            "verification": type("ServiceVerification", (), {"mysql_image_id": "sha256:" + "c" * 64,
                                                                 "client_image_id": "sha256:" + "b" * 64})(),
            "run_laravel_application": lambda self, path, timeout_seconds: MySQLClientExecution(0, _proof(engine="mysql"), ""),
            "close": lambda self: ServiceCleanup("removed", "absent", "removed", "removed"),
        })()
        with (patch("devloop.test_runner.validate_git_target_project", return_value=self.project),
              patch("devloop.docker_runner.DockerRunner.verify", return_value=verification),
              patch("devloop.docker_runner.build_snapshot", return_value=snapshot),
              patch("devloop.docker_runner.remove_snapshot"),
              patch("devloop.docker_services.DockerServiceManager.start", return_value=service) as start):
            report = runner.run_preset(self.project, LARAVEL_API_PROFILE_IDENTIFIER, allow_local_execution=False,
                                       backend="docker", docker_options=options, allow_docker_execution=True,
                                       laravel_database_engine="mysql", mysql_image="mysql:8.4")
        self.assertEqual(report.status, TestStatus.PASSED)
        self.assertEqual(report.command, ("docker", "run", "<laravel-api-mysql>"))
        self.assertEqual(report.isolation["database"], "mysql")
        self.assertEqual(report.database_engine, "mysql")
        self.assertEqual(report.mysql_image_identity, "sha256:" + "c" * 64)
        self.assertEqual(json.loads(report.paths.report.read_text(encoding="utf-8"))["mysql_image_identity"],
                         "sha256:" + "c" * 64)
        service_options = start.call_args.args[0]
        self.assertEqual((service_options.memory, service_options.cpus, service_options.pids_limit), ("640m", "0.75", 96))

    def test_database_choice_is_persisted_for_workflow_and_project_resume(self) -> None:
        config = OrchestratorConfig(self.project, self.project / "TASK.md", LARAVEL_API_PROFILE_IDENTIFIER, False,
                                    test_backend="docker", docker_image="devloop-laravel-api:local",
                                    laravel_database_engine="mysql", mysql_image="mysql:8.4")
        persisted = _config_json(config, self.project, None)
        restored = _config_from_persistence(persisted, False, True)
        self.assertEqual((restored.laravel_database_engine, restored.mysql_image), ("mysql", "mysql:8.4"))
        project = ProjectRunConfig("plan", self.project, LARAVEL_API_PROFILE_IDENTIFIER, test_backend="docker",
                                   docker_image="devloop-laravel-api:local", laravel_database_engine="mysql",
                                   mysql_image="mysql:8.4")
        self.assertEqual(project.laravel_database_engine, "mysql")
        with self.assertRaisesRegex(ValueError, "unsupported test backend"):
            ProjectRunConfig("plan", self.project, LARAVEL_API_PROFILE_IDENTIFIER)

    def test_cli_exposes_only_explicit_laravel_docker_database_options(self) -> None:
        parsed = build_parser().parse_args(["run", "--project", str(self.project), "--task", "TASK.md",
                                            "--test-preset", LARAVEL_API_PROFILE_IDENTIFIER,
                                            "--test-backend", "docker", "--docker-image", "laravel:local",
                                            "--laravel-database-engine", "mysql", "--mysql-image", "mysql:8.4"])
        self.assertEqual((parsed.laravel_database_engine, parsed.mysql_image), ("mysql", "mysql:8.4"))


if __name__ == "__main__":
    unittest.main()
