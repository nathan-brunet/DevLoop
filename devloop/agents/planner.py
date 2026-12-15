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
from ..project_config import ProjectComponent
from ..agent_instructions import UTF8_FILE_HANDLING_INSTRUCTIONS
from .developer import CodexRunner
@dataclass(frozen=True,slots=True)
class PlannerRun: codex_result:CodexRunResult; plan:DevelopmentPlan|None; validation_error:str|None=None
class PlannerAgent:
 def __init__(self,client:CodexRunner,*,runs_dir:Path|str|None=None)->None:self.client=client; self.runs_dir=Path(runs_dir) if runs_dir else Path(__file__).resolve().parents[2]/"runs"
 def plan(self,specification:ProjectSpecification,project:Path,*,architecture_summary:str,technical_profile:TechnicalProfile|None=PYTHON_UNITTEST_PROFILE,components:tuple[ProjectComponent,...]=(),model:str|None=None,timeout_seconds:float=300.0,reasoning_effort:str|None=None)->PlannerRun:
  component_context=_components_context(components)
  profile_context=technical_profile.agent_context() if technical_profile else "Aucun preset unique : applique exclusivement les contrats des composants ci-dessous."
  prompt=files("devloop").joinpath("prompts","planner.md").read_text(encoding="utf-8").format(specification=specification.original,architecture=architecture_summary,technical_profile=profile_context,components=component_context,utf8_file_handling=UTF8_FILE_HANDLING_INSTRUCTIONS)
  result=self.client.run(prompt,project,sandbox="read-only",timeout_seconds=timeout_seconds,model=model,reasoning_effort=reasoning_effort,runs_dir=self.runs_dir,output_schema=planner_schema(tuple(item.identifier for item in components)))
  if result.status is not RunStatus.SUCCEEDED:return PlannerRun(result,None)
  try:return PlannerRun(result,plan_from_json(result.structured_response))
  except ValueError as exc:return PlannerRun(result,None,str(exc))
def _components_context(components:tuple[ProjectComponent,...])->str:
 if not components: return "Projet mono-profil : applique le profil technique ci-dessus."
 rows=[]
 for item in components:
  from ..technical_profiles import TECHNICAL_PROFILES
  profile=TECHNICAL_PROFILES.resolve(item.test_preset)
  docker="local" if item.test_backend=="local" else f"Docker, image déclarée `{item.docker_image}`, mémoire={item.docker_memory or 'défaut'}, CPU={item.docker_cpus or 'défaut'}, PID={item.docker_pids_limit or 'défaut'}"
  database=(f"; base Laravel={item.laravel_database_engine}, image MySQL={item.mysql_image or 'sans objet'}" if item.laravel_database_engine else "")
  roots=", ".join(profile.protected_test_roots) or "aucune"
  rows.append(f"- id={item.identifier}; chemin relatif racine dépôt=`{item.path}`; preset={item.test_preset}; backend={docker}; dépendances composants={', '.join(item.depends_on) or 'aucune'}{database}; preuve={profile.evidence_kind}; racines de tests protégées (relatives à la racine du composant)={roots}. {profile.agent_context()}")
 return "Projet multi-composants :\n"+"\n".join(rows)+"\nChaque tâche doit déclarer scope_kind et component_ids; n'invente pas de commande ni d'autorisation. Distingue une tâche mono-composant, une tâche qui relie plusieurs composants et une tâche project transversale. Les depends_on TOML sont logiques; les dépendances de tâches sont concrètes. Une compilation frontend ne prouve pas une intégration API; ne force pas artificiellement tout le backend avant une structure frontend indépendante. Une tâche project ne doit jamais dissimuler une modification applicative d'un composant."
def planner_schema(component_ids:tuple[str,...]=())->dict[str,JsonValue]:
 schema=json.loads(files("devloop").joinpath("schemas","planner.json").read_text(encoding="utf-8"))
 if component_ids:
  task=schema["properties"]["tasks"]["items"]
  task["required"].extend(["scope_kind","component_ids"])
  task["properties"]["scope_kind"]={"type":"string","enum":["components","project"]}
  task["properties"]["component_ids"]={"type":"array","items":{"type":"string","enum":list(component_ids)},"uniqueItems":True}
 return schema
