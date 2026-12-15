"""Coordinator for one read-only Planner invocation; it never executes its tasks."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from .agents.planner import PlannerAgent,PlannerRun
from .models import CodexUsage,RunStatus
from .planning import MULTICOMPONENT_PLAN_FORMAT_VERSION,PlanPaths,PlanStatus,PlanStore,PlanValidation,ProjectSpecification,_hash_json,git_head,load_persisted_plan_metadata,load_specification,plan_json,project_fingerprint,validate_plan,validation_json
from .project_config import ProjectProfile, components_from_json
from .targets import validate_git_target_project
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
@dataclass(frozen=True,slots=True)
class PlanResult: paths:PlanPaths; status:PlanStatus; validation:PlanValidation|None; planner_run:PlannerRun|None
class ProjectPlanner:
 def __init__(self,agent:PlannerAgent,*,plans_dir:Path|str|None=None)->None:self.agent=agent;self.store=PlanStore(plans_dir)
 def create(self,project_dir:Path|str,spec_path:Path|str,*,test_preset:str|None=None,project_profile:ProjectProfile|None=None,model:str|None=None,timeout_seconds:float=300.0,reasoning_effort:str|None=None)->PlanResult:
  if project_profile is not None and project_profile.is_multi_component and test_preset is not None: raise ValueError("a multi-component profile cannot select one test preset")
  selected_preset=test_preset or (
    str(project_profile.values.get("test_preset", PYTHON_UNITTEST_PROFILE.identifier))
    if project_profile and not project_profile.is_multi_component
    else PYTHON_UNITTEST_PROFILE.identifier
  )
  technical_profile=TECHNICAL_PROFILES.resolve(selected_preset)
  project=validate_git_target_project(project_dir,require_clean=False); spec=load_specification(spec_path); head=git_head(project); fingerprint=project_fingerprint(project)
  components=components_from_json(project,[item.as_json() for item in project_profile.components]) if project_profile and project_profile.is_multi_component else ()
  if project_profile is not None and project_profile.project != project: raise ValueError("profile targets another project")
  metadata={"planner_model":model,"planner_effort":reasoning_effort,"timeout_seconds":timeout_seconds,"test_preset":technical_profile.identifier}
  if components:
   serialized=[item.as_json() for item in project_profile.topological_components()]
   metadata={"planner_model":model,"planner_effort":reasoning_effort,"timeout_seconds":timeout_seconds,"format_version":MULTICOMPONENT_PLAN_FORMAT_VERSION,"multi_component":True,"components":serialized,"components_fingerprint":_hash_json(serialized),"project_profile":{"name":project_profile.name,"source":str(project_profile.source)}}
  paths=self.store.create(spec,project,head,fingerprint,metadata)
  run=self.agent.plan(spec,project,architecture_summary=_architecture(project),technical_profile=None if components else technical_profile,components=components,model=model,timeout_seconds=timeout_seconds,reasoning_effort=reasoning_effort)
  after_head,after_fingerprint=git_head(project),project_fingerprint(project)
  changed=after_head!=head or after_fingerprint!=fingerprint
  if run.plan is None:
   status=PlanStatus.ERROR; validation=None; error=run.validation_error or run.codex_result.error_message or "planner did not produce a plan"
  elif changed:
   status=PlanStatus.ERROR; validation=None; error="target project changed during planning"
  else:
   validation=validate_plan(run.plan,component_ids=tuple(item.identifier for item in components),require_component_attributions=bool(components)); status=validation.status; error=None; self.store.write(paths.plan,plan_json(run.plan)); self.store.write(paths.validation,validation_json(validation))
  self.store.write(paths.report,{"plan_id":paths.directory.name,"status":status,"error_message":error,"planner_logs":str(run.codex_result.paths.run_dir),"planner_status":run.codex_result.status,"usage":_usage(run.codex_result.usage),"project_unchanged":not changed,"validation":validation_json(validation) if validation else None})
  return PlanResult(paths,status,validation,run)
 def validate(self,ident:str)->PlanValidation:
  paths=self.store.open(ident); value=__import__("json").loads(paths.plan.read_text(encoding="utf-8")); metadata=load_persisted_plan_metadata(paths,ident); validation=validate_plan(__import__("devloop.planning",fromlist=["plan_from_json"]).plan_from_json(value),component_ids=tuple(item.identifier for item in metadata.components),require_component_attributions=metadata.multi_component); self.store.write(paths.validation,validation_json(validation)); return validation
def _architecture(project:Path)->str:
 names=sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file() and ".git" not in p.parts)
 return "Fichiers observés (lecture seule) :\n"+"\n".join(f"- {n}" for n in names[:200])
def _usage(v:CodexUsage)->dict[str,int|None]:return {k:getattr(v,k) for k in ("input_tokens","cached_input_tokens","cache_write_input_tokens","output_tokens","reasoning_output_tokens")}
