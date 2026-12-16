"""Independent semantic review after deterministic project validation."""
from __future__ import annotations
import hashlib, json, os, re
from dataclasses import asdict, dataclass
from pathlib import Path
from .agents.global_reviewer import GlobalReviewerAgent, validate_historical_reassessment
from .orchestrator import ProjectLock
from .orchestrator import _scope_tree
from .project_orchestrator import _child_protected_artifacts, _load_json, _sha256
from .project_state import ProjectStateStore
from .project_validation import ProjectValidationResult, ProjectValidator
from .test_runner import evidence_has_effective_validation
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
from .planning import git_head
from .test_runner import project_fingerprint
from .project_config import components_from_json
from .multicomponent_execution import ComponentValidation, scope_from_persisted
import subprocess
from collections import Counter

@dataclass(frozen=True, slots=True)
class GlobalReviewResult:
    run_id:str; status:str; reason:str; report_path:Path

class ProjectGlobalReviewer:
    def __init__(self, agent: GlobalReviewerAgent, validator: ProjectValidator, *, project_runs_dir:Path|str|None=None, locks_dir:Path|str|None=None) -> None:
        self._agent=agent; self._validator=validator; self._runs=Path(project_runs_dir) if project_runs_dir else Path(__file__).resolve().parents[1]/"project-runs"; self._locks=Path(locks_dir) if locks_dir else Path(__file__).resolve().parents[1]/"locks"
    def review(self, run_id:str, *, allow_local_test_execution:bool=False, allow_docker_test_execution:bool=False, model:str|None=None, reasoning_effort:str|None=None, timeout_seconds:float=600.) -> GlobalReviewResult:
        directory=(self._runs/run_id).resolve()
        if directory.parent!=self._runs.resolve() or not run_id.startswith("project-"): raise ValueError("invalid project run identifier")
        saved=_load_json(directory/"config.json"); project=Path(str(saved["project_dir"])).resolve()
        with ProjectLock(self._locks,project) as lock:
            return self.review_locked(run_id,lock,allow_local_test_execution=allow_local_test_execution,allow_docker_test_execution=allow_docker_test_execution,model=model,reasoning_effort=reasoning_effort,timeout_seconds=timeout_seconds,_report_name="global-review-independent.json")

    def review_locked(self, run_id:str, lock:ProjectLock, *, allow_local_test_execution:bool=False,
                      allow_docker_test_execution:bool=False, model:str|None=None,
                      reasoning_effort:str|None=None, timeout_seconds:float=600.,
                      deterministic_validation: ProjectValidationResult | None = None,
                      _report_name: str = "global-review.json") -> GlobalReviewResult:
        """Review under an already-held Project Run lease, without reacquiring it."""
        directory=(self._runs/run_id).resolve()
        if directory.parent!=self._runs.resolve() or not run_id.startswith("project-"): raise ValueError("invalid project run identifier")
        saved=_load_json(directory/"config.json"); project=Path(str(saved["project_dir"])).resolve(); lock.require_for(project)
        state=ProjectStateStore(directory).load()
        validation=(deterministic_validation if deterministic_validation is not None else self._validator.validate_locked(
            run_id,lock,allow_local_test_execution=allow_local_test_execution,
            allow_docker_test_execution=allow_docker_test_execution,
            _report_name="global-validation-independent.json" if _report_name.endswith("-independent.json") else "global-validation.json"))
        payload={"run_id":run_id,"deterministic_validation":validation.report,"_report_name":_report_name}
        if validation.status!="succeeded":
            return self._persist(directory,run_id,"blocked",validation.reason,payload)
        if not _validation_evidence_is_coherent(validation,directory,state,project,saved):
            return self._persist(directory,run_id,"blocked","deterministic validation evidence is incoherent",payload)
        context=_load_json(directory/"context.json")
        plan_paths=self._validator._plans.open(str(saved["plan_id"]))
        plan=_load_json(plan_paths.plan)
        requirements=tuple(item["id"] for item in plan.get("requirements",[]) if isinstance(item,dict) and isinstance(item.get("id"),str))
        children=[]
        for task in state.get("completed",[]):
            entry=state.get("tasks",{}).get(task,{}) if isinstance(state.get("tasks"),dict) else {}
            if isinstance(entry,dict) and isinstance(entry.get("workflow_id"),str): children.append(_load_json(self._runs/"workflows"/entry["workflow_id"]/"report.json"))
        historical=_historical_ids(context)
        tests=validation.report.get("global_tests") if isinstance(validation.report,dict) else {}
        profile=(TECHNICAL_PROFILES.resolve(str(saved.get("test_preset",PYTHON_UNITTEST_PROFILE.identifier)))
                 if saved.get("test_preset") != "multi-component" else None)
        components=state.get("components") if isinstance(state.get("components"),list) else []
        evidence={**payload,"specification":_specification(self._validator, saved),"plan":plan,"context":context,"task_reports":children,"historical_problem_ids":historical,
                  "historical_problems":_historical_problem_provenance(context),
                  "agent_command_observations":_agent_command_observations(
                      _load_json(plan_paths.report), children, self._runs.parent / "runs"),
                  "technical_profile":({"identifier":profile.identifier,"technology":profile.technology,"evidence_kind":profile.evidence_kind,"automated_tests":profile.automated_tests,"protected_test_roots":list(profile.protected_test_roots)} if profile else None),
                  "components":components,
                  "deterministic_controls":{"verified_by":"DevLoop","validation_report_verified":True,
                  "project_run_id":run_id,"expected_head":state.get("expected_head"),"global_tests_status":tests.get("status") if isinstance(tests,dict) else None,
                  "test_project_fingerprint_verified":True,
                  "checkpoints":_checkpoint_provenance(state)}}
        before=_snapshot(directory,state,project)
        workspace_data=state.get("workspace") if isinstance(state.get("workspace"),dict) else {}
        run=self._agent.review(Path(str(workspace_data.get("directory",project))),evidence,requirements,model=model,reasoning_effort=reasoning_effort,timeout_seconds=timeout_seconds,historical_ids=tuple(historical))
        payload["agent"]={"status":str(run.codex_result.status),"duration_seconds":run.codex_result.duration_seconds,"usage":asdict(run.codex_result.usage) if run.codex_result.usage is not None else None,"logs":str(run.codex_result.paths.run_dir)}
        after=_snapshot(directory,ProjectStateStore(directory).load(),project)
        if before!=after: return self._persist(directory,run_id,"blocked","project evidence changed during global review",payload)
        if run.report is None: return self._persist(directory,run_id,"blocked",run.validation_error or "global reviewer unavailable",payload)
        reassessment=run.report.historical_reassessment
        try:
            validate_historical_reassessment(reassessment,tuple(historical))
        except ValueError:
            return self._persist(directory,run_id,"blocked","historical reassessment is incoherent",payload)
        unresolved_blocking={(item["task_id"],item["problem_id"]) for item in reassessment if isinstance(item,dict) and item.get("status")!="resolved" and _historical_blocking(context,item.get("task_id"),item.get("problem_id"))}
        if unresolved_blocking:
            return self._persist(directory,run_id,"changes_required","blocking historical problems remain open",payload)
        for item in run.report.historical_reassessment:
            if isinstance(item,dict) and item.get("status")=="resolved" and not isinstance(item.get("evidence"),str): return self._persist(directory,run_id,"blocked","historical resolution lacks explicit evidence",payload)
        verdict=run.report.verdict
        assessments = run.report.requirements
        if (Counter(item.requirement_id for item in assessments) != Counter(requirements) or
                any(item.status not in {"passed", "failed", "unverifiable"} for item in assessments)):
            return self._persist(directory,run_id,"blocked","global reviewer requirements are incoherent",payload)
        if verdict == "approved" and (any(item.status != "passed" for item in assessments) or run.report.blocking_problems):
            return self._persist(directory,run_id,"blocked","global reviewer approved an incoherent verdict",payload)
        if verdict!="blocked" and any(isinstance(item,dict) and item.get("status")!="passed" for item in run.report.omitted_requirements): verdict="changes_required"
        payload["review"]={"verdict":verdict,"summary":run.report.summary,"requirements":[asdict(x) for x in run.report.requirements],"omitted_requirements":list(run.report.omitted_requirements),"blocking_problems":list(run.report.blocking_problems),"non_blocking_problems":list(run.report.non_blocking_problems),"recommendations":list(run.report.recommendations),"historical_reassessment":list(run.report.historical_reassessment),"limitations":list(run.report.limitations)}
        return self._persist(directory,run_id,verdict,"global reviewer completed",payload)
    @staticmethod
    def _persist(directory:Path,run_id:str,status:str,reason:str,payload:dict[str,object])->GlobalReviewResult:
        report_name=payload.pop("_report_name","global-review.json")
        payload.update({"status":status,"reason":reason}); path=directory/str(report_name); tmp=path.with_suffix(".json.tmp"); tmp.write_text(json.dumps(payload,ensure_ascii=False,indent=2,default=str)+"\n",encoding="utf-8"); os.replace(tmp,path); return GlobalReviewResult(run_id,status,reason,path)

