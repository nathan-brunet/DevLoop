from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.database_validation import (DATABASE_EVIDENCE_FORMAT, MYSQL_DATABASE_CONTRACT,
                                         NO_DATABASE_CONTRACT, SQLITE_DATABASE_CONTRACT, DatabaseEngine,
                                         SQLiteCapabilityValidator, SQLiteControlFailure, SQLiteValidationEnvironment,
                                         SQLiteValidationEvidence, laravel_sqlite_environment,
                                         sqlite_evidence_is_coherent)


class DatabaseValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_contract_is_language_neutral_and_capability_engines_are_explicit(self) -> None:
        self.assertTrue(NO_DATABASE_CONTRACT.implemented)
        self.assertTrue(SQLITE_DATABASE_CONTRACT.implemented)
        self.assertTrue(SQLITE_DATABASE_CONTRACT.supports_file_database)
        self.assertTrue(SQLITE_DATABASE_CONTRACT.supports_memory_database)
        self.assertTrue(MYSQL_DATABASE_CONTRACT.implemented)
        self.assertEqual(MYSQL_DATABASE_CONTRACT.engine, DatabaseEngine.MYSQL)
        self.assertFalse(MYSQL_DATABASE_CONTRACT.supports_file_database)

    def test_file_fixture_executes_real_sql_and_cleans_its_database(self) -> None:
        evidence = SQLiteCapabilityValidator().validate(self.root)
        self.assertTrue(evidence.succeeded, evidence.controls_failed)
        self.assertEqual(evidence.format, DATABASE_EVIDENCE_FORMAT)
        self.assertIn("sql:create-tables", evidence.controls_passed)
        self.assertIn("sql:insert-read-update", evidence.controls_passed)
        self.assertIn("sql:not-null", evidence.controls_passed)
        self.assertIn("sql:unique", evidence.controls_passed)
        self.assertIn("sql:foreign-key", evidence.controls_passed)
        self.assertIn("sql:transaction-rollback", evidence.controls_passed)
        self.assertIn("sqlite:file-persistence", evidence.controls_passed)
        self.assertEqual(evidence.integrity_check, "ok")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_memory_fixture_is_effective_but_does_not_claim_file_persistence(self) -> None:
        evidence = SQLiteCapabilityValidator().validate(self.root, memory=True)
        self.assertTrue(evidence.succeeded, evidence.controls_failed)
        self.assertEqual(evidence.mode, "memory")
        self.assertNotIn("sqlite:file-persistence", evidence.controls_passed)

    def test_two_file_validations_do_not_share_data(self) -> None:
        with SQLiteValidationEnvironment.file(self.root) as first, SQLiteValidationEnvironment.file(self.root) as second:
            first_connection = first.connect(); second_connection = second.connect()
            first_connection.execute("CREATE TABLE values_table (value TEXT)")
            first_connection.execute("INSERT INTO values_table VALUES ('first')")
            first_connection.commit()
            with self.assertRaises(Exception):
                second_connection.execute("SELECT * FROM values_table").fetchall()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_or_external_database_paths_are_never_accepted_as_validation_roots(self) -> None:
        with self.assertRaisesRegex(ValueError, "approved real directory"):
            SQLiteValidationEnvironment.file(Path("relative"))
        outside = self.root / "outside.sqlite"
        outside.write_text("not a database", encoding="utf-8")
        # The API accepts a root only, never an existing project database path.
        with self.assertRaisesRegex(ValueError, "approved real directory"):
            SQLiteValidationEnvironment.file(outside)

    def test_links_are_refused_before_database_creation(self) -> None:
        linked = self.root / "linked"
        try:
            linked.symlink_to(self.root, target_is_directory=True)
        except OSError:
            with patch("devloop.database_validation._has_unsafe_component", return_value=True):
                with self.assertRaises(ValueError):
                    SQLiteValidationEnvironment.file(self.root)
        else:
            with self.assertRaises(ValueError):
                SQLiteValidationEnvironment.file(linked)

    def test_laravel_environment_is_deterministic_and_does_not_use_project_env(self) -> None:
        with SQLiteValidationEnvironment.file(self.root) as environment:
            settings = laravel_sqlite_environment(environment)
        self.assertEqual(settings.variables["APP_ENV"], "testing")
        self.assertEqual(settings.variables["DB_CONNECTION"], "sqlite")
        self.assertEqual(settings.variables["DB_FOREIGN_KEYS"], "true")
        self.assertTrue(settings.variables["DEVLOOP_SQLITE_HOST_PATH"].endswith("validation.sqlite3"))
        self.assertEqual(settings.variables["DB_DATABASE"], "/tmp/devloop-laravel/validation.sqlite3")
        self.assertEqual(settings.variables["DB_URL"], "")
        self.assertEqual(settings.variables["DATABASE_URL"], "")
        self.assertTrue(settings.variables["APP_CONFIG_CACHE"].startswith("/tmp/devloop-"))

    def test_sqlite_fixture_does_not_modify_a_target_project_or_accept_its_database(self) -> None:
        target = self.root / "target"; target.mkdir()
        project_database = target / "application.sqlite"; project_database.write_bytes(b"user-data")
        before = project_database.read_bytes()
        controlled = self.root / "devloop"; controlled.mkdir()
        evidence = SQLiteCapabilityValidator().validate(controlled)
        self.assertTrue(evidence.succeeded, evidence.controls_failed)
        self.assertEqual(project_database.read_bytes(), before)
        with self.assertRaises(TypeError):
            SQLiteValidationEnvironment(None, project_database, memory=False)

    def test_failure_is_structured_and_environment_is_cleaned(self) -> None:
        with patch("devloop.database_validation.sqlite3.connect", side_effect=OSError("fixture failure")):
            evidence = SQLiteCapabilityValidator().validate(self.root)
        self.assertFalse(evidence.succeeded)
        self.assertEqual(evidence.controls_failed[0].control, "sqlite:execution")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_environment_cannot_be_reopened_or_redirected_after_close(self) -> None:
        environment = SQLiteValidationEnvironment.file(self.root)
        original = environment.database_path
        environment._database_path = self.root / "substituted.sqlite"  # hostile mutation simulation
        with self.assertRaisesRegex(ValueError, "ownership is incoherent|unsafe"):
            environment.connect()
        self.assertFalse((self.root / "substituted.sqlite").exists())
        environment._database_path = original
        environment.close()
        environment.close()
        with self.assertRaisesRegex(ValueError, "closed"):
            environment.connect()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_incomplete_sqlite_evidence_is_never_successful(self) -> None:
        incomplete = SQLiteValidationEvidence(DATABASE_EVIDENCE_FORMAT, DatabaseEngine.SQLITE, "file", 1,
                                               ("sqlite:available",), (), "ok")
        self.assertFalse(incomplete.succeeded)
        self.assertFalse(sqlite_evidence_is_coherent(incomplete))
        failed = SQLiteValidationEvidence(DATABASE_EVIDENCE_FORMAT, DatabaseEngine.SQLITE, "file", 2,
                                           ("sqlite:available",),
                                           (SQLiteControlFailure("sqlite:execution", "fixture failure"),), None)
        self.assertFalse(failed.succeeded)

    def test_close_cleans_the_owned_directory_even_if_a_connection_close_fails(self) -> None:
        environment = SQLiteValidationEnvironment.file(self.root)
        owned = environment._owned_directory

        class BrokenConnection:
            def close(self) -> None:
                raise OSError("simulated close failure")

        environment._connections.append(BrokenConnection())  # type: ignore[arg-type]
        with self.assertRaisesRegex(OSError, "simulated"):
            environment.close()
        self.assertTrue(environment.closed)
        self.assertFalse(owned.exists())
        environment.close()


if __name__ == "__main__":
    unittest.main()
