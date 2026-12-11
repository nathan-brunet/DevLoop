"""Read-only workflow discovery, summaries and conservative issue tracking."""
from __future__ import annotations
import hashlib, json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

@dataclass(frozen=True, slots=True)
class WorkflowSummary:
    workflow_id: str; project: str | None; task: str | None; mode: str | None; status: str | None
    duration_seconds: float | None; corrections: int | None; checkpoint: str | None; resume_eligible: bool | None

def load_json(path: Path) -> dict[str, Any] | None:
    try:
        value=json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError): return None

def list_workflows(runs_dir: Path, *, status: str | None=None, project: str | None=None) -> tuple[WorkflowSummary,...]:
    rows=[]
    for directory in sorted((p for p in runs_dir.glob("workflow-*") if p.is_dir()), reverse=True):
        config=load_json(directory/"config.json") or {}; report=load_json(directory/"report.json") or {}; state=load_json(directory/"state.json") or {}
        value=report.get("status", state.get("phase")); target=str(config.get("original_project_dir") or report.get("original_project_dir") or "")
        if status and value != status: continue
        if project and project.lower() not in target.lower(): continue
        checkpoint=report.get("checkpoint") or state.get("checkpoint") or {}
        rows.append(WorkflowSummary(directory.name,target or None,str(config.get("task")) if config.get("task") else None,
          str(config.get("mode")) if config.get("mode") else None,str(value) if value else None,
          _number(report.get("active_duration_seconds",report.get("duration_seconds"))), _integer(report.get("corrections",state.get("corrections"))),
          str(checkpoint.get("commit_hash")) if isinstance(checkpoint,dict) and checkpoint.get("commit_hash") else None,
          _eligible(state,config)))
    return tuple(rows)

def issue_history(steps: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Allocate DevLoop IDs by stable evidence fingerprint, never reviewer-local IDs."""
    records: dict[str,list[dict[str,Any]]]={}; known: dict[str,str]={}; sequence=0
    for index,step in enumerate(steps):
        report=step.get("report") if step.get("stage")=="review" else None
        for issue in report.get("issues",[]) if isinstance(report,dict) else []:
            if not isinstance(issue,dict): continue
            key=hashlib.sha256("\0".join(str(issue.get(x,"")) for x in ("file","description","suggested_fix","category")).encode()).hexdigest()
            stable=known.get(key)
            if stable is None:
                sequence+=1; stable=f"DL-ISSUE-{sequence:03d}"; known[key]=stable
            records.setdefault(stable,[]).append({"review_index":index,"review_issue_id":issue.get("id"),"blocking":issue.get("blocking"),"description":issue.get("description"),"evidence":issue.get("evidence")})
    return records

def classify_issues(steps: list[dict[str, Any]]) -> tuple[list[dict[str,Any]],list[dict[str,Any]]]:
    history=issue_history(steps); unresolved=[]; resolved=[]
    last_review=max((i for i,s in enumerate(steps) if s.get("stage")=="review"), default=-1)
    for stable,occurrences in history.items():
        current = occurrences[-1]["review_index"] == last_review
        item={"id":stable,"history":occurrences,"status":"open" if current and occurrences[-1].get("blocking") else "resolution_uncertain"}
        unresolved.append(item) # Absence is evidence of neither resolution nor disappearance.
    return resolved,unresolved

def _eligible(state:dict[str,Any],config:dict[str,Any])->bool|None:
    if not state or config.get("workspace_mode")!="worktree": return False if state else None
    return state.get("phase") not in {"succeeded","failed","blocked","max_corrections_reached","integrity_failed","checkpointed"}
def _number(v:object)->float|None: return float(v) if isinstance(v,(int,float)) else None
def _integer(v:object)->int|None: return v if isinstance(v,int) else None
