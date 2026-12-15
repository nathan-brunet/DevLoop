"""Strict, local TOML project profiles (no executable configuration)."""
from __future__ import annotations
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .technical_profiles import TECHNICAL_PROFILES

_KEYS={"project","task","mode","workspace","checkpoint","test_preset","test_backend","docker_image","docker_memory","docker_cpus","docker_pids_limit","laravel_database_engine","mysql_image","max_corrections","timeout","test_timeout","run_timeout","developer_model","reviewer_model","developer_effort","reviewer_effort","max_agent_calls","max_input_tokens","max_output_tokens","verbose"}

@dataclass(frozen=True, slots=True)
class ProjectProfile:
 name:str; project:Path; task:Path; values:dict[str,object]; source:Path

def default_path()->Path: return Path(__file__).resolve().parents[1]/"devloop.toml"

def load_profiles(path:Path|str|None=None)->dict[str,ProjectProfile]:
 source=Path(path) if path else default_path()
 try:
  data=tomllib.loads(source.read_text(encoding="utf-8"))
 except FileNotFoundError as exc: raise ValueError(f"project configuration not found: {source}") from exc
 except (OSError,tomllib.TOMLDecodeError) as exc: raise ValueError(f"invalid project configuration: {exc}") from exc
 profiles=data.get("projects")
 if not isinstance(profiles,dict) or set(data)!={"projects"}: raise ValueError("configuration must contain only [projects.<name>] tables")
 result={}
 for name, raw in profiles.items():
  if not isinstance(name,str) or not isinstance(raw,dict): raise ValueError("invalid project profile")
  unknown=set(raw)-_KEYS
  if unknown: raise ValueError(f"unknown profile options for {name}: {', '.join(sorted(unknown))}")
  if not isinstance(raw.get("project"),str) or not isinstance(raw.get("task"),str): raise ValueError(f"profile {name} requires project and task")
  values=dict(raw); project=(source.parent/raw["project"]).resolve(); task=(project/raw["task"]).resolve()
  _validate(name,values); result[name]=ProjectProfile(name,project,task,values,source.resolve())
 return result

def profile(name:str,path:Path|str|None=None)->ProjectProfile:
 try:return load_profiles(path)[name]
 except KeyError as exc: raise ValueError(f"unknown project profile: {name}") from exc

def _validate(name:str,v:dict[str,object])->None:
 for key in ("mode",):
  if key in v and v[key] not in {"develop","repair"}: raise ValueError(f"invalid {key} for {name}")
 if "workspace" in v and v["workspace"] not in {"direct","worktree"}: raise ValueError(f"invalid workspace for {name}")
 preset=str(v.get("test_preset", "python-unittest"))
 try: technical=TECHNICAL_PROFILES.resolve(preset)
 except ValueError as exc: raise ValueError(str(exc)) from exc
 if "test_backend" in v and v["test_backend"] not in {"local","docker"}: raise ValueError(f"invalid test_backend for {name}")
 if "test_backend" in v and v["test_backend"] not in technical.backends: raise ValueError(f"invalid test_backend for {name}")
 if "laravel_database_engine" in v and v["laravel_database_engine"] not in {"sqlite","mysql"}: raise ValueError(f"invalid laravel_database_engine for {name}")
 if v.get("laravel_database_engine")=="mysql" and not isinstance(v.get("mysql_image"),str): raise ValueError(f"mysql_image is required for {name}")
 for key in ("docker_image","docker_memory","docker_cpus","mysql_image"):
  if key in v and (not isinstance(v[key],str) or not v[key]): raise ValueError(f"{key} must be a non-empty string for {name}")
 if "docker_pids_limit" in v and (not isinstance(v["docker_pids_limit"],int) or isinstance(v["docker_pids_limit"],bool) or v["docker_pids_limit"]<=0): raise ValueError(f"docker_pids_limit must be positive integer for {name}")
 for key in ("checkpoint","verbose"):
  if key in v and not isinstance(v[key],bool): raise ValueError(f"{key} must be boolean for {name}")
 for key in ("max_corrections","max_agent_calls","max_input_tokens","max_output_tokens"):
  if key in v and (not isinstance(v[key],int) or isinstance(v[key],bool) or v[key]<0): raise ValueError(f"{key} must be non-negative integer for {name}")
 for key in ("timeout","test_timeout","run_timeout"):
  if key in v and (not isinstance(v[key],(int,float)) or isinstance(v[key],bool) or v[key]<=0): raise ValueError(f"{key} must be positive for {name}")
 for key in ("developer_model","reviewer_model","developer_effort","reviewer_effort"):
  if key in v and not isinstance(v[key],str): raise ValueError(f"{key} must be a string for {name}")
