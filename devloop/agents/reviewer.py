"""Independent read-only review agent backed by :class:`CodexClient`."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from ..config import JsonValue
from ..models import CodexRunResult, RunStatus
from ..tasks import DevelopmentTask
from ..test_runner import TestReport, TestStatus, failure_diagnostic, project_fingerprint
from ..test_policy import AgentTestPolicy
from ..multicomponent_execution import ValidationBatch
from ..agent_instructions import UTF8_FILE_HANDLING_INSTRUCTIONS
from .developer import CodexRunner, validate_git_target_project


@dataclass(frozen=True, slots=True)
class ReviewCriterion:
    criterion_id: str
    status: str
    evidence: str


@dataclass(frozen=True, slots=True)
class ReviewIssue:
    id: str
    severity: str
    category: str
    blocking: bool
    file: str
    description: str
    evidence: str
    suggested_fix: str


@dataclass(frozen=True, slots=True)
class ReviewTest:
    command: str
    status: str
    details: str


@dataclass(frozen=True, slots=True)
class ReviewerReport:
    status: str
    summary: str
    acceptance_criteria: tuple[ReviewCriterion, ...]
    issues: tuple[ReviewIssue, ...]
    tests: tuple[ReviewTest, ...]
    recommendations: tuple[str, ...]
    limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReviewerRun:
    codex_result: CodexRunResult
    report: ReviewerReport | None
    validation_error: str | None = None

    @property
    def technical_succeeded(self) -> bool:
        return self.codex_result.status is RunStatus.SUCCEEDED


class ReviewerAgent:
    """Assess a target project independently, without changing it."""

    def __init__(self, client: CodexRunner, *, runs_dir: Path | str | None = None) -> None:
        self._client = client
        self._runs_dir = Path(runs_dir) if runs_dir is not None else _default_runs_dir()

    def review(
        self,
        task: DevelopmentTask,
        project_dir: Path | str,
        *,
        developer_report: JsonValue | None = None,
        test_report: TestReport | ValidationBatch | None = None,
        base_ref: str = "HEAD",
        model: str | None = None,
        timeout_seconds: float = 300.0,
        reasoning_effort: str | None = None, shared_context: str | None = None, test_policy: AgentTestPolicy = AgentTestPolicy(),
    ) -> ReviewerRun:
        if not base_ref.strip():
            raise ValueError("base_ref must not be empty")
        project = validate_review_target(project_dir)
        current_fingerprint = project_fingerprint(project)
        if test_report is not None and test_report.project_fingerprint != current_fingerprint:
            raise ValueError("test report is stale: the target project changed after test execution")
        provenance = _verified_test_provenance(test_report, current_fingerprint)
        diagnostic = (test_report.failure_diagnostic() if isinstance(test_report, ValidationBatch)
                      else failure_diagnostic(test_report, expected_fingerprint=current_fingerprint)
                      if test_report is not None and test_report.status is TestStatus.FAILED else None)
        prompt = self._build_prompt(task, developer_report, test_report, base_ref, test_policy, shared_context,
                                    diagnostic, provenance)
        result = self._client.run(
            prompt, project, sandbox="read-only", timeout_seconds=timeout_seconds, model=model,
            runs_dir=self._runs_dir, output_schema=reviewer_schema(), reasoning_effort=reasoning_effort,
        )
        if result.status is not RunStatus.SUCCEEDED:
            return ReviewerRun(result, None)
        try:
            report = _report_from_response(result.structured_response, task, test_report)
        except (KeyError, TypeError, ValueError) as exc:
            return ReviewerRun(result, None, f"invalid reviewer report: {exc}")
        return ReviewerRun(result, report)

    @staticmethod
    def _build_prompt(task: DevelopmentTask, developer_report: JsonValue | None, test_report: TestReport | ValidationBatch | None,
                      base_ref: str, test_policy: AgentTestPolicy = AgentTestPolicy(), shared_context: str | None = None,
                      test_diagnostic: str | None = None, test_provenance: dict[str, object] | None = None) -> str:
        source = files("devloop").joinpath("prompts", "reviewer.md").read_text(encoding="utf-8")
        criteria = "\n".join(f"- {item.id}: {item.text}" for item in task.identified_acceptance_criteria)
        constraints = "\n".join(f"- {item}" for item in task.constraints) or "- Aucune contrainte supplémentaire."
        declarative_report = (
            json.dumps(developer_report, ensure_ascii=False, indent=2)
            if developer_report is not None else "Aucun rapport Developer fourni."
        )
        evidence = test_report.as_evidence() if test_report else None
        if evidence is not None and test_diagnostic is not None:
            evidence["failure_diagnostic"] = test_diagnostic
        if evidence is not None and test_provenance is not None:
            evidence["devloop_provenance"] = test_provenance
        test_evidence = json.dumps(evidence, ensure_ascii=False, indent=2) if evidence is not None else (
            "Aucun rapport TestRunner indépendant fourni."
        )
        return source.format(
            identifier=task.identifier, title=task.title, description=task.description,
            acceptance_criteria=criteria, constraints=constraints, base_ref=base_ref,
            developer_report=declarative_report,
            test_report=test_evidence,
            shared_context=shared_context or "- Aucun contexte historique.",
            test_execution_instructions=test_policy.reviewer_instructions(),
            utf8_file_handling=UTF8_FILE_HANDLING_INSTRUCTIONS,
        )


def reviewer_schema() -> dict[str, JsonValue]:
    """Return a fresh strict schema compatible with Codex CLI."""
    return json.loads(files("devloop").joinpath("schemas", "reviewer.json").read_text(encoding="utf-8"))


def validate_review_target(project_dir: Path | str) -> Path:
    """The Reviewer permits dirty targets because they are its subject."""
    return validate_git_target_project(project_dir, require_clean=False)


def _verified_test_provenance(test_report: TestReport | ValidationBatch | None, current_fingerprint: str) -> dict[str, object] | None:
    if test_report is None:
        return None
    if test_report.project_fingerprint != current_fingerprint:
        raise ValueError("test report is stale: the target project changed after test execution")
    return {"verified_by": "DevLoop", "project_fingerprint_expected": current_fingerprint,
            "project_fingerprint_reported": test_report.project_fingerprint, "project_fingerprint_matches": True}


def _report_from_response(value: JsonValue | None, task: DevelopmentTask,
                          test_report: TestReport | ValidationBatch | None) -> ReviewerReport:
    if not isinstance(value, dict):
        raise ValueError("Codex returned no reviewer report")
    criteria = tuple(ReviewCriterion(item["criterion_id"], item["status"], item["evidence"])
                     for item in value["acceptance_criteria"])
    issues = tuple(ReviewIssue(item["id"], item["severity"], item["category"], item["blocking"], item["file"],
                               item["description"], item["evidence"], item["suggested_fix"])
                   for item in value["issues"])
    tests = tuple(ReviewTest(item["command"], item["status"], item["details"]) for item in value["tests"])
    report = ReviewerReport(value["status"], value["summary"], criteria, issues, tests,
                            tuple(value["recommendations"]), tuple(value["limitations"]))
    _validate_report_decisions(report, task, test_report)
    return report


def _validate_report_decisions(report: ReviewerReport, task: DevelopmentTask, test_report: TestReport | ValidationBatch | None) -> None:
    reported_criteria = Counter(item.criterion_id for item in report.acceptance_criteria)
    expected_criteria = Counter(item.id for item in task.identified_acceptance_criteria)
    if reported_criteria != expected_criteria:
        raise ValueError("review report must contain every original acceptance criterion exactly once")
    if report.status != "approved":
        return
    if any(issue.blocking for issue in report.issues):
        raise ValueError("an approved review cannot contain blocking issues")
    if any(criterion.status in {"failed", "unverified"} for criterion in report.acceptance_criteria):
        raise ValueError("an approved review cannot contain failed or unverified acceptance criteria")
    if test_report is not None and (test_report.status is not TestStatus.PASSED or not test_report.has_effective_validation):
        raise ValueError("an approved review cannot rely on failed or unverified tests")


def _default_runs_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "runs"
