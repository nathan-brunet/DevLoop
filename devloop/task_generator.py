"""Deterministically turn a validated plan into V0.2-compatible Markdown tasks."""
from __future__ import annotations
import hashlib,json,os,re,shutil,uuid
from dataclasses import dataclass
from pathlib import Path
from .planning import DevelopmentPlan,PlanStore,_digest,load_persisted_plan_metadata,plan_from_json,validate_plan
from .tasks import load_task
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES, TechnicalProfile

TASK_MANIFEST_VERSION=2
_SAFE_ID=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
@dataclass(frozen=True,slots=True)
class GeneratedTaskSet:
 plan_id:str; task_order:tuple[str,...]; manifest:Path; task_paths:tuple[Path,...]; test_preset:str
class TaskGenerator:
 def __init__(self,*,plans_dir:Path|str|None=None)->None:self.store=PlanStore(plans_dir)
 def generate(self,plan_id:str)->GeneratedTaskSet:
  paths=self.store.open(plan_id); config=_json(paths.config); plan_value=_json(paths.plan)
  metadata=load_persisted_plan_metadata(paths,plan_id); multi=metadata.multi_component; components=metadata.components
  preset=metadata.test_preset if not multi else "multi-component"
  if preset is None: raise ValueError("plan metadata is incoherent")
  technical_profile=TECHNICAL_PROFILES.resolve(preset) if not multi else PYTHON_UNITTEST_PROFILE
  plan=plan_from_json(plan_value); validation=validate_plan(plan,component_ids=tuple(item.identifier for item in components),require_component_attributions=multi)
  if validation.status != "valid": raise ValueError(f"plan is not valid: {validation.status}")
  for task in plan.tasks:
   if not _SAFE_ID.fullmatch(task.id): raise ValueError(f"unsafe task identifier: {task.id}")
  root=paths.directory.resolve(); destination=root/"tasks"; manifest=destination/"manifest.json"; source_hash=_hash_json(plan_value)
  attributions={task.id:(task.scope_kind,task.component_ids) for task in plan.tasks}
  expected_documents=self._expected_documents(plan,validation.task_order,technical_profile,components,multi)
  if destination.exists(): return self._existing(plan_id,destination,source_hash,validation.task_order,preset,metadata,expected_documents)
  temporary=root/f".tasks-{uuid.uuid4().hex}"
  try:
   temporary.mkdir(); documents=[]
   by_id={task.id:task for task in plan.tasks}
   for task_id in validation.task_order:
    task=by_id[task_id]; target=temporary/f"{task.id}.md"; text=expected_documents[task.id]["text"]
    target.write_text(text,encoding="utf-8"); loaded=load_task(target)
    if loaded.identifier!=task.id or loaded.acceptance_criteria!=task.acceptance_criteria: raise ValueError("generated task is incompatible with DevelopmentTask")
    row={"id":task.id,"dependencies":list(task.dependencies),"path":target.name,"sha256":_digest(text)}
    if multi: row.update({"scope_kind":task.scope_kind,"component_ids":list(task.component_ids)})
    documents.append(row)
   manifest_value={"format_version":TASK_MANIFEST_VERSION if multi else 1,"plan_id":plan_id,"plan_sha256":source_hash,"test_preset":preset,"task_order":list(validation.task_order),"tasks":documents}
   if multi: manifest_value.update({"multi_component":True,"components_fingerprint":metadata.config["components_fingerprint"]})
   (temporary/"manifest.json").write_text(json.dumps(manifest_value,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
   os.replace(temporary,destination)
  except Exception:
   if temporary.exists(): shutil.rmtree(temporary)
   raise
  return self._existing(plan_id,destination,source_hash,validation.task_order,preset,metadata,expected_documents)
 def _expected_documents(self,plan:DevelopmentPlan,order:tuple[str,...],technical_profile:TechnicalProfile,components:tuple,multi:bool)->dict[str,dict[str,object]]:
  by_id={task.id:task for task in plan.tasks}; component_map={item.identifier:item for item in components}; out={}
  for task_id in order:
   task=by_id[task_id]; text=_markdown(plan,task,None if multi else technical_profile,component_map) if multi else _markdown_v1(plan,task,technical_profile)
   row={"id":task.id,"dependencies":list(task.dependencies),"path":f"{task.id}.md","sha256":_digest(text),"text":text}
   if multi: row.update({"scope_kind":task.scope_kind,"component_ids":list(task.component_ids)})
   out[task_id]=row
  return out
 def _existing(self,plan_id:str,destination:Path,source_hash:str,order:tuple[str,...],preset:str,metadata:object,expected_documents:dict[str,dict[str,object]])->GeneratedTaskSet:
  manifest=destination/"manifest.json"
  if not manifest.is_file(): raise ValueError("existing generated tasks lack a manifest")
  value=_json(manifest)
  multi=getattr(metadata,"multi_component"); expected_manifest_version=TASK_MANIFEST_VERSION if multi else 1
  raw_order=value.get("task_order")
  if not isinstance(raw_order,list) or not all(isinstance(item,str) for item in raw_order): raise ValueError("existing generated task order is invalid")
  if value.get("format_version")!=expected_manifest_version or value.get("plan_id")!=plan_id or value.get("plan_sha256")!=source_hash or value.get("test_preset",PYTHON_UNITTEST_PROFILE.identifier)!=preset or tuple(raw_order)!=order: raise ValueError("existing generated tasks are incoherent with the plan")
  if multi and (value.get("multi_component") is not True or value.get("components_fingerprint")!=getattr(metadata,"config")["components_fingerprint"]): raise ValueError("existing multi-component task manifest is incoherent")
  rows=value.get("tasks")
  if not isinstance(rows,list): raise ValueError("invalid task manifest")
  if len(rows)!=len(order): raise ValueError("existing generated tasks are incoherent with the plan")
  if not multi:
   result=[]
   for row in rows:
    if not isinstance(row,dict) or not isinstance(row.get("path"),str) or Path(row["path"]).name!=row["path"]: raise ValueError("unsafe manifest task path")
    file=destination/row["path"]
    if not file.is_file() or not isinstance(row.get("sha256"),str) or _digest(file.read_text(encoding="utf-8"))!=row["sha256"]: raise ValueError("generated task document was modified")
    result.append(file)
   return GeneratedTaskSet(plan_id,order,manifest,tuple(result),preset)
  result=[]; seen:set[str]=set()
  for task_id in order:
   row=rows[len(result)]; expected=expected_documents[task_id]
   if not isinstance(row,dict) or row.get("id")!=task_id or task_id in seen: raise ValueError("existing generated tasks are incoherent with the plan")
   seen.add(task_id)
   for key in ("dependencies","path","sha256"):
    if row.get(key)!=expected[key]: raise ValueError("existing generated tasks are incoherent with the plan")
   if multi and (row.get("scope_kind")!=expected["scope_kind"] or row.get("component_ids")!=expected["component_ids"]): raise ValueError("multi-component task attribution is incoherent")
   path=row["path"]
   if not isinstance(path,str) or Path(path).name!=path or path.casefold()!=expected["path"].casefold(): raise ValueError("unsafe manifest task path")
   file=destination/path
   if not file.is_file() or _digest(file.read_text(encoding="utf-8"))!=expected["sha256"]: raise ValueError("generated task document was modified")
   result.append(file)
  return GeneratedTaskSet(plan_id,order,manifest,tuple(result),preset)
def _markdown(plan:DevelopmentPlan,task:object,technical_profile:TechnicalProfile|None,components:dict[str,object])->str:
 # ``task`` is kept local to avoid another public mutable representation.
 t=task
 requirements={r.id:r.text for r in plan.requirements}
 def bullets(values:tuple[str,...]|list[str])->str:return "\n".join(f"- {x}" for x in values) or "- Aucun."
 component_rows=[]
 if t.scope_kind=="project": component_rows.append("- Tâche transversale au projet : aucun preset implicite.")
 for identifier in t.component_ids:
  component=components[identifier]; profile=TECHNICAL_PROFILES.resolve(component.test_preset)
  backend="local" if component.test_backend=="local" else f"Docker `{component.docker_image}`"
  database=(f" ; moteur DB={component.laravel_database_engine}, image MySQL={component.mysql_image or 'sans objet'}" if component.laravel_database_engine else "")
  roots=", ".join(profile.protected_test_roots) or "aucune"
  component_rows.append(f"- {identifier} : chemin relatif racine dépôt `{component.path}` ; preset={component.test_preset} ; backend={backend}{database} ; dépendances={', '.join(component.depends_on) or 'aucune'} ; preuve={profile.evidence_kind} ; racines protégées relatives au composant={roots}. {profile.agent_context()}")
 profile_context=technical_profile.agent_context() if technical_profile else "Aucun preset unique : applique uniquement les contrats des composants déclarés ci-dessus."
 return f"# {t.title}\n\nIdentifiant: {t.id}\n\n## Contexte du projet\n\n{plan.summary}\n\n## Description\n\n{t.description}\n\nObjectif : {t.objective}\n\n## Périmètre structuré\n\nType : {t.scope_kind or 'mono-profil historique'}\n\n{bullets(tuple(component_rows))}\n\n## Périmètre\n\n{bullets(t.scope)}\n\n## Exigences couvertes\n\n{bullets(tuple(f'{key}: {requirements[key]}' for key in t.requirement_ids))}\n\n## Dépendances\n\n{bullets(t.dependencies)}\n\n## Décisions architecturales\n\n{bullets(plan.decisions)}\n\n## Hypothèses\n\n{bullets(plan.assumptions)}\n\n## Critères d'acceptation\n\n{bullets(t.acceptance_criteria)}\n\n## Contraintes\n\n{bullets(tuple(dict.fromkeys((*plan.technologies,*t.constraints))))}\n\n## Profil technique de validation\n\n{profile_context}\n\n## Stratégie de validation\n\n{t.test_strategy}\n"

def _markdown_v1(plan:DevelopmentPlan,task:object,technical_profile:TechnicalProfile)->str:
 """Byte-for-byte layout retained for documents generated before 4.5.2."""
 t=task; requirements={r.id:r.text for r in plan.requirements}
 def bullets(values:tuple[str,...]|list[str])->str:return "\n".join(f"- {x}" for x in values) or "- Aucun."
 return f"# {t.title}\n\nIdentifiant: {t.id}\n\n## Contexte du projet\n\n{plan.summary}\n\n## Description\n\n{t.description}\n\nObjectif : {t.objective}\n\n## Périmètre\n\n{bullets(t.scope)}\n\n## Exigences couvertes\n\n{bullets(tuple(f'{key}: {requirements[key]}' for key in t.requirement_ids))}\n\n## Dépendances\n\n{bullets(t.dependencies)}\n\n## Décisions architecturales\n\n{bullets(plan.decisions)}\n\n## Hypothèses\n\n{bullets(plan.assumptions)}\n\n## Critères d'acceptation\n\n{bullets(t.acceptance_criteria)}\n\n## Contraintes\n\n{bullets(tuple(dict.fromkeys((*plan.technologies,*t.constraints))))}\n\n## Profil technique de validation\n\n{technical_profile.agent_context()}\n\n## Stratégie de validation\n\n{t.test_strategy}\n"

def _json(path:Path)->dict:
 try:
  value=json.loads(path.read_text(encoding="utf-8"))
 except (OSError,json.JSONDecodeError) as exc: raise ValueError("unable to read persisted plan") from exc
 if not isinstance(value,dict): raise ValueError("persisted plan data is invalid")
 return value
def _hash_json(value:dict)->str:return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
