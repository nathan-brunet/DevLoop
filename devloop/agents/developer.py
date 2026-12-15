"""A small, auditable Developer agent backed by :class:`CodexClient`."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Protocol

from ..codex_client import CodexClient
from ..config import JsonValue
from ..models import CodexRunResult, RunStatus
from ..tasks import DevelopmentTask
from ..test_runner import project_fingerprint
from ..test_policy import AgentTestPolicy
from ..agent_instructions import UTF8_FILE_HANDLING_INSTRUCTIONS


class CodexRunner(Protocol):
    def run(
        self, prompt: str, project_dir: Path | str, *, sandbox: str = ..., timeout_seconds: float = ...,
        model: str | None = ..., runs_dir: Path | str | None = ...,
        output_schema: dict[str, JsonValue] | None = ...,
    ) -> CodexRunResult: ...


@dataclass(frozen=True, slots=True)
class DeveloperReport:
    status: str
    summary: str
    files_changed: tuple[str, ...]
    tests: tuple[dict[str, str], ...]
    known_issues: tuple[str, ...]
    decisions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeveloperRun:
    """Technical Codex result plus the declarative report it returned."""

    codex_result: CodexRunResult
    report: DeveloperReport | None

    @property
    def technical_succeeded(self) -> bool:
        return self.codex_result.status is RunStatus.SUCCEEDED


class DeveloperAgent:
    """Implement or correct one task in an explicitly selected clean Git project."""

    def __init__(self, client: CodexRunner, *, runs_dir: Path | str | None = None) -> None:
        self._client = client
        self._runs_dir = Path(runs_dir) if runs_dir is not None else _default_runs_dir()

    def implement(self, task: DevelopmentTask, project_dir: Path | str, *, model: str | None = None,
                  timeout_seconds: float = 300.0, reasoning_effort: str | None = None,
                  protected_paths: tuple[str, ...] = (), shared_context: str | None = None, test_policy: AgentTestPolicy = AgentTestPolicy()) -> DeveloperRun:
        return self._run(task, project_dir, template="developer.md", problems=(), model=model,
                         timeout_seconds=timeout_seconds, reasoning_effort=reasoning_effort,
                         protected_paths=protected_paths, shared_context=shared_context, test_policy=test_policy)

    def correct(self, task: DevelopmentTask, problems: tuple[str, ...] | list[str], project_dir: Path | str, *,
                model: str | None = None, timeout_seconds: float = 300.0, test_policy: AgentTestPolicy = AgentTestPolicy(),
                test_diagnostic: str | None = None) -> DeveloperRun:
        if not problems or not all(problem.strip() for problem in problems):
            raise ValueError("at least one non-empty problem is required for correction")
        return self._run(task, project_dir, template="correction.md", problems=tuple(problems), model=model,
                         timeout_seconds=timeout_seconds, test_policy=test_policy, test_diagnostic=test_diagnostic)

    def _correct_controlled(
        self, task: DevelopmentTask, problems: tuple[str, ...], project_dir: Path | str, *, expected_head: str,
        expected_fingerprint: str, protected_paths: tuple[str, ...], model: str | None, timeout_seconds: float,
        reasoning_effort: str | None = None, shared_context: str | None = None, test_policy: AgentTestPolicy = AgentTestPolicy(),
        test_diagnostic: str | None = None,
    ) -> DeveloperRun:
        """Internal orchestrator-only correction for a verified dirty target."""
        project = validate_git_target_project(project_dir, require_clean=False)
        if _git_head(project) != expected_head or project_fingerprint(project) != expected_fingerprint:
            raise ValueError("controlled correction target changed unexpectedly")
        prompt = self._build_prompt(task, "correction.md", problems, protected_paths, test_policy, shared_context,
                                    test_diagnostic)
        result = self._client.run(prompt, project, sandbox="workspace-write", timeout_seconds=timeout_seconds,
                                  model=model, reasoning_effort=reasoning_effort, runs_dir=self._runs_dir, output_schema=developer_schema())
        report = _report_from_response(result.structured_response) if result.status is RunStatus.SUCCEEDED else None
        return DeveloperRun(result, report)

    def _run(self, task: DevelopmentTask, project_dir: Path | str, *, template: str, problems: tuple[str, ...],
             model: str | None, timeout_seconds: float, reasoning_effort: str | None = None,
             protected_paths: tuple[str, ...] = (), shared_context: str | None = None, test_policy: AgentTestPolicy = AgentTestPolicy(),
             test_diagnostic: str | None = None) -> DeveloperRun:
        project = validate_target_project(project_dir)
        prompt = self._build_prompt(task, template, problems, protected_paths, test_policy, shared_context, test_diagnostic)
        result = self._client.run(prompt, project, sandbox="workspace-write", timeout_seconds=timeout_seconds,
                                  model=model, reasoning_effort=reasoning_effort, runs_dir=self._runs_dir, output_schema=developer_schema())
        report = _report_from_response(result.structured_response) if result.status is RunStatus.SUCCEEDED else None
        return DeveloperRun(result, report)

    @staticmethod
    def _build_prompt(task: DevelopmentTask, template: str, problems: tuple[str, ...],
                      protected_paths: tuple[str, ...] = (), test_policy: AgentTestPolicy = AgentTestPolicy(), shared_context: str | None = None,
                      test_diagnostic: str | None = None) -> str:
        source = files("devloop").joinpath("prompts", template).read_text(encoding="utf-8")
        criteria = "\n".join(f"- {item}" for item in task.acceptance_criteria)
        constraints = "\n".join(f"- {item}" for item in task.constraints) or "- Aucune contrainte supplémentaire."
        issue_text = "\n".join(f"- {item}" for item in problems) or "- Sans objet."
        protected_text = "\n".join(f"- {item}" for item in protected_paths) or "- Aucun fichier protégé."
        return source.format(identifier=task.identifier, title=task.title, description=task.description,
                             acceptance_criteria=criteria, constraints=constraints, problems=issue_text,
                             protected_paths=protected_text, shared_context=shared_context or "- Aucun contexte historique.",
                             test_diagnostic=test_diagnostic or "Aucun diagnostic TestRunner supplémentaire fourni.",
                             test_execution_instructions=test_policy.developer_instructions(),
                             utf8_file_handling=UTF8_FILE_HANDLING_INSTRUCTIONS)


def developer_schema() -> dict[str, JsonValue]:
    """Return a fresh strict schema compatible with Codex CLI."""
    return json.loads(files("devloop").joinpath("schemas", "developer.json").read_text(encoding="utf-8"))


def validate_target_project(project_dir: Path | str) -> Path:
    """Validate the clean, distinct target required by the Developer."""
    return validate_git_target_project(project_dir, require_clean=True)


def validate_git_target_project(project_dir: Path | str, *, require_clean: bool) -> Path:
    """Validate a Git target while optionally allowing work in progress."""
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"target project is not a directory: {project}")
    if project == _devloop_root():
        raise ValueError("DevLoop itself cannot be used as the target project")
    completed = subprocess.run(["git", "-C", str(project), "status", "--porcelain"], text=True,
                               encoding="utf-8", errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError(f"target project is not a Git repository: {project}")
    if require_clean and completed.stdout.strip():
        raise ValueError(f"target project has uncommitted changes: {project}")
    return project


def _report_from_response(value: JsonValue | None) -> DeveloperReport:
    if not isinstance(value, dict):
        raise ValueError("Codex returned no developer report")
    # The client already validates the schema; these conversions make the public API immutable.
    return DeveloperReport(value["status"], value["summary"], tuple(value["files_changed"]),
                           tuple(dict(test) for test in value["tests"]), tuple(value["known_issues"]),
                           tuple(value["decisions"]))


def _devloop_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_runs_dir() -> Path:
    return _devloop_root() / "runs"


def _git_head(project: Path) -> str:
    completed = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"], text=True, encoding="utf-8",
                               errors="replace", capture_output=True, check=False)
    if completed.returncode != 0:
        raise ValueError("target project has no readable HEAD")
    return completed.stdout.strip()