def _specification(validator:ProjectValidator,saved:dict[str,object])->str:
    paths=validator._plans.open(str(saved["plan_id"]))
    # The plan-owned copy is the artifact protected by the Project Run; an
    # original source path may legitimately have changed outside the run.
    return paths.specification.read_text(encoding="utf-8")
def _historical_ids(context:dict[str,object])->list[tuple[str,str]]:
    rows=context.get("open_problems",[])
    if not isinstance(rows,list): return []
    result=[]
    for item in rows:
        if not isinstance(item,dict) or not isinstance(item.get("task"),str) or not isinstance(item.get("problem"),dict) or not isinstance(item["problem"].get("id"),str):
            continue
        result.append((item['task'],item['problem']['id']))
    return result
def _historical_blocking(context:dict[str,object],task_id:object,problem_id:object)->bool:
    for item in context.get("open_problems",[]) if isinstance(context.get("open_problems"),list) else []:
        problem=item.get("problem") if isinstance(item,dict) else None
        if isinstance(item,dict) and item.get("task")==task_id and isinstance(problem,dict) and problem.get("id")==problem_id:
            history=problem.get("history")
            if isinstance(history,list) and history:
                latest=history[-1]
                return problem.get("status")=="open" and isinstance(latest,dict) and latest.get("blocking") is True
            return problem.get("blocking") is True or problem.get("severity")=="blocking"
    return False
