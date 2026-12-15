"""Read-only planner producing a structured, non-executable development plan."""
from __future__ import annotations
import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from ..config import JsonValue
from ..models import CodexRunResult,RunStatus
from ..planning import DevelopmentPlan,ProjectSpecification,plan_from_json
from ..technical_profiles import PYTHON_UNITTEST_PROFILE, TechnicalProfile
from ..agent_instructions import UTF8_FILE_HANDLING_INSTRUCTIONS
from .developer import CodexRunner
@dataclass(frozen=True,slots=True)
class PlannerRun: codex_result:CodexRunResult; plan:DevelopmentPlan|None; validation_error:str|None=None
class PlannerAgent:
 def __init__(self,client:CodexRunner,*,runs_dir:Path|str|None=None)->None:self.client=client; self.runs_dir=Path(runs_dir) if runs_dir else Path(__file__).resolve().parents[2]/"runs"
 def plan(self,specification:ProjectSpecification,project:Path,*,architecture_summary:str,technical_profile:TechnicalProfile=PYTHON_UNITTEST_PROFILE,model:str|None=None,timeout_seconds:float=300.0,reasoning_effort:str|None=None)->PlannerRun:
  prompt=files("devloop").joinpath("prompts","planner.md").read_text(encoding="utf-8").format(specification=specification.original,architecture=architecture_summary,technical_profile=technical_profile.agent_context(),utf8_file_handling=UTF8_FILE_HANDLING_INSTRUCTIONS)
  result=self.client.run(prompt,project,sandbox="read-only",timeout_seconds=timeout_seconds,model=model,reasoning_effort=reasoning_effort,runs_dir=self.runs_dir,output_schema=planner_schema())
  if result.status is not RunStatus.SUCCEEDED:return PlannerRun(result,None)
  try:return PlannerRun(result,plan_from_json(result.structured_response))
  except ValueError as exc:return PlannerRun(result,None,str(exc))
def planner_schema()->dict[str,JsonValue]:return json.loads(files("devloop").joinpath("schemas","planner.json").read_text(encoding="utf-8"))
