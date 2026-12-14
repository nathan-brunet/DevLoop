"""Typed, deterministic interpretation of TestRunner output.

Interpreters are DevLoop code selected by an immutable technical profile. They
never execute commands and never trust a project, agent, or TOML file to
describe how output should be interpreted.
"""
from __future__ import annotations

import re
import json
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ValidationInterpretation:
    """Meaning extracted from one completed validation command."""

    succeeded: bool
    evidence_kind: str
    controls_executed: int | None
    automated_tests_run: int | None
    message: str | None = None


class ValidationResultInterpreter(Protocol):
    """A code-owned parser for one registered technical profile."""

    def interpret(self, exit_code: int | None, stdout: str, stderr: str) -> ValidationInterpretation: ...


@dataclass(frozen=True, slots=True)
class UnittestResultInterpreter:
    """Preserve unittest's historical ``Ran N tests`` evidence contract."""

    evidence_kind: str = "unittest-text"

    def interpret(self, exit_code: int | None, stdout: str, stderr: str) -> ValidationInterpretation:
        match = re.search(r"^Ran (\d+) tests? in ", stdout + "\n" + stderr, flags=re.MULTILINE)
        tests_run = int(match.group(1)) if match else None
        if exit_code == 0 and tests_run not in (None, 0):
            return ValidationInterpretation(True, self.evidence_kind, tests_run, tests_run)
        if exit_code == 0 and tests_run == 0:
            return ValidationInterpretation(False, self.evidence_kind, 0, 0, "No tests were detected.")
        if exit_code == 0:
            return ValidationInterpretation(False, self.evidence_kind, None, None,
                                            "Test output could not be interpreted.")
        return ValidationInterpretation(False, self.evidence_kind, tests_run, tests_run)


@dataclass(frozen=True, slots=True)
class DeterministicControlInterpreter:
    """Test-only extensibility example for non-test deterministic controls."""

    evidence_kind: str
    completion_marker: str

    def interpret(self, exit_code: int | None, stdout: str, stderr: str) -> ValidationInterpretation:
        match = re.search(re.escape(self.completion_marker) + r"\s*:\s*(\d+)\b", stdout + "\n" + stderr)
        controls = int(match.group(1)) if match else None
        return ValidationInterpretation(exit_code == 0 and controls not in (None, 0), self.evidence_kind,
                                        controls, None,
                                        None if controls not in (None, 0) else "Validation output could not be interpreted.")


@dataclass(frozen=True, slots=True)
class WebStaticResultInterpreter:
    """Interpret the stable JSON emitted by DevLoop's static web validator."""

    evidence_kind: str = "web-static-controls-v1"

    def interpret(self, exit_code: int | None, stdout: str, stderr: str) -> ValidationInterpretation:
        try:
            value = json.loads(stdout)
        except (TypeError, json.JSONDecodeError):
            value = None
        controls = value.get("controls_executed") if isinstance(value, dict) else None
        failures = value.get("controls_failed") if isinstance(value, dict) else None
        passed = value.get("controls_passed") if isinstance(value, dict) else None
        inspected = value.get("inspected_files") if isinstance(value, dict) else None
        if (_web_static_evidence_is_coherent(value, controls, passed, failures, inspected) and
                exit_code == 0 and not failures):
            return ValidationInterpretation(True, self.evidence_kind, controls, None)
        return ValidationInterpretation(False, self.evidence_kind,
                                        controls if isinstance(controls, int) and not isinstance(controls, bool) else None,
                                        None, "Les contrôles web statiques sont absents, invalides ou en échec.")


def _web_static_evidence_is_coherent(value: object, controls: object, passed: object,
                                     failures: object, inspected: object) -> bool:
    if not isinstance(value, dict) or value.get("format") != "devloop-web-static-v1":
        return False
    if not (isinstance(controls, int) and not isinstance(controls, bool) and controls > 0):
        return False
    if not (isinstance(passed, list) and isinstance(failures, list) and isinstance(inspected, list)):
        return False
    if len(passed) + len(failures) != controls or not inspected:
        return False
    if (any(not isinstance(item, str) or not item.strip() for item in passed) or
            len(passed) != len(set(passed)) or
            any(not _safe_evidence_path(item) for item in inspected) or
            len(inspected) != len(set(inspected))):
        return False
    return all(isinstance(item, dict) and isinstance(item.get("file"), str) and item["file"].strip() and
               isinstance(item.get("message"), str) and item["message"].strip() for item in failures)


def _safe_evidence_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")) or ".." in value.replace("\\", "/").split("/"):
        return False
    return "\\" not in value and ":" not in value