def _historical_problem_provenance(context:dict[str,object])->list[dict[str,object]]:
    """Expose persisted issue severity without turning a limitation into a defect."""
    rows=[]
    for item in context.get("open_problems",[]) if isinstance(context.get("open_problems"),list) else []:
        problem=item.get("problem") if isinstance(item,dict) else None
        task_id=item.get("task") if isinstance(item,dict) else None
        problem_id=problem.get("id") if isinstance(problem,dict) else None
        if not isinstance(task_id,str) or not isinstance(problem_id,str):
            continue
        history=problem.get("history") if isinstance(problem.get("history"),list) else []
        latest=history[-1] if history and isinstance(history[-1],dict) else {}
        rows.append({"task_id":task_id,"problem_id":problem_id,"status":problem.get("status"),
                     "blocking":_historical_blocking(context,task_id,problem_id),
                     "latest_review_blocking":latest.get("blocking") if isinstance(latest.get("blocking"),bool) else None})
    return rows

_RESTRICTED_HOST_TOOL = re.compile(r"(?i)(?<![\w.-])(npm|npx|pnpm|yarn|pip(?:3)?|docker|corepack)(?:\.(?:cmd|exe|ps1))?(?![\w.-])")
_MAX_COMMAND_LOG_BYTES = 1024 * 1024
_MAX_COMMAND_LOG_LINES = 4096
_MAX_COMMAND_LOG_LINE_BYTES = 64 * 1024
_MAX_COMMAND_LOGS = 32
_MAX_COMMAND_LOG_ISSUES = 32

