"""Explicit, auditable local test execution for trusted target projects.

This module intentionally does not sandbox test code.  It is only suitable for
projects the user trusts or is experimenting with.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from .targets import validate_git_target_project


class TestStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    ERROR = "error"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class TestRunPaths:
    run_dir: Path
    stdout_log: Path
    stderr_log: Path
    report: Path


@dataclass(frozen=True, slots=True)
class TestReport:
    status: TestStatus
    command: tuple[str, ...]
    exit_code: int | None
    duration_seconds: float
    tests_run: int | None
    stdout_log: Path
    stderr_log: Path
    error_message: str | None
    run_id: str
    project_fingerprint: str
    paths: TestRunPaths

    def as_evidence(self) -> dict[str, object]:
        """Produce the non-sensitive fields supplied to the Reviewer."""
        return {
            "status": self.status,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "duration_seconds": self.duration_seconds,
            "tests_run": self.tests_run,
            "error_message": self.error_message,
            "run_id": self.run_id,
            "project_fingerprint": self.project_fingerprint,
        }


class TestRunner:
    """Run the small allow-list of DevLoop-owned test presets without a shell."""

    PYTHON_UNITTEST = "python-unittest"

    def __init__(self, *, runs_dir: Path | str | None = None, python_executable: str | None = None) -> None:
        self._runs_dir = Path(runs_dir) if runs_dir is not None else _default_runs_dir()
        self._python_executable = python_executable or sys.executable

    def run_preset(
        self,
        project_dir: Path | str,
        preset: str,
        *,
        allow_local_execution: bool,
        timeout_seconds: float = 300.0,
    ) -> TestReport:
        project = validate_git_target_project(project_dir, require_clean=False)
        if preset != self.PYTHON_UNITTEST:
            raise ValueError(f"unsupported test preset: {preset}")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        command = (self._python_executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v")
        fingerprint = project_fingerprint(project)
        paths, run_id = self._create_paths()
        if not allow_local_execution:
            report = self._report(TestStatus.UNVERIFIED, command, None, 0.0, None, "", "", 
                "Local test execution requires --allow-local-test-execution.", run_id, fingerprint, paths)
            self._persist(report, "", "")
            return report
        started = time.monotonic()
        try:
            completed = subprocess.run(command, cwd=project, text=True, encoding="utf-8", errors="replace",
                                       capture_output=True, timeout=timeout_seconds, check=False, shell=False,
                                       env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            stdout, stderr = completed.stdout or "", completed.stderr or ""
            tests_run = _tests_run(stdout + "\n" + stderr)
            status = TestStatus.PASSED if completed.returncode == 0 and tests_run not in (None, 0) else TestStatus.FAILED
            message = "No tests were detected." if completed.returncode == 0 and tests_run == 0 else None
            report = self._report(status, command, completed.returncode, time.monotonic() - started, tests_run,
                                  stdout, stderr, message, run_id, fingerprint, paths)
        except subprocess.TimeoutExpired as exc:
            stdout, stderr = _as_text(exc.stdout), _as_text(exc.stderr)
            report = self._report(TestStatus.TIMEOUT, command, None, time.monotonic() - started,
                                  _tests_run(stdout + "\n" + stderr), stdout, stderr,
                                  f"Tests timed out after {timeout_seconds:g} seconds.", run_id, fingerprint, paths)
        except OSError as exc:
            report = self._report(TestStatus.ERROR, command, None, time.monotonic() - started, None, "", "",
                                  f"Unable to start tests: {exc}", run_id, fingerprint, paths)
        self._persist(report, stdout if 'stdout' in locals() else "", stderr if 'stderr' in locals() else "")
        return report

    def _create_paths(self) -> tuple[TestRunPaths, str]:
        run_id = f"test-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"
        run_dir = self._runs_dir.resolve() / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        return TestRunPaths(run_dir, run_dir / "stdout.log", run_dir / "stderr.log", run_dir / "report.json"), run_id

    @staticmethod
    def _report(status: TestStatus, command: tuple[str, ...], exit_code: int | None, duration: float,
                tests_run: int | None, stdout: str, stderr: str, message: str | None, run_id: str,
                fingerprint: str, paths: TestRunPaths) -> TestReport:
        return TestReport(status, command, exit_code, duration, tests_run, paths.stdout_log, paths.stderr_log,
                          message, run_id, fingerprint, paths)

    @staticmethod
    def _persist(report: TestReport, stdout: str, stderr: str) -> None:
        report.stdout_log.write_text(stdout, encoding="utf-8")
        report.stderr_log.write_text(stderr, encoding="utf-8")
        payload = {
            "status": report.status, "command": list(report.command), "exit_code": report.exit_code,
            "duration_seconds": report.duration_seconds, "tests_run": report.tests_run,
            "stdout_log": report.stdout_log.name, "stderr_log": report.stderr_log.name,
            "error_message": report.error_message, "run_id": report.run_id,
            "project_fingerprint": report.project_fingerprint,
        }
        report.paths.report.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def project_fingerprint(project_dir: Path | str) -> str:
    """Hash every regular project file except Git's internal database."""
    project = Path(project_dir).resolve()
    digest = hashlib.sha256()
    for path in sorted((item for item in project.rglob("*") if item.is_file() and ".git" not in item.parts),
                       key=lambda item: item.relative_to(project).as_posix()):
        relative = path.relative_to(project).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        with path.open("rb") as handle:
            while block := handle.read(1024 * 1024):
                digest.update(block)
    return digest.hexdigest()


def _tests_run(output: str) -> int | None:
    import re
    match = re.search(r"^Ran (\d+) tests? in ", output, flags=re.MULTILINE)
    return int(match.group(1)) if match else None


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _default_runs_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "runs"
