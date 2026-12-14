"""Persistent, deterministic validation for non-executable project plans."""
from __future__ import annotations
import hashlib, json, subprocess, uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from .tasks import _items
from .test_runner import project_fingerprint
from .targets import validate_git_target_project

PLAN_FORMAT_VERSION=1

@dataclass(frozen=True,slots=True)
class ProjectSpecification:
 path:Path; original:str; fingerprint:str; description:str; objectives:tuple[str,...]; features:tuple[str,...]
 constraints:tuple[str,...]; security_requirements:tuple[str,...]; success_criteria:tuple[str,...]

@dataclass(frozen=True,slots=True)
class PlanRequirement:
 id:str; text:str; source:str
@dataclass(frozen=True,slots=True)
class PlanTask:
 id:str; title:str; description:str; objective:str; scope:tuple[str,...]; requirement_ids:tuple[str,...]
 dependencies:tuple[str,...]; acceptance_criteria:tuple[str,...]; constraints:tuple[str,...]; test_strategy:str
@dataclass(frozen=True,slots=True)
class DevelopmentPlan:
 project_name:str; summary:str; objectives:tuple[str,...]; architecture:str; technologies:tuple[str,...]
 decisions:tuple[str,...]; requirements:tuple[PlanRequirement,...]; assumptions:tuple[str,...]; blocking_questions:tuple[str,...]
 risks:tuple[str,...]; validation_strategy:str; tasks:tuple[PlanTask,...]
class PlanStatus(StrEnum): VALID="valid"; INVALID="invalid"; BLOCKED="blocked"; ERROR="error"
@dataclass(frozen=True,slots=True)
class PlanValidation:
 status:PlanStatus; errors:tuple[str,...]; task_order:tuple[str,...]; uncovered_requirements:tuple[str,...]

def load_specification(path:Path|str)->ProjectSpecification:
 p=Path(path).resolve()
 if not p.is_file(): raise ValueError("project specification is not a file")
 original=p.read_text(encoding="utf-8"); sections=_sections(original)
 return ProjectSpecification(p,original,_digest(original),sections.get("description",original.strip()),
  _items(sections.get("objectifs",sections.get("objectives","")).splitlines()),_items(sections.get("fonctionnalités",sections.get("features","")).splitlines()),
  _items(sections.get("contraintes techniques",sections.get("technical constraints","")).splitlines()),
  _items(sections.get("exigences de sécurité",sections.get("security requirements","")).splitlines()),
  _items(sections.get("critères de réussite globaux",sections.get("global success criteria","")).splitlines()))
def _sections(text:str)->dict[str,str]:
 out:dict[str,list[str]]={}; key="description"
 for line in text.splitlines():
  if line.startswith("#"):
   key=line.lstrip("#").strip().lower(); out.setdefault(key,[])
  else: out.setdefault(key,[]).append(line)
 return {k:"\n".join(v).strip() for k,v in out.items()}
def _digest(text:str)->str:return hashlib.sha256(text.encode()).hexdigest()
def git_head(project:Path)->str:
 c=subprocess.run(["git","-C",str(project),"rev-parse","HEAD"],text=True,encoding="utf-8",errors="replace",capture_output=True,check=False)
 if c.returncode: raise ValueError("unable to read target HEAD")
 return c.stdout.strip()

def plan_from_json(value:object)->DevelopmentPlan:
 if not isinstance(value,dict): raise ValueError("planner returned no plan object")
 def strings(name:str)->tuple[str,...]:
  v=value.get(name,[])
  if not isinstance(v,list) or not all(isinstance(x,str) and x.strip() for x in v): raise ValueError(f"invalid {name}")
  return tuple(v)
 reqs=value.get("requirements",[]); tasks=value.get("tasks",[])
 if not isinstance(reqs,list) or not isinstance(tasks,list): raise ValueError("invalid requirements or tasks")
 requirements=tuple(PlanRequirement(_text(x,"id"),_text(x,"text"),_text(x,"source")) for x in reqs if isinstance(x,dict))
 if len(requirements)!=len(reqs): raise ValueError("invalid requirement")
 result=[]
 for x in tasks:
  if not isinstance(x,dict): raise ValueError("invalid task")
  def field(n:str)->tuple[str,...]:
   v=x.get(n,[])
   if not isinstance(v,list) or not all(isinstance(i,str) and i.strip() for i in v): raise ValueError(f"invalid task {n}")
   return tuple(v)
  result.append(PlanTask(_text(x,"id"),_text(x,"title"),_text(x,"description"),_text(x,"objective"),field("scope"),field("requirement_ids"),field("dependencies"),field("acceptance_criteria"),field("constraints"),_text(x,"test_strategy")))
 return DevelopmentPlan(_text(value,"project_name"),_text(value,"summary"),strings("objectives"),_text(value,"architecture"),strings("technologies"),strings("decisions"),requirements,strings("assumptions"),strings("blocking_questions"),strings("risks"),_text(value,"validation_strategy"),tuple(result))
