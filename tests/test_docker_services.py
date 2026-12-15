from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.database_validation import (MYSQL_EVIDENCE_FORMAT, DatabaseEngine, MySQLControlFailure,
                                         MySQLValidationEvidence, mysql_evidence_is_coherent)
from devloop.docker_services import DockerServiceError, DockerServiceManager, MySQLServiceOptions


class _Result:
    def __init__(self, code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode, self.stdout, self.stderr = code, stdout, stderr


class _FakeServices(DockerServiceManager):
    def __init__(self) -> None:
        self._now = 0.0
        super().__init__(monotonic=self._clock, sleep=self._sleep)
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[float] = []
        self.resources: dict[tuple[str, str], str] = {}
        self.ready = True
        self.inspectable = True

    def _clock(self) -> float:
        self._now += 0.2
        return self._now

    def _sleep(self, delay: float) -> None:
        self._now += delay

    def _run(self, *arguments: str, timeout: float) -> _Result:
        self.calls.append(arguments)
        self.timeouts.append(timeout)
        if arguments[:2] == ("context", "inspect"):
            return _Result(stdout='"npipe:////./pipe/docker_engine"')
        if arguments[:2] == ("image", "inspect"):
            if any("Labels" in value for value in arguments):
                return _Result(stdout="devloop-laravel-api-toolchain-v1")
            return _Result(stdout="sha256:" + "a" * 64)
        if arguments[:2] == ("network", "create"):
            session = next(value.split("=", 1)[1] for value in arguments if value.startswith("devloop.session="))
            self.resources[("network", arguments[-1])] = session
            return _Result()
        if arguments[:2] == ("network", "inspect"):
            name = arguments[-1]
            if not self.inspectable:
                return _Result(1, "", "daemon unavailable")
            session = self.resources.get(("network", name))
            if "--format" in arguments and "Internal" in arguments[arguments.index("--format") + 1]:
                return _Result(0, f"true {session}", "") if session else _Result(1, "", "not found")
            return _Result(0, f"true {session}", "") if session else _Result(1, "", "not found")
        if arguments[:2] == ("run", "-d"):
            session = next(value.split("=", 1)[1] for value in arguments if value.startswith("devloop.session="))
            self.resources[("container", arguments[arguments.index("--name") + 1])] = session
            return _Result()
        if arguments[:2] == ("container", "inspect"):
            if not self.inspectable:
                return _Result(1, "", "daemon unavailable")
            name = arguments[-1]; session = self.resources.get(("container", name))
            fmt = arguments[arguments.index("--format") + 1]
            if "PortBindings" in fmt:
                return _Result(0, f"null {session} []", "") if session else _Result(1, "", "not found")
            return _Result(0, f"true {session}", "") if session else _Result(1, "", "not found")
        if arguments[:1] == ("run",) and "--rm" in arguments:
            return _Result(0 if self.ready else 1)
        if arguments[:2] == ("rm", "-f"):
            self.resources.pop(("container", arguments[-1]), None); return _Result()
        if arguments[:2] == ("network", "rm"):
            self.resources.pop(("network", arguments[-1]), None); return _Result()
        return _Result()


class DockerServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.options = MySQLServiceOptions("mysql:8.4.4", "devloop-laravel-api:local", readiness_timeout_seconds=1)

    def test_readiness_is_an_authenticated_tcp_pdo_probe_with_bounded_timeout(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        probe = next(call for call in manager.calls if call[0] == "run" and "--rm" in call)
        self.assertIn("SELECT 1", probe[-1]); self.assertIn("SELECT VERSION()", probe[-1])
        self.assertIn("DB_USERNAME=devloop_app", probe)
        self.assertNotIn("mysqladmin", probe)
        session.close()

    def test_real_subprocess_arguments_have_one_docker_executable_for_probe_and_client(self) -> None:
        fake = _FakeServices(); session = fake.start(self.options)
        completed = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
        with patch("devloop.docker_services.subprocess.run", return_value=completed) as run:
            DockerServiceManager()._run(*session._readiness_command(), timeout=1)
            probe_command = run.call_args.args[0]
            self.assertEqual(tuple(probe_command[:2]), ("docker", "run"))
            self.assertEqual(probe_command.count("docker"), 1)
            self.assertEqual(tuple(probe_command[1:5]), ("run", "--rm", "--name", f"{session.client_name}-ready"))
            self.assertEqual(probe_command[probe_command.index("--name") + 1], f"{session.client_name}-ready")
            self.assertLess(probe_command.index("--pull"), probe_command.index(session.verification.client_image_id))
            self.assertEqual(probe_command[probe_command.index("--pull") + 1], "never")
            session.run_client(timeout_seconds=1)
            client_command = run.call_args.args[0]
            self.assertEqual(tuple(client_command[:2]), ("docker", "run"))
            self.assertEqual(client_command.count("docker"), 1)
            self.assertEqual(tuple(client_command[1:4]), ("run", "--name", session.client_name))
            self.assertLess(client_command.index("--pull"), client_command.index(session.verification.client_image_id))
            self.assertEqual(client_command[client_command.index("--pull") + 1], "never")
            self.assertIn("/opt/devloop-fixtures/mysql_capability.php", client_command)
        session.close()

    def test_final_readiness_error_keeps_only_a_bounded_redacted_probe_diagnostic(self) -> None:
        manager = _FakeServices(); manager.ready = False
        original = manager._run
        password = "very-secret"
        def failed_probe(*arguments: str, timeout: float) -> _Result:
            result = original(*arguments, timeout=timeout)
            if arguments[:1] == ("run",) and "--rm" in arguments:
                return _Result(1, "", f"DB_PASSWORD={password}")
            return result
        manager._run = failed_probe  # type: ignore[method-assign]
        with self.assertRaisesRegex(DockerServiceError, "Last probe:") as captured:
            manager.start(self.options)
        self.assertNotIn(password, str(captured.exception))

    def test_probe_command_timeout_still_cleans_the_named_temporary_probe(self) -> None:
        manager = _FakeServices()
        original = manager._run
        def timed_out_probe(*arguments: str, timeout: float) -> _Result:
            if arguments[:1] == ("run",) and "--rm" in arguments:
                raise DockerServiceError("Docker service command timed out.")
            return original(*arguments, timeout=timeout)
        manager._run = timed_out_probe  # type: ignore[method-assign]
        with self.assertRaisesRegex(DockerServiceError, "timed out"):
            manager.start(self.options)
        self.assertEqual(manager.resources, {})

    def test_authentication_refusal_and_global_readiness_timeout_clean_resources(self) -> None:
        manager = _FakeServices(); manager.ready = False
        with self.assertRaisesRegex(DockerServiceError, "readiness"):
            manager.start(self.options)
        self.assertEqual(manager.resources, {})
        self.assertTrue(all(call[0] != "system" for call in manager.calls))

    def test_commands_have_explicit_timeouts_and_startup_failure_cleans_everything(self) -> None:
        manager = _FakeServices()
        original = manager._verify_server_isolated
        manager._verify_server_isolated = lambda *args: (_ for _ in ()).throw(DockerServiceError("partial"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(DockerServiceError, "partial"):
            manager.start(self.options)
        self.assertEqual(manager.resources, {})
        self.assertTrue(all(value > 0 for value in manager.timeouts))
        manager._verify_server_isolated = original

    def test_session_labels_internal_network_and_restricted_service_are_verified(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        network = next(call for call in manager.calls if call[:2] == ("network", "create"))
        service = next(call for call in manager.calls if call[:2] == ("run", "-d"))
        self.assertIn("--internal", network); self.assertTrue(any(item.startswith("devloop.session=") for item in network))
        self.assertNotIn("-p", service); self.assertNotIn("--privileged", service)
        self.assertIn("/var/lib/mysql:rw,nosuid,nodev,size=256m", service)
        self.assertIn("/var/run/mysqld:rw,nosuid,nodev,size=16m", service)
        cleanup = session.close()
        self.assertTrue(cleanup.complete, cleanup)
        self.assertEqual(cleanup, session.close())  # repeated close retains the actual cleanup evidence

    def test_other_session_external_and_uninspectable_resources_are_never_deleted(self) -> None:
        manager = _FakeServices()
        manager.resources[("container", "other")] = "another-session"
        self.assertEqual(manager._remove_owned_container("other", "this-session"), "external")
        manager.inspectable = False
        self.assertEqual(manager._remove_owned_network("unknown", "this-session"), "uninspectable")
        self.assertFalse(any(call[:2] == ("rm", "-f") for call in manager.calls))

    def test_close_attempts_each_cleanup_when_one_inspection_is_impossible(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        manager.inspectable = False
        cleanup = session.close()
        self.assertFalse(cleanup.complete)
        inspected_kinds = {call[0] for call in manager.calls if len(call) > 1 and call[1] == "inspect"}
        self.assertIn("container", inspected_kinds)
        self.assertIn("network", inspected_kinds)

    def test_closed_session_rejects_client_and_arbitrary_fixture(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        with self.assertRaisesRegex(ValueError, "trusted fixture"):
            session.client_command(Path.cwd() / "arbitrary.php")
        session.close()
        with self.assertRaisesRegex(DockerServiceError, "closed"):
            session.client_command()

    def test_mysql_session_has_a_fixed_laravel_application_path(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        with tempfile.TemporaryDirectory(prefix="devloop-docker-") as directory:
            command = session.laravel_application_command(Path(directory))
        self.assertEqual(tuple(command[:2]), ("docker", "run"))
        self.assertIn("/opt/devloop/laravel_phpunit_runner.php", command)
        self.assertIn("--network", command)
        self.assertIn("--read-only", command)
        self.assertIn("DEVLOOP_LARAVEL_API_CONTRACT=devloop-laravel-api-toolchain-v1", command)
        self.assertIn(session.verification.client_image_id, command)
        self.assertLess(command.index("--pull"), command.index(session.verification.client_image_id))
        self.assertNotIn("artisan", command)
        session.close()

    def test_timeouts_and_representations_do_not_expose_passwords(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        password = session.environment.variables["DB_PASSWORD"]
        self.assertNotIn(password, repr(session.environment))
        with patch("devloop.docker_services.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(["docker", f"DB_PASSWORD={password}"], 1)):
            with self.assertRaisesRegex(DockerServiceError, "timed out") as captured:
                session.run_client(timeout_seconds=1)
        self.assertNotIn(password, str(captured.exception))
        session.close()

    def test_application_diagnostics_redact_known_secret_before_the_visible_boundary(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        password = session.environment.variables["DB_PASSWORD"]
        completed = subprocess.CompletedProcess([], 1, stdout=("x" * 8180) + password + " trailing", stderr=password)
        with tempfile.TemporaryDirectory(prefix="devloop-docker-") as directory:
            with patch("devloop.docker_services.subprocess.run", return_value=completed):
                result = session.run_laravel_application(Path(directory), timeout_seconds=1)
        self.assertNotIn(password, result.stdout)
        self.assertNotIn(password, result.stderr)
        self.assertIn("[redacted]", result.stderr)
        session.close()

    def test_mysql_evidence_rejects_incomplete_duplicate_invalid_or_secret_bearing_data(self) -> None:
        controls = ("mysql:available", "sql:create-tables", "sql:insert-read-update", "sql:not-null", "sql:unique",
                    "sql:foreign-key", "sql:transaction-rollback", "sql:delete", "mysql:reconnect-persistence",
                    "mysql:validation-isolation")
        valid = MySQLValidationEvidence(MYSQL_EVIDENCE_FORMAT, DatabaseEngine.MYSQL, len(controls), controls, (), "ok")
        self.assertTrue(valid.succeeded)
        duplicate = MySQLValidationEvidence(MYSQL_EVIDENCE_FORMAT, DatabaseEngine.MYSQL, 2,
                                            ("mysql:available", "mysql:available"), (), "ok")
        self.assertFalse(mysql_evidence_is_coherent(duplicate))
        incomplete = MySQLValidationEvidence(MYSQL_EVIDENCE_FORMAT, DatabaseEngine.MYSQL, 1,
                                              ("mysql:available",), (), "ok")
        self.assertFalse(mysql_evidence_is_coherent(incomplete))
        leaked = MySQLValidationEvidence(MYSQL_EVIDENCE_FORMAT, DatabaseEngine.MYSQL, 2, ("mysql:available",),
                                         (MySQLControlFailure("mysql:execution", "mysql://user:secret@mysql"),), None)
        self.assertFalse(mysql_evidence_is_coherent(leaked))

    def test_trusted_fixture_checks_mysql_constraint_codes_and_both_deletions(self) -> None:
        fixture = (Path(__file__).resolve().parents[1] / "docker" / "laravel-api" / "fixtures" /
                   "mysql_capability.php").read_text(encoding="utf-8")
        self.assertIn("1048, '23000'", fixture)
        self.assertIn("1062, '23000'", fixture)
        self.assertIn("1452, '23000'", fixture)
        self.assertIn("SELECT COUNT(*) FROM children", fixture)
        self.assertIn("(string)$pdo->query('SELECT 1')->fetchColumn() !== '1'", fixture)
        self.assertNotIn("$fragment", fixture)

    def test_readiness_probe_normalizes_the_pdo_scalar_result(self) -> None:
        manager = _FakeServices(); session = manager.start(self.options)
        probe = session._readiness_command()[-1]
        self.assertIn("exit((string)$one==='1'", probe)
        self.assertNotIn("exit($one==='1'", probe)
        session.close()


if __name__ == "__main__":
    unittest.main()
