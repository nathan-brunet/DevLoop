"""Read-only semantic reviewer for a completed project."""
from __future__ import annotations
import json
from collections import Counter
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from ..config import JsonValue
from ..models import CodexRunResult, RunStatus
from ..agent_instructions import UTF8_FILE_HANDLING_INSTRUCTIONS
from .developer import CodexRunner, validate_git_target_project

@dataclass(frozen=True, slots=True)
class RequirementAssessment:
    requirement_id: str; status: str; evidence: str
@dataclass(frozen=True, slots=True)
class GlobalReviewerReport:
    verdict: str; summary: str; requirements: tuple[RequirementAssessment, ...]
    blocking_problems: tuple[str, ...]; non_blocking_problems: tuple[str, ...]
    recommendations: tuple[str, ...]; historical_reassessment: tuple[dict[str, object], ...]; limitations: tuple[str, ...]; omitted_requirements: tuple[dict[str, object], ...] = ()
@dataclass(frozen=True, slots=True)
class GlobalReviewerRun:
    codex_result: CodexRunResult; report: GlobalReviewerReport | None; validation_error: str | None = None

class GlobalReviewerAgent:
    def __init__(self, client: CodexRunner, *, runs_dir: Path | str | None = None) -> None:
        self._client=client; self._runs_dir=Path(runs_dir) if runs_dir else Path(__file__).resolve().parents[2]/"runs"
    def review(self, project_dir: Path | str, evidence: dict[str, object], requirement_ids: tuple[str, ...], *,
               model: str | None=None, reasoning_effort: str | None=None, timeout_seconds: float=600., historical_ids: tuple[tuple[str,str],...]=()) -> GlobalReviewerRun:
        project=validate_git_target_project(project_dir, require_clean=False)
        prompt=files("devloop").joinpath("prompts","global_reviewer.md").read_text(encoding="utf-8").format(
            requirement_ids="\n".join(f"- {item}" for item in requirement_ids), evidence=json.dumps(evidence,ensure_ascii=False,indent=2),
            utf8_file_handling=UTF8_FILE_HANDLING_INSTRUCTIONS)
        result=self._client.run(prompt,project,sandbox="read-only",timeout_seconds=timeout_seconds,model=model,
            runs_dir=self._runs_dir,output_schema=global_reviewer_schema(),reasoning_effort=reasoning_effort)
        if result.status is not RunStatus.SUCCEEDED: return GlobalReviewerRun(result,None)
        try: report=_parse(result.structured_response,requirement_ids,historical_ids)
        except (KeyError,TypeError,ValueError) as exc: return GlobalReviewerRun(result,None,f"invalid global reviewer report: {exc}")
        return GlobalReviewerRun(result,report)

def global_reviewer_schema() -> dict[str, JsonValue]:
    return json.loads(files("devloop").joinpath("schemas","global_reviewer.json").read_text(encoding="utf-8"))

def _parse(value: JsonValue | None, requirement_ids: tuple[str,...], historical_ids: tuple[tuple[str,str],...]=()) -> GlobalReviewerReport:
    if not isinstance(value,dict): raise ValueError("missing report")
    rows=tuple(RequirementAssessment(item["requirement_id"],item["status"],item["evidence"]) for item in value["requirements"])
    if Counter(row.requirement_id for row in rows)!=Counter(requirement_ids): raise ValueError("requirements must appear exactly once")
    if any(row.status not in {"passed","failed","unverifiable"} for row in rows): raise ValueError("invalid requirement status")
    report=GlobalReviewerReport(value["verdict"],value["summary"],rows,tuple(value["blocking_problems"]),tuple(value["non_blocking_problems"]),tuple(value["recommendations"]),tuple(value["historical_reassessment"]),tuple(value["limitations"]),tuple(value["omitted_requirements"]))
    if any(not isinstance(item,dict) or not isinstance(item.get("specification_reference"),str) or item.get("status") not in {"passed","failed","unverifiable"} or not isinstance(item.get("evidence"),str) or not item["evidence"].strip() for item in report.omitted_requirements): raise ValueError("omitted requirements are invalid")
    if report.verdict not in {"approved","changes_required","blocked"}: raise ValueError("invalid verdict")
    if report.verdict=="approved" and (any(row.status!="passed" for row in rows) or report.blocking_problems or any(item.get("status")!="passed" for item in report.omitted_requirements if isinstance(item,dict))): raise ValueError("approved verdict is inconsistent")
    if report.verdict=="changes_required" and not (any(row.status=="failed" for row in rows) or report.blocking_problems or any(item.get("status")=="failed" for item in report.omitted_requirements if isinstance(item,dict))): raise ValueError("changes_required verdict is inconsistent")
    if report.verdict=="blocked" and not (any(row.status=="unverifiable" for row in rows) or any(item.get("status")=="unverifiable" for item in report.omitted_requirements if isinstance(item,dict))): raise ValueError("blocked verdict is inconsistent")
    validate_historical_reassessment(report.historical_reassessment,historical_ids)
    return report

def validate_historical_reassessment(rows: tuple[dict[str, object],...], historical_ids: tuple[tuple[str,str],...]) -> None:
    if Counter((item.get("task_id"),item.get("problem_id")) for item in rows if isinstance(item,dict))!=Counter(historical_ids): raise ValueError("historical problems must appear exactly once")
    if any(not isinstance(item,dict) or item.get("status") not in {"resolved","still_open","unverifiable"} or not isinstance(item.get("task_id"),str) or not isinstance(item.get("problem_id"),str) or not isinstance(item.get("evidence"),str) or not item["evidence"].strip() for item in rows): raise ValueError("historical reassessment is invalid")