def _text(v:dict[str,object],name:str)->str:
 x=v.get(name)
 if not isinstance(x,str) or not x.strip(): raise ValueError(f"invalid {name}")
 return x
def validate_plan(plan:DevelopmentPlan)->PlanValidation:
 errors:list[str]=[]; req_ids=[r.id for r in plan.requirements]; task_ids=[t.id for t in plan.tasks]
 if len(req_ids)!=len(set(req_ids)): errors.append("duplicate requirement identifier")
 if len(task_ids)!=len(set(task_ids)): errors.append("duplicate task identifier")
 known_req=set(req_ids); known_task=set(task_ids)
 for task in plan.tasks:
  if not task.acceptance_criteria: errors.append(f"task {task.id} lacks acceptance criteria")
  for ref in task.requirement_ids:
   if ref not in known_req: errors.append(f"task {task.id} references unknown requirement {ref}")
  for dep in task.dependencies:
   if dep not in known_task: errors.append(f"task {task.id} depends on unknown task {dep}")
   if dep==task.id: errors.append(f"task {task.id} depends on itself")
 covered={r for t in plan.tasks for r in t.requirement_ids}; uncovered=tuple(sorted(set(req_ids)-covered))
 if uncovered: errors.append("mandatory requirements are not covered")
 order=_topological(plan.tasks,errors)
 if plan.blocking_questions: return PlanValidation(PlanStatus.BLOCKED,tuple(errors),order,uncovered)
 return PlanValidation(PlanStatus.INVALID if errors else PlanStatus.VALID,tuple(errors),order,uncovered)
def _topological(tasks:tuple[PlanTask,...],errors:list[str])->tuple[str,...]:
 ids={t.id:t for t in tasks}; pending={t.id:set(t.dependencies) for t in tasks}; result=[]
 while pending:
  ready=sorted(k for k,v in pending.items() if not v)
  if not ready: errors.append("task dependency cycle"); return tuple(result)
  for key in ready:
   result.append(key); del pending[key]
  done=set(ready)
  for deps in pending.values(): deps.difference_update(done)
 return tuple(result)
def plan_json(plan:DevelopmentPlan)->dict[str,Any]: return asdict(plan)
def validation_json(validation:PlanValidation)->dict[str,Any]: return {"status":validation.status,"errors":list(validation.errors),"task_order":list(validation.task_order),"uncovered_requirements":list(validation.uncovered_requirements)}

@dataclass(frozen=True,slots=True)
class PlanPaths: directory:Path; specification:Path; config:Path; plan:Path; validation:Path; report:Path
class PlanStore:
 def __init__(self,root:Path|str|None=None)->None:self.root=Path(root) if root else Path(__file__).resolve().parents[1]/"plans"
 def create(self,spec:ProjectSpecification,project:Path,head:str,fingerprint:str,config:dict[str,Any])->PlanPaths:
  ident=f"plan-{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"; d=self.root.resolve()/ident; d.mkdir(parents=True)
  paths=PlanPaths(d,d/"specification.md",d/"config.json",d/"plan.json",d/"validation.json",d/"report.json")
  paths.specification.write_text(spec.original,encoding="utf-8"); self.write(paths.config,{**config,"plan_id":ident,"format_version":PLAN_FORMAT_VERSION,"project":str(project),"head":head,"project_fingerprint":fingerprint,"specification_fingerprint":spec.fingerprint,"specification_source":str(spec.path)}); return paths
 def write(self,path:Path,value:dict[str,Any])->None:path.write_text(json.dumps(value,ensure_ascii=False,indent=2,default=str)+"\n",encoding="utf-8")
 def open(self,ident:str)->PlanPaths:
  if not ident.startswith("plan-") or Path(ident).name!=ident: raise ValueError("invalid plan identifier")
  d=self.root.resolve()/ident; paths=PlanPaths(d,d/"specification.md",d/"config.json",d/"plan.json",d/"validation.json",d/"report.json")
  if not paths.config.is_file(): raise ValueError("plan does not exist")
  return paths
 def list(self)->tuple[str,...]: return tuple(sorted((p.name for p in self.root.glob("plan-*") if p.is_dir()),reverse=True)) if self.root.is_dir() else ()
 def summary(self,ident:str)->dict[str,object]:
  paths=self.open(ident); config=json.loads(paths.config.read_text(encoding="utf-8")); report=json.loads(paths.report.read_text(encoding="utf-8")) if paths.report.is_file() else {}
  plan=json.loads(paths.plan.read_text(encoding="utf-8")) if paths.plan.is_file() else {}
  return {"plan_id":ident,"project_name":plan.get("project_name"),"status":report.get("status"),"task_count":len(plan.get("tasks",[])) if isinstance(plan.get("tasks"),list) else None,"project":config.get("project"),"test_preset":config.get("test_preset","python-unittest")}
