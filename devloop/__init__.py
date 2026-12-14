"""DevLoop public API, with lazy exports for validation-only environments."""
from __future__ import annotations

from importlib import import_module
from typing import Any

__version__ = "0.1.0"
_EXPORTS = {
    "CodexClient": ("codex_client", "CodexClient"),
    "CheckpointManager": ("checkpoints", "CheckpointManager"), "CheckpointReport": ("checkpoints", "CheckpointReport"), "CheckpointStatus": ("checkpoints", "CheckpointStatus"),
    "BudgetLimits": ("budget", "BudgetLimits"), "BudgetManager": ("budget", "BudgetManager"), "BudgetSnapshot": ("budget", "BudgetSnapshot"),
    "CodexRunResult": ("models", "CodexRunResult"), "CodexUsage": ("models", "CodexUsage"), "RunStatus": ("models", "RunStatus"),
    "DeveloperAgent": ("agents.developer", "DeveloperAgent"), "DeveloperReport": ("agents.developer", "DeveloperReport"), "DeveloperRun": ("agents.developer", "DeveloperRun"),
    "ReviewerAgent": ("agents.reviewer", "ReviewerAgent"), "ReviewerReport": ("agents.reviewer", "ReviewerReport"), "ReviewerRun": ("agents.reviewer", "ReviewerRun"),
    "PlannerAgent": ("agents.planner", "PlannerAgent"), "PlannerRun": ("agents.planner", "PlannerRun"),
    "DevelopmentPlan": ("planning", "DevelopmentPlan"), "PlanTask": ("planning", "PlanTask"), "PlanRequirement": ("planning", "PlanRequirement"), "PlanStatus": ("planning", "PlanStatus"), "PlanValidation": ("planning", "PlanValidation"), "ProjectSpecification": ("planning", "ProjectSpecification"), "load_specification": ("planning", "load_specification"), "validate_plan": ("planning", "validate_plan"),
    "Orchestrator": ("orchestrator", "Orchestrator"), "OrchestratorConfig": ("orchestrator", "OrchestratorConfig"), "OrchestratorResult": ("orchestrator", "OrchestratorResult"),
    "ResumeManager": ("resume", "ResumeManager"), "ResumePlan": ("resume", "ResumePlan"),
    "AcceptanceCriterion": ("tasks", "AcceptanceCriterion"), "DevelopmentTask": ("tasks", "DevelopmentTask"), "load_task": ("tasks", "load_task"),
    "TestReport": ("test_runner", "TestReport"), "TestRunner": ("test_runner", "TestRunner"), "TestStatus": ("test_runner", "TestStatus"),
    "WorkspaceInfo": ("workspace", "WorkspaceInfo"), "WorkspaceManager": ("workspace", "WorkspaceManager"),
}
__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    value = getattr(import_module(f".{module_name}", __name__), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
