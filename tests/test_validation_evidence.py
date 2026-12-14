from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from devloop.docker_runner import DockerOptions, DockerRunner, build_snapshot, remove_snapshot
from devloop.technical_profiles import (
    TECHNICAL_PROFILES,
    TechnicalProfile,
    TechnicalProfileRegistry,
)
from devloop.test_runner import evidence_has_effective_validation
from devloop.validation_evidence import DeterministicControlInterpreter, UnittestResultInterpreter


class ValidationEvidenceTests(unittest.TestCase):
    def test_unittest_interpreter_preserves_successful_test_count(self) -> None:
        result = UnittestResultInterpreter().interpret(0, "Ran 3 tests in 0.01s\n\nOK\n", "")

        self.assertTrue(result.succeeded)
        self.assertEqual(result.automated_tests_run, 3)
        self.assertEqual(result.controls_executed, 3)
        self.assertEqual(result.evidence_kind, "unittest-text")

    def test_empty_or_uninterpretable_unittest_output_cannot_pass(self) -> None:
        interpreter = UnittestResultInterpreter()
        for output in ("", "OK\n", "Ran no tests\n"):
            with self.subTest(output=output):
                result = interpreter.interpret(0, output, "")
                self.assertFalse(result.succeeded)
                self.assertIsNone(result.automated_tests_run)

    def test_historical_and_modern_evidence_are_checked_by_their_available_contract(self) -> None:
        self.assertTrue(evidence_has_effective_validation(
            {"status": "passed"}, expected_profile="python-unittest", allow_legacy_status=True
        ))
        self.assertFalse(evidence_has_effective_validation({"status": "passed"}))
        self.assertTrue(evidence_has_effective_validation({
            "status": "passed", "tests_run": 2, "technical_profile": "python-unittest",
            "evidence_kind": "unittest-text", "controls_executed": 2,
        }, expected_profile="python-unittest"))
        self.assertFalse(evidence_has_effective_validation({
            "status": "passed", "tests_run": 2, "technical_profile": "python-unittest",
            "evidence_kind": "static-checks", "controls_executed": 2,
        }))

    def test_modern_python_evidence_requires_matching_positive_test_counts(self) -> None:
        evidence = {"status": "passed", "technical_profile": "python-unittest",
                    "evidence_kind": "unittest-text", "controls_executed": 2}
        for tests_run in (None, 0, True, 1):
            with self.subTest(tests_run=tests_run):
                self.assertFalse(evidence_has_effective_validation(
                    {**evidence, "tests_run": tests_run}, expected_profile="python-unittest"
                ))

    def test_expected_profile_must_match_modern_evidence(self) -> None:
        evidence = {"status": "passed", "tests_run": 2, "technical_profile": "python-unittest",
                    "evidence_kind": "unittest-text", "controls_executed": 2}
        self.assertFalse(evidence_has_effective_validation(evidence, expected_profile="future-static"))
        self.assertFalse(evidence_has_effective_validation(
            {"status": "passed", "tests_run": 2}, expected_profile="future-static", allow_legacy_status=True
        ))

    def test_synthetic_deterministic_controls_are_not_automated_tests(self) -> None:
        result = DeterministicControlInterpreter("static-checks", "checks completed").interpret(
            0, "checks completed: 2\n", ""
        )

        self.assertTrue(result.succeeded)
        self.assertEqual(result.controls_executed, 2)
        self.assertIsNone(result.automated_tests_run)
        self.assertEqual(result.evidence_kind, "static-checks")

    def test_registry_is_immutable_and_refuses_invalid_protected_roots(self) -> None:
        profile = TECHNICAL_PROFILES.resolve("python-unittest")
        with self.assertRaises(TypeError):
            TECHNICAL_PROFILES._profiles["other"] = profile  # type: ignore[index]
        with self.assertRaises((AttributeError, TypeError)):
            TECHNICAL_PROFILES._profiles = {}  # type: ignore[misc]
        for root in ("/tests", "\\tests", "..\\tests", "C:\\tests", "\\\\server\\share\\tests"):
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "protected test root"):
                TechnicalProfile("invalid", "synthetic", ("tool",), None, (), ("tool",),
                                 frozenset({"local"}), (root,), (), "static-checks", False,
                                 DeterministicControlInterpreter("static-checks", "ok"))
            with self.subTest(snapshot_root=root), self.assertRaisesRegex(ValueError, "snapshot required path"):
                TechnicalProfile("invalid-snapshot", "synthetic", ("tool",), None, (), ("tool",),
                                 frozenset({"local"}), (), (root,), "static-checks", False,
                                 DeterministicControlInterpreter("static-checks", "ok"))

    def test_synthetic_profile_can_be_registered_without_becoming_a_cli_preset(self) -> None:
        synthetic = TechnicalProfile("synthetic-check", "synthetic", ("tool", "check"), None, (), ("tool",),
                                     frozenset({"local"}), ("checks",), ("checks",), "static-checks", False,
                                     DeterministicControlInterpreter("static-checks", "checks completed"))
        registry = TechnicalProfileRegistry((synthetic,))

        self.assertEqual(registry.resolve("synthetic-check").identifier, "synthetic-check")
        self.assertNotIn("synthetic-check", TECHNICAL_PROFILES.identifiers())

    def test_docker_rejects_a_command_profile_not_registered_by_the_engine(self) -> None:
        unregistered = TechnicalProfile("unregistered", "synthetic", ("tool",), "tool", ("check",),
                                        ("tool",), frozenset({"docker"}), ("checks",), ("checks",), "static-checks", False,
                                        DeterministicControlInterpreter("static-checks", "checks completed"))
        with self.assertRaisesRegex(ValueError, "not registered"):
            DockerRunner().command(Path("C:/safe"), DockerOptions("image"), "devloop-test-one",
                                   profile=unregistered)

    def test_docker_snapshot_uses_profile_required_paths_not_a_universal_tests_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "checks").mkdir()
            (project / "checks" / "result.txt").write_text("ok\n", encoding="utf-8")

            snapshot = build_snapshot(project, required_paths=("checks",))
            try:
                self.assertTrue((snapshot.directory / "checks" / "result.txt").is_file())
            finally:
                remove_snapshot(snapshot)
            with self.assertRaisesRegex(ValueError, "required path"):
                build_snapshot(project, required_paths=("tests",))


if __name__ == "__main__":
    unittest.main()
