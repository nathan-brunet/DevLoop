"""Deterministically turn a validated plan into V0.2-compatible Markdown tasks."""
from __future__ import annotations
import hashlib,json,os,re,shutil,uuid
from dataclasses import dataclass
from pathlib import Path
from .planning import PLAN_FORMAT_VERSION,DevelopmentPlan,PlanStore,_digest,plan_from_json,validate_plan
from .tasks import load_task
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES, TechnicalProfile

TASK_MANIFEST_VERSION=1
_SAFE_ID=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
@dataclass(frozen=True,slots=True)
class GeneratedTaskSet:
 plan_id:str; task_order:tuple[str,...]; manifest:Path; task_paths:tuple[Path,...]; test_preset:str
class TaskGenerator:
 def __init__(self,*,plans_dir:Path|str|None=None)->None:self.store=PlanStore(plans_dir)
 def generate(self,plan_id:str)->GeneratedTaskSet:
  paths=self.store.open(plan_id); config=_json(paths.config); plan_value=_json(paths.plan)
  preset=str(config.get("test_preset",PYTHON_UNITTEST_PROFILE.identifier)); technical_profile=TECHNICAL_PROFILES.resolve(preset)
  if paths.specification.read_text(encoding="utf-8") is None: raise ValueError("missing specification")
  if _digest(paths.specification.read_text(encoding="utf-8"))!=config.get("specification_fingerprint"): raise ValueError("plan specification integrity check failed")
  plan=plan_from_json(plan_value); validation=validate_plan(plan)
  if validation.status != "valid": raise ValueError(f"plan is not valid: {validation.status}")
  if config.get("format_version")!=PLAN_FORMAT_VERSION or config.get("plan_id")!=plan_id: raise ValueError("plan metadata is incoherent")
  for task in plan.tasks:
   if not _SAFE_ID.fullmatch(task.id): raise ValueError(f"unsafe task identifier: {task.id}")
  root=paths.directory.resolve(); destination=root/"tasks"; manifest=destination/"manifest.json"; source_hash=_hash_json(plan_value)
  if destination.exists(): return self._existing(plan_id,destination,source_hash,validation.task_order,preset)
  temporary=root/f".tasks-{uuid.uuid4().hex}"
  try:
   temporary.mkdir(); documents=[]
   by_id={task.id:task for task in plan.tasks}
   for task_id in validation.task_order:
    task=by_id[task_id]; target=temporary/f"{task.id}.md"; text=_markdown(plan,task,technical_profile)
    target.write_text(text,encoding="utf-8"); loaded=load_task(target)
    if loaded.identifier!=task.id or loaded.acceptance_criteria!=task.acceptance_criteria: raise ValueError("generated task is incompatible with DevelopmentTask")
    documents.append({"id":task.id,"dependencies":list(task.dependencies),"path":target.name,"sha256":_digest(text)})
   (temporary/"manifest.json").write_text(json.dumps({"format_version":TASK_MANIFEST_VERSION,"plan_id":plan_id,"plan_sha256":source_hash,"test_preset":preset,"task_order":list(validation.task_order),"tasks":documents},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
   os.replace(temporary,destination)
  except Exception:
   if temporary.exists(): shutil.rmtree(temporary)
   raise
  return self._existing(plan_id,destination,source_hash,validation.task_order,preset)
 def _existing(self,plan_id:str,destination:Path,source_hash:str,order:tuple[str,...],preset:str)->GeneratedTaskSet:
  manifest=destination/"manifest.json"
  if not manifest.is_file(): raise ValueError("existing generated tasks lack a manifest")
  value=_json(manifest)
  if value.get("format_version")!=TASK_MANIFEST_VERSION or value.get("plan_id")!=plan_id or value.get("plan_sha256")!=source_hash or value.get("test_preset",PYTHON_UNITTEST_PROFILE.identifier)!=preset or tuple(value.get("task_order",()))!=order: raise ValueError("existing generated tasks are incoherent with the plan")
  rows=value.get("tasks")
  if not isinstance(rows,list): raise ValueError("invalid task manifest")
  result=[]
  for row in rows:
   if not isinstance(row,dict) or not isinstance(row.get("path"),str) or Path(row["path"]).name!=row["path"]: raise ValueError("unsafe manifest task path")
   file=destination/row["path"]
   if not file.is_file() or _digest(file.read_text(encoding="utf-8"))!=row.get("sha256"): raise ValueError("generated task document was modified")
   result.append(file)
  return GeneratedTaskSet(plan_id,order,manifest,tuple(result),preset)
def _markdown(plan:DevelopmentPlan,task:object,technical_profile:TechnicalProfile)->str:
 # ``task`` is kept local to avoid another public mutable representation.
 t=task
 requirements={r.id:r.text for r in plan.requirements}
 def bullets(values:tuple[str,...]|list[str])->str:return "\n".join(f"- {x}" for x in values) or "- Aucun."
 return f"# {t.title}\n\nIdentifiant: {t.id}\n\n## Contexte du projet\n\n{plan.summary}\n\n## Description\n\n{t.description}\n\nObjectif : {t.objective}\n\n## Périmètre\n\n{bullets(t.scope)}\n\n## Exigences couvertes\n\n{bullets(tuple(f'{key}: {requirements[key]}' for key in t.requirement_ids))}\n\n## Dépendances\n\n{bullets(t.dependencies)}\n\n## Décisions architecturales\n\n{bullets(plan.decisions)}\n\n## Hypothèses\n\n{bullets(plan.assumptions)}\n\n## Critères d'acceptation\n\n{bullets(t.acceptance_criteria)}\n\n## Contraintes\n\n{bullets(tuple(dict.fromkeys((*plan.technologies,*t.constraints))))}\n\n## Profil technique de validation\n\n{technical_profile.agent_context()}\n\n## Stratégie de validation\n\n{t.test_strategy}\n"
def _json(path:Path)->dict:
 try:
  value=json.loads(path.read_text(encoding="utf-8"))
 except (OSError,json.JSONDecodeError) as exc: raise ValueError("unable to read persisted plan") from exc
 if not isinstance(value,dict): raise ValueError("persisted plan data is invalid")
 return value
def _hash_json(value:dict)->str:return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
