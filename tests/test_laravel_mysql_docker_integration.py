"""Opt-in MySQL 8.4 capability integration; never enabled by normal tests."""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from devloop.database_validation import MYSQL_EVIDENCE_FORMAT
from devloop.docker_services import DockerServiceManager, MySQLServiceOptions


_LARAVEL_IMAGE = os.environ.get("DEVLOOP_LARAVEL_API_IMAGE", "devloop-laravel-api:local")
_MYSQL_IMAGE = os.environ.get("DEVLOOP_MYSQL_84_IMAGE", "mysql:8.4")
_FIXTURE = Path(__file__).resolve().parents[1] / "docker" / "laravel-api" / "fixtures" / "mysql_capability.php"


@unittest.skipUnless(os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1",
                     "set DEVLOOP_DOCKER_INTEGRATION=1 after preparing local MySQL 8.4 and Laravel images")
class LaravelMySQLDockerIntegrationTests(unittest.TestCase):
    def test_trusted_pdo_mysql_fixture_uses_an_internal_ephemeral_service(self) -> None:
        manager = DockerServiceManager()
        def run_one() -> tuple[str, dict[str, object]]:
            session = manager.start(MySQLServiceOptions(_MYSQL_IMAGE, _LARAVEL_IMAGE, readiness_timeout_seconds=45))
            try:
                completed = session.run_client(_FIXTURE, timeout_seconds=45)
            finally:
                cleanup = session.close()
            self.assertTrue(cleanup.complete, cleanup)
            self.assertEqual(completed.exit_code, 0, completed.stdout + "\n" + completed.stderr)
            return session.network, json.loads(completed.stdout)

        first_network, evidence = run_one()
        second_network, second_evidence = run_one()
        self.assertNotEqual(first_network, second_network)
        self.assertEqual(second_evidence["controls_failed"], [])
        expected = {"mysql:available", "sql:create-tables", "sql:insert-read-update", "sql:not-null", "sql:unique",
                    "sql:foreign-key", "sql:transaction-rollback", "sql:delete", "mysql:reconnect-persistence",
                    "mysql:validation-isolation"}
        self.assertEqual(evidence["format"], MYSQL_EVIDENCE_FORMAT)
        self.assertEqual(evidence["engine"], "mysql")
        self.assertEqual(set(evidence["controls_passed"]), expected)
        self.assertEqual(evidence["controls_executed"], len(expected))
        self.assertEqual(evidence["controls_failed"], [])
        self.assertEqual(evidence["integrity_check"], "ok")


if __name__ == "__main__":
    unittest.main()
