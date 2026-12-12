"""Versioned, bounded project context kept outside the target repository."""
from __future__ import annotations
import json, os
from pathlib import Path

FORMAT_VERSION = 1
MAX_CONTEXT_CHARS = 6000

def initial(plan_id: str, project: Path, project_run_id: str, plan: dict[str, object]) -> dict[str, object]:
    tasks = plan.get("tasks", [])
    constraints = sorted({item for task in tasks if isinstance(task, dict) for item in task.get("constraints", []) if isinstance(item, str)}) if isinstance(tasks, list) else []
    return {"format_version": FORMAT_VERSION, "plan_id": plan_id, "project": str(project), "project_run_id": project_run_id,
            "summary": plan.get("summary", ""), "decisions": plan.get("decisions", []),
            "technologies": plan.get("technologies", []), "constraints": constraints, "completed_tasks": [],
            "open_problems": [], "open_recommendations": []}

def render(context: dict[str, object]) -> str:
    """Historical data only; deterministic truncation avoids prompt growth."""
    essential = {key: context.get(key) for key in ("format_version", "plan_id", "project", "project_run_id", "summary", "decisions", "technologies", "constraints")}
    tasks = context.get("completed_tasks", [])
    selected = tasks[-3:] if isinstance(tasks, list) else []
    compact = {**essential, "completed_tasks": selected,
               "open_problems": context.get("open_problems", [])[-10:], "open_recommendations": context.get("open_recommendations", [])[-10:]}
    compact["omitted"] = isinstance(tasks, list) and len(tasks) > len(selected)
    def crop(value: object, limit: int) -> object:
        if isinstance(value, str): return value if len(value) <= limit else value[:limit] + "…"
        if isinstance(value, list): return [crop(item, limit) for item in value]
        if isinstance(value, dict): return {str(key): crop(item, limit) for key, item in value.items()}
        return value
    limit = 512
    while True:
        reduced = crop(compact, limit)
        if reduced != compact: reduced["omitted"] = True
        text = json.dumps(reduced, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(text) <= MAX_CONTEXT_CHARS: return text
        limit //= 2
        if limit < 1:
            return json.dumps({"format_version": FORMAT_VERSION, "omitted": True}, separators=(",", ":"))

def save(directory: Path, context: dict[str, object]) -> Path:
    target = directory / "context.json"; temporary = directory / "context.json.tmp"
    temporary.write_text(json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target); return target

def add_completed(context: dict[str, object], task_id: str, checkpoint: str, report: dict[str, object]) -> None:
    tasks = context["completed_tasks"]
    if not isinstance(tasks, list): raise ValueError("invalid project context")
    steps = report.get("steps", [])
    developer_rows = [item.get("report") for item in steps if isinstance(item, dict) and item.get("stage") in {"implementation", "correction"} and isinstance(item.get("report"), dict)] if isinstance(steps, list) else []
    task = developer_rows[-1] if developer_rows else {}
    files = sorted({name for row in developer_rows for name in row.get("files_changed", []) if isinstance(name, str)})
    review = report.get("last_reviewer_verdict")
    tests = report.get("last_test_status")
    tasks.append({"id": task_id, "checkpoint": checkpoint,
                  "summary": task.get("summary") if isinstance(task, dict) else None,
                  "files": files,
                  "tests": tests, "review": review})
    issues = report.get("unresolved_issues", [])
    if isinstance(issues, list):
        existing = context.setdefault("open_problems", [])
        if isinstance(existing, list): existing.extend({"task": task_id, "problem": item} for item in issues)
    review_row = next((item for item in reversed(steps) if isinstance(item, dict) and item.get("stage") == "review"), None) if isinstance(steps, list) else None
    recommendations = review_row.get("report", {}).get("recommendations", []) if isinstance(review_row, dict) and isinstance(review_row.get("report"), dict) else []
    if isinstance(recommendations, list):
        existing = context.setdefault("open_recommendations", [])
        if isinstance(existing, list): existing.extend({"task": task_id, "recommendation": item} for item in recommendations)