def _agent_command_observations(plan_report:dict[str,object], children:list[dict[str,object]], runs_dir:Path)->dict[str,object]:
    """Summarise known Codex command events without exposing their raw contents.

    Paths come solely from persisted DevLoop reports and must resolve below the
    configured runs directory. Missing or malformed logs make the scope
    incomplete; an empty restricted-tool list never becomes a proof of absence.
    """
    candidates=[]
    planner_log=plan_report.get("planner_logs") if isinstance(plan_report,dict) else None
    if isinstance(planner_log,str): candidates.append(planner_log)
    for child in children:
        steps=child.get("steps") if isinstance(child,dict) else None
        for step in steps if isinstance(steps,list) else []:
            if not isinstance(step,dict) or step.get("stage") not in {"implementation","correction","review"}:
                continue
            logs=step.get("logs")
            if isinstance(logs,str): candidates.append(logs)
    root=runs_dir.resolve(); paths=[]; issues=[]
    for raw in candidates:
        path,reason=_safe_command_log_directory(raw,root)
        if reason is not None:
            _append_command_log_issue(issues,Path(raw).name if raw else "unknown",reason)
        elif path not in paths:
            if len(paths)>=_MAX_COMMAND_LOGS:
                _append_command_log_issue(issues,path.name,"trop_de_journaux")
            else:
                paths.append(path)
    read=0; commands=0; restricted=set()
    for path in paths:
        events=path/"events.jsonl"
        if _unsafe_path(events):
            _append_command_log_issue(issues,path.name,"lien_ou_point_de_reanalyse")
            continue
        if not events.is_file():
            _append_command_log_issue(issues,path.name,"events_manquant")
            continue
        count,tools,log_issues=_read_command_events(events)
        read+=1; commands+=count; restricted.update(tools)
        for reason in log_issues:
            _append_command_log_issue(issues,path.name,reason)
    return {"source":"persisted DevLoop Codex event logs","logs_referenced":len(candidates),"logs_read":read,
            "complete":not issues and read==len(candidates)==len(paths),"agent_run_ids":[path.name for path in paths][:16],
            "command_events_observed":commands,"restricted_host_tool_commands_observed":sorted(restricted),
            "log_issues":issues,
            "limitation":"Les journaux disponibles décrivent seulement les commandes observées ; leur absence ne constitue pas une garantie technique absolue."}

def _safe_command_log_directory(raw:str, root:Path)->tuple[Path|None,str|None]:
    try:
        candidate=Path(raw)
        if not candidate.is_absolute(): return None,"chemin_non_absolu"
        lexical=candidate.absolute(); relative=lexical.relative_to(root)
    except (OSError,ValueError):
        return None,"chemin_hors_repertoire_autorise"
    current=root
    for part in relative.parts:
        current=current/part
        if _unsafe_path(current): return None,"lien_ou_point_de_reanalyse"
    if not lexical.is_dir(): return None,"journal_manquant"
    try:
        if lexical.resolve().parent!=root: return None,"chemin_hors_repertoire_autorise"
    except OSError:
        return None,"journal_illisible"
    return lexical,None

def _unsafe_path(path:Path)->bool:
    try:
        details=os.lstat(path)
    except OSError:
        return False
    return path.is_symlink() or bool(getattr(details,"st_file_attributes",0)&0x400)

