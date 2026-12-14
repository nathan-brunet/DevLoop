"""Coordinator for one read-only Planner invocation; it never executes its tasks."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from .agents.planner import PlannerAgent,PlannerRun
from .models import CodexUsage,RunStatus
from .planning import PlanPaths,PlanStatus,PlanStore,PlanValidation,ProjectSpecification,git_head,load_specification,plan_json,project_fingerprint,validate_plan,validation_json
from .targets import validate_git_target_project
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
@dataclass(frozen=True,slots=True)
class PlanResult: paths:PlanPaths; status:PlanStatus; validation:PlanValidation|None; planner_run:PlannerRun|None
class ProjectPlanner:
 def __init__(self,agent:PlannerAgent,*,plans_dir:Path|str|None=None)->None:self.agent=agent;self.store=PlanStore(plans_dir)
 def create(self,project_dir:Path|str,spec_path:Path|str,*,test_preset:str=PYTHON_UNITTEST_PROFILE.identifier,model:str|None=None,timeout_seconds:float=300.0,reasoning_effort:str|None=None)->PlanResult:
  technical_profile=TECHNICAL_PROFILES.resolve(test_preset)
  project=validate_git_target_project(project_dir,require_clean=False); spec=load_specification(spec_path); head=git_head(project); fingerprint=project_fingerprint(project)
  paths=self.store.create(spec,project,head,fingerprint,{"planner_model":model,"planner_effort":reasoning_effort,"timeout_seconds":timeout_seconds,"test_preset":technical_profile.identifier})
  run=self.agent.plan(spec,project,architecture_summary=_architecture(project),technical_profile=technical_profile,model=model,timeout_seconds=timeout_seconds,reasoning_effort=reasoning_effort)
  after_head,after_fingerprint=git_head(project),project_fingerprint(project)
  changed=after_head!=head or after_fingerprint!=fingerprint
  if run.plan is None:
   status=PlanStatus.ERROR; validation=None; error=run.validation_error or run.codex_result.error_message or "planner did not produce a plan"
  elif changed:
   status=PlanStatus.ERROR; validation=None; error="target project changed during planning"
  else:
   validation=validate_plan(run.plan); status=validation.status; error=None; self.store.write(paths.plan,plan_json(run.plan)); self.store.write(paths.validation,validation_json(validation))
  self.store.write(paths.report,{"plan_id":paths.directory.name,"status":status,"error_message":error,"planner_logs":str(run.codex_result.paths.run_dir),"planner_status":run.codex_result.status,"usage":_usage(run.codex_result.usage),"project_unchanged":not changed,"validation":validation_json(validation) if validation else None})
  return PlanResult(paths,status,validation,run)
 def validate(self,ident:str)->PlanValidation:
  paths=self.store.open(ident); value=__import__("json").loads(paths.plan.read_text(encoding="utf-8")); validation=validate_plan(__import__("devloop.planning",fromlist=["plan_from_json"]).plan_from_json(value)); self.store.write(paths.validation,validation_json(validation)); return validation
def _architecture(project:Path)->str:
 names=sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file() and ".git" not in p.parts)
 return "Fichiers observés (lecture seule) :\n"+"\n".join(f"- {n}" for n in names[:200])
def _usage(v:CodexUsage)->dict[str,int|None]:return {k:getattr(v,k) for k in ("input_tokens","cached_input_tokens","cache_write_input_tokens","output_tokens","reasoning_output_tokens")}
