"""Independent semantic review after deterministic project validation."""
from __future__ import annotations
import json, os
from dataclasses import asdict, dataclass
from pathlib import Path
from .agents.global_reviewer import GlobalReviewerAgent, validate_historical_reassessment
from .orchestrator import ProjectLock
from .project_orchestrator import _child_protected_artifacts, _load_json, _sha256
from .project_state import ProjectStateStore
from .project_validation import ProjectValidationResult, ProjectValidator
from .test_runner import evidence_has_effective_validation
from .technical_profiles import PYTHON_UNITTEST_PROFILE, TECHNICAL_PROFILES
from .planning import git_head
from .test_runner import project_fingerprint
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
        validation=(deterministic_validation if deterministic_validation is not None else self._validator.validate_locked(
            run_id,lock,allow_local_test_execution=allow_local_test_execution,
            allow_docker_test_execution=allow_docker_test_execution,
            _report_name="global-validation-independent.json" if _report_name.endswith("-independent.json") else "global-validation.json"))
        state=ProjectStateStore(directory).load()
        payload={"run_id":run_id,"deterministic_validation":validation.report,"_report_name":_report_name}
        if validation.status!="succeeded":
            return self._persist(directory,run_id,"blocked",validation.reason,payload)
        if not _validation_evidence_is_coherent(validation,directory,state,project,saved):
            return self._persist(directory,run_id,"blocked","deterministic validation evidence is incoherent",payload)
        context=_load_json(directory/"context.json"); plan=_load_json(self._validator._plans.open(str(saved["plan_id"])).plan)
        requirements=tuple(item["id"] for item in plan.get("requirements",[]) if isinstance(item,dict) and isinstance(item.get("id"),str))
        children=[]
        for task in state.get("completed",[]):
            entry=state.get("tasks",{}).get(task,{}) if isinstance(state.get("tasks"),dict) else {}
            if isinstance(entry,dict) and isinstance(entry.get("workflow_id"),str): children.append(_load_json(self._runs/"workflows"/entry["workflow_id"]/"report.json"))
        historical=_historical_ids(context)
        tests=validation.report.get("global_tests") if isinstance(validation.report,dict) else {}
        profile=TECHNICAL_PROFILES.resolve(str(saved.get("test_preset",PYTHON_UNITTEST_PROFILE.identifier)))
        evidence={**payload,"specification":_specification(self._validator, saved),"plan":plan,"context":context,"task_reports":children,"historical_problem_ids":historical,
                  "technical_profile":{"identifier":profile.identifier,"technology":profile.technology,"evidence_kind":profile.evidence_kind,"automated_tests":profile.automated_tests,"protected_test_roots":list(profile.protected_test_roots)},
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
    return (persisted==validation.report and persisted.get("run_id")==state.get("run_id") and persisted.get("status")=="succeeded" and
            isinstance(checks,dict) and checks.get("checkpoint_head")==state.get("expected_head") and
            isinstance(tests,dict) and tests.get("status")=="passed" and tests.get("backend")==saved.get("test_backend","local") and tests.get("exit_code")==0 and
            evidence_has_effective_validation(tests, expected_profile=str(saved.get("test_preset", ""))) and tests.get("project_fingerprint")==project_fingerprint(work) and
            git_head(work)==state.get("expected_head"))
def _snapshot(directory:Path,state:dict[str,object],project:Path)->dict[str,object]:
    workspace=state.get("workspace",{}); work=Path(str(workspace.get("directory"))) if isinstance(workspace,dict) else project
    artifacts=_child_protected_artifacts(state); actual={str(path):_sha256(Path(str(path))) for path in artifacts if Path(str(path)).is_file()}
    return {"state":_sha256(directory/"project-state.json"),"context":_sha256(directory/"context.json"),"head":git_head(work),"branch":subprocess.run(["git","-C",str(work),"branch","--show-current"],text=True,capture_output=True,check=True).stdout.strip(),"clean":not bool(subprocess.run(["git","-C",str(work),"status","--porcelain"],text=True,capture_output=True,check=True).stdout),"fingerprint":project_fingerprint(work),"original":project_fingerprint(project),"artifacts":actual}