def _read_command_events(events:Path)->tuple[int,set[str],list[str]]:
    """Read a bounded UTF-8 JSONL event stream without retaining raw commands."""
    commands=0; tools=set(); issues=[]; seen=set(); consumed=0; lines=0
    try:
        with events.open("rb") as handle:
            while lines<_MAX_COMMAND_LOG_LINES and consumed<_MAX_COMMAND_LOG_BYTES:
                limit=min(_MAX_COMMAND_LOG_LINE_BYTES+1,_MAX_COMMAND_LOG_BYTES-consumed)
                raw=handle.readline(limit)
                if not raw: break
                consumed+=len(raw); lines+=1
                if len(raw)>_MAX_COMMAND_LOG_LINE_BYTES:
                    issues.append("ligne_trop_longue"); break
                try: event=json.loads(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    issues.append("journal_utf8_illisible"); continue
                except json.JSONDecodeError:
                    issues.append("evenement_json_malforme"); continue
                item=event.get("item") if isinstance(event,dict) else None
                if not isinstance(item,dict) or event.get("type")!="item.completed" or item.get("type")!="command_execution": continue
                identity=item.get("id"); command=item.get("command")
                if not isinstance(identity,str) or not isinstance(command,str):
                    issues.append("evenement_commande_malforme"); continue
                if identity in seen: continue
                seen.add(identity); commands+=1
                tools.update(match.group(1).lower() for match in _RESTRICTED_HOST_TOOL.finditer(command))
            if (lines>=_MAX_COMMAND_LOG_LINES or consumed>=_MAX_COMMAND_LOG_BYTES) and handle.read(1):
                issues.append("journal_tronque")
    except OSError:
        issues.append("journal_illisible")
    return commands,tools,issues

def _append_command_log_issue(issues:list[dict[str,str]], run_id:str, reason:str)->None:
    if len(issues)<_MAX_COMMAND_LOG_ISSUES:
        issues.append({"run_id":run_id,"reason":reason})
def _checkpoint_provenance(state:dict[str,object])->list[dict[str,object]]:
    """Expose only checkpoint facts verified by the deterministic validator.

    A checkpoint is created by DevLoop after independent tests and task review;
    it is not an action attributed to either Codex agent. This deliberately says
    nothing about other Git operations an agent might have attempted.
    """
    completed=state.get("completed")
    tasks=state.get("tasks")
    workspace=state.get("workspace")
    if not isinstance(completed,list) or not isinstance(tasks,dict) or not isinstance(workspace,dict):
        return []
    branch=workspace.get("branch")
    result=[]
    for task_id in completed:
        task=tasks.get(task_id)
        if not isinstance(task_id,str) or not isinstance(task,dict):
            continue
        checkpoint=task.get("checkpoint")
        workflow=task.get("workflow_id")
        parent=task.get("reference_head")
        if not all(isinstance(value,str) and value for value in (checkpoint,workflow,parent,branch)):
            continue
        result.append({"task_id":task_id,"workflow_id":workflow,"commit_hash":checkpoint,
                       "parent_commit":parent,"branch":branch,
                       "created_by":"DevLoop deterministic checkpoint manager",
                       "verified":True})
    return result
def _validation_evidence_is_coherent(validation:ProjectValidationResult,directory:Path,state:dict[str,object],project:Path,saved:dict[str,object])->bool:
    if validation.status!="succeeded" or validation.run_id!=state.get("run_id") or not validation.report_path.is_file(): return False
    try: persisted=_load_json(validation.report_path)
    except ValueError: return False
    workspace=state.get("workspace",{}); work=Path(str(workspace.get("directory"))) if isinstance(workspace,dict) else project
    expected_names={"global-validation.json","global-validation-independent.json"}
    if validation.report_path.resolve().parent!=directory.resolve() or validation.report_path.name not in expected_names: return False
    final=state.get("final_validation"); reference=final.get("deterministic") if isinstance(final,dict) else None
    if isinstance(reference,dict) and Path(str(reference.get("path",""))).resolve()==validation.report_path.resolve() and reference.get("sha256")!=_sha256(validation.report_path): return False
    checks=persisted.get("checks"); tests=persisted.get("global_tests")
    multi = saved.get("test_preset") == "multi-component"
    official_path = directory / "global-validation.json"
    if validation.report_path.name == "global-validation-independent.json" and official_path.is_file():
        # The final Project Run state is the durable owner of an official
        # report, regardless of the technical profile being reviewed.
        if (not isinstance(reference, dict) or
                Path(str(reference.get("path", ""))).resolve() != official_path.resolve() or
                reference.get("sha256") != _sha256(official_path)):
            return False
    if multi and validation.report_path.name == "global-validation-independent.json":
        if official_path.is_file():
            try:
                official = _load_json(official_path)
            except ValueError:
                return False
            official_tests = official.get("global_tests") if isinstance(official, dict) else None
            technical = (isinstance(official, dict) and official.get("status") == "succeeded" and
                         _multi_component_global_evidence_is_coherent(official_tests, state, saved, work) and
                         _multi_component_global_evidence_is_coherent(tests, state, saved, work,
                                                                      independent=True))
        else:
            technical = (state.get("status") == "tasks_completed" and
                         _multi_component_global_evidence_is_coherent(tests, state, saved, work,
                                                                      independent=True))
    else:
        technical = _multi_component_global_evidence_is_coherent(tests, state, saved, work)
    mono = (isinstance(tests,dict) and tests.get("backend")==saved.get("test_backend","local") and tests.get("exit_code")==0 and
            evidence_has_effective_validation(tests, expected_profile=str(saved.get("test_preset", ""))) and tests.get("project_fingerprint")==project_fingerprint(work))
    return (persisted==validation.report and persisted.get("run_id")==state.get("run_id") and persisted.get("status")=="succeeded" and
            isinstance(checks,dict) and checks.get("checkpoint_head")==state.get("expected_head") and
            isinstance(tests,dict) and tests.get("status")=="passed" and (technical if multi else mono) and
            git_head(work)==state.get("expected_head"))


def _multi_component_global_evidence_is_coherent(tests: object, state: dict[str, object],
                                                  saved: dict[str, object], worktree: Path, *,
                                                  independent: bool = False) -> bool:
    """Validate persisted batch fields before a read-only global review.

    The JSON report is re-read rather than trusting its summary.  This is the
    durable counterpart to ``ValidationBatch.provenance_coherent``.
    """
    if not isinstance(tests, dict) or tests.get("kind") != "devloop-multi-component-validation-batch-v1":
        return False
    components_data = state.get("components")
    try:
        components = components_from_json(worktree, components_data)
        scope = scope_from_persisted(str(saved.get("plan_id", "")), "__global__", "project", (),
                                    state.get("components_fingerprint"), components)
    except (TypeError, ValueError):
        return False
    expected = tuple(item.identifier for item in scope.validations)
    if (tests.get("plan_id") != scope.plan_id or tests.get("task_id") != "__global__" or
            tests.get("components_fingerprint") != scope.components_fingerprint or
            tests.get("worktree_fingerprint") != project_fingerprint(worktree) or
            tests.get("expected_components") != list(expected) or tests.get("status") != "passed" or
            tests.get("unexecuted") not in ([], ()) or not isinstance(tests.get("results"), list) or
            len(tests["results"]) != len(expected)):
        return False
    identities = state.get("component_image_identities") if isinstance(state.get("component_image_identities"), dict) else {}
    mysql_identities = (state.get("component_mysql_image_identities")
                        if isinstance(state.get("component_mysql_image_identities"), dict) else {})
    seen_runs: set[str] = set(); seen_reports: set[Path] = set()
    for identifier, component, row in zip(expected, scope.validations, tests["results"]):
        if not isinstance(row, dict) or row.get("component_id") != identifier or row.get("path") != component.path:
            return False
        try:
            target = worktree / component.path
            fingerprint = project_fingerprint(target)
            report_path = Path(str(row.get("report_path", ""))).resolve()
            if not report_path.is_file() or report_path.is_symlink() or report_path.parent.name != str(row.get("report", {}).get("run_id", "")):
                return False
            if report_path in seen_reports or hashlib.sha256(report_path.read_bytes()).hexdigest() != row.get("report_sha256"):
                return False
            durable = _load_json(report_path)
            stdout = report_path.parent / "stdout.log"; stderr = report_path.parent / "stderr.log"
            if not stdout.is_file() or not stderr.is_file() or stdout.is_symlink() or stderr.is_symlink():
                return False
        except (OSError, ValueError):
            return False
        report = row.get("report")
        if (not isinstance(report, dict) or row.get("component_fingerprint") != fingerprint or
                report.get("project_fingerprint") != fingerprint or report.get("technical_profile") != component.test_preset or
                report.get("backend") != component.test_backend or report.get("status") != "passed" or
                not evidence_has_effective_validation(report, expected_profile=component.test_preset)):
            return False
        # TestRunner persists the evidence fields plus the two log basenames;
        # TestReport.as_evidence deliberately does not expose paths.  Compare
        # the full expected durable shape rather than requiring identical JSON.
        expected_durable = {**report, "stdout_log": "stdout.log", "stderr_log": "stderr.log"}
        if durable != expected_durable:
            return False
        run_id = report.get("run_id")
        if not isinstance(run_id, str) or not run_id or run_id in seen_runs:
            return False
        if component.laravel_database_engine is not None and report.get("database_engine") != component.laravel_database_engine:
            return False
        expected_mysql = mysql_identities.get(identifier)
        if component.laravel_database_engine == "mysql" and mysql_identities:
            if (not isinstance(expected_mysql, (list, tuple)) or len(expected_mysql) != 2 or
                    not all(isinstance(item, str) and item for item in expected_mysql) or
                    report.get("mysql_image_identity") != expected_mysql[0] or
                    report.get("image_identity") != expected_mysql[1]):
                return False
        if component.test_backend == "docker" and (report.get("image_identity") != identities.get(identifier) or
                                                     not report.get("snapshot_fingerprint") or report.get("cleanup") != "removed"):
            return False
        seen_runs.add(run_id); seen_reports.add(report_path)
    registry = state.get("validation_evidence_registry")
    if registry is None:
        # Legacy evidence predates the durable registry; new Project Runs
        # always persist it and therefore never use this compatibility path.
        return not independent
    if not isinstance(registry, list): return False
    expected_registry = {(str(row["report"]["run_id"]), str(Path(str(row["report_path"])).resolve()), str(row["report_sha256"])) for row in tests["results"]}
    observed_registry: set[tuple[str, str, str]] = set()
    for item in registry:
        if not isinstance(item, dict) or item.get("task_id") != "__global__": continue
        run_id, report_path, digest = item.get("run_id"), item.get("report_path"), item.get("report_sha256")
        if not all(isinstance(value, str) and value for value in (run_id, report_path, digest)): return False
        key = (run_id, str(Path(report_path).resolve()), digest)
        if key in observed_registry: return False
        observed_registry.add(key)
    if independent:
        registered_runs = {str(item.get("run_id")) for item in registry if isinstance(item, dict)}
        registered_paths = {str(Path(str(item.get("report_path"))).resolve()) for item in registry if isinstance(item, dict)}
        current_runs = {str(row["report"]["run_id"]) for row in tests["results"]}
        current_paths = {str(Path(str(row["report_path"])).resolve()) for row in tests["results"]}
        return (len(current_runs) == len(tests["results"]) and len(current_paths) == len(tests["results"]) and
                current_runs.isdisjoint(registered_runs) and current_paths.isdisjoint(registered_paths))
    return observed_registry == expected_registry
def _snapshot(directory:Path,state:dict[str,object],project:Path)->dict[str,object]:
    workspace=state.get("workspace",{}); work=Path(str(workspace.get("directory"))) if isinstance(workspace,dict) else project
    artifacts=_child_protected_artifacts(state); actual={str(path):_sha256(Path(str(path))) for path in artifacts if Path(str(path)).is_file()}
    return {"state":_sha256(directory/"project-state.json"),"context":_sha256(directory/"context.json"),"head":git_head(work),"branch":subprocess.run(["git","-C",str(work),"branch","--show-current"],text=True,capture_output=True,check=True).stdout.strip(),"clean":not bool(subprocess.run(["git","-C",str(work),"status","--porcelain"],text=True,capture_output=True,check=True).stdout),"fingerprint":project_fingerprint(work),"tree":_scope_tree(work),"original":project_fingerprint(project),"artifacts":actual}
