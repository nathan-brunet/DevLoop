"""Command-line entry point for DevLoop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .agents.developer import DeveloperAgent
from .agents.reviewer import ReviewerAgent
from .codex_client import CodexClient
from .models import CodexEvent, RunStatus
from .orchestrator import Orchestrator, OrchestratorConfig, WorkflowStatus
from .resume import ResumeManager
from .tasks import load_task
from .test_runner import TestRunner
from .technical_profiles import TECHNICAL_PROFILES, PYTHON_UNITTEST_PROFILE
from .workflow_reports import list_workflows, load_json
from .project_config import default_path, load_profiles, profile
from .agents.planner import PlannerAgent
from .project_planner import ProjectPlanner
from .planning import PlanStore
from .task_generator import TaskGenerator
from .project_orchestrator import ProjectFinalValidationDependencies, ProjectOrchestrator,ProjectRunConfig
from .project_state import ProjectStateStore
from .project_validation import ProjectValidator
from .project_global_review import ProjectGlobalReviewer
from .agents.global_reviewer import GlobalReviewerAgent

SMOKE_PROMPT = "Reply with exactly DEVLOOP_OK and no other text."
SMOKE_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok"]},
        "message": {"type": "string", "enum": ["DEVLOOP_OK"]},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "message", "issues"],
    "additionalProperties": False,
}
SMOKE_JSON_EXPECTED = {"status": "ok", "message": "DEVLOOP_OK", "issues": []}
SMOKE_JSON_PROMPT = (
    "Return only a JSON object that conforms to the supplied schema. "
    "Set status to ok, message to DEVLOOP_OK, and issues to an empty array."
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devloop")
    subcommands = parser.add_subparsers(dest="command", required=True)
    smoke = subcommands.add_parser("smoke-test", help="verify a real read-only Codex invocation")
    smoke.add_argument("--project", type=Path, required=True, help="Git project to expose to Codex")
    smoke.add_argument("--timeout", type=float, default=120.0, help="timeout in seconds (default: 120)")
    smoke.add_argument("--model", help="optional Codex model override")
    smoke_json = subcommands.add_parser(
        "smoke-test-json", help="verify a real read-only structured Codex invocation"
    )
    smoke_json.add_argument("--project", type=Path, required=True, help="Git project to expose to Codex")
    smoke_json.add_argument("--timeout", type=float, default=120.0, help="timeout in seconds (default: 120)")
    smoke_json.add_argument("--model", help="optional Codex model override")
    develop = subcommands.add_parser("develop", help="implement a task in a separate clean Git project")
    develop.add_argument("--project", type=Path, required=True, help="clean Git project to modify")
    develop.add_argument("--task", type=Path, required=True, help="Markdown task file")
    develop.add_argument("--timeout", type=float, default=300.0, help="timeout in seconds (default: 300)")
    develop.add_argument("--model", help="optional Codex model override")
    review = subcommands.add_parser("review", help="review a task implementation without modifying it")
    review.add_argument("--project", type=Path, required=True, help="Git project to review")
    review.add_argument("--task", type=Path, required=True, help="original Markdown task file")
    review.add_argument("--developer-report", type=Path, help="optional Developer JSON report")
    review.add_argument("--base-ref", default="HEAD", help="Git reference used for comparison (default: HEAD)")
    review.add_argument("--timeout", type=float, default=300.0, help="timeout in seconds (default: 300)")
    review.add_argument("--test-preset", choices=TECHNICAL_PROFILES.identifiers(), help="independent test preset")
    review.add_argument("--test-timeout", type=float, default=300.0, help="test timeout in seconds (default: 300)")
    review.add_argument("--allow-local-test-execution", action="store_true", help="explicitly run trusted local test code")
    review.add_argument("--model", help="optional Codex model override")
    run = subcommands.add_parser("run", help="develop, test, review and correct a task autonomously")
    run.add_argument("--profile")
    run.add_argument("--config", type=Path)
    run.add_argument("--project", type=Path, help="clean Git project to modify")
    run.add_argument("--task", type=Path, help="original Markdown task file")
    run.add_argument("--mode", choices=["develop", "repair"], default=None)
    run.add_argument("--workspace", choices=["direct", "worktree"], default=None)
    run.add_argument("--checkpoint", action="store_true", default=None, help="commit an approved worktree checkpoint")
    run.add_argument("--no-checkpoint", action="store_false", dest="checkpoint", help="disable a profile checkpoint")
    run.add_argument("--test-preset", choices=TECHNICAL_PROFILES.identifiers())
    run.add_argument("--test-backend", choices=["local","docker"])
    run.add_argument("--docker-image")
    run.add_argument("--docker-memory")
    run.add_argument("--docker-cpus")
    run.add_argument("--docker-pids-limit", type=int)
    run.add_argument("--laravel-database-engine", choices=["sqlite","mysql"])
    run.add_argument("--mysql-image")
    run.add_argument("--allow-docker-test-execution", action="store_true")
    run.add_argument("--allow-local-test-execution", action="store_true")
    run.add_argument("--max-corrections", type=int)
    run.add_argument("--timeout", type=float, help="agent timeout in seconds")
    run.add_argument("--test-timeout", type=float)
    run.add_argument("--run-timeout", type=float)
    run.add_argument("--developer-model")
    run.add_argument("--reviewer-model")
    run.add_argument("--developer-effort")
    run.add_argument("--reviewer-effort")
    run.add_argument("--max-agent-calls", type=int)
    run.add_argument("--max-input-tokens", type=int)
    run.add_argument("--max-output-tokens", type=int)
    run.add_argument("--verbose", action="store_true")
    resume = subcommands.add_parser("resume", help="resume a verified interrupted worktree workflow")
    resume.add_argument("workflow_id", help="workflow directory identifier")
    resume.add_argument("--allow-local-test-execution", action="store_true",
                        help="explicitly reconfirm execution of trusted local tests")
    resume.add_argument("--allow-docker-test-execution", action="store_true",
                        help="explicitly reconfirm restricted Docker test execution")
    resume.add_argument("--verbose", action="store_true")
    resume.add_argument("--max-agent-calls", type=int)
    resume.add_argument("--max-input-tokens", type=int)
    resume.add_argument("--max-output-tokens", type=int)
    status = subcommands.add_parser("status", help="inspect persisted workflow state without modifying it")
    status.add_argument("workflow_id", help="workflow directory identifier")
    listing = subcommands.add_parser("list", help="list persisted workflows without modifying them")
    listing.add_argument("--status")
    listing.add_argument("--project")
    report = subcommands.add_parser("report", help="display a persisted workflow report")
    report.add_argument("workflow_id")
    report.add_argument("--json", action="store_true")
    projects=subcommands.add_parser("projects", help="inspect local project profiles")
    projects.add_argument("--config", type=Path)
    ps=projects.add_subparsers(dest="projects_command", required=True)
    ps.add_parser("list"); show=ps.add_parser("show"); show.add_argument("name"); validate=ps.add_parser("validate"); validate.add_argument("name")
    plan=subcommands.add_parser("plan",help="create a read-only, non-executable project development plan")
    plan_target=plan.add_mutually_exclusive_group(required=True); plan_target.add_argument("--project",type=Path); plan_target.add_argument("--profile")
    plan.add_argument("--config",type=Path); plan.add_argument("--spec",type=Path,required=True); plan.add_argument("--test-preset",choices=TECHNICAL_PROFILES.identifiers()); plan.add_argument("--planner-model"); plan.add_argument("--planner-effort"); plan.add_argument("--timeout",type=float,default=300.0); plan.add_argument("--verbose",action="store_true")
    plans=subcommands.add_parser("plans",help="inspect persisted plans without launching an agent")
    psub=plans.add_subparsers(dest="plans_command",required=True); psub.add_parser("list"); pshow=psub.add_parser("show"); pshow.add_argument("plan_id"); pvalidate=psub.add_parser("validate"); pvalidate.add_argument("plan_id"); pgenerate=psub.add_parser("generate-tasks"); pgenerate.add_argument("plan_id"); ptasks=psub.add_parser("tasks"); ptasks.add_argument("plan_id")
    project_run=subcommands.add_parser("project-run",help="execute validated plan tasks sequentially in one worktree")
    project_run.add_argument("--plan",required=True); project_run.add_argument("--project",type=Path,required=True); project_run.add_argument("--test-preset",choices=TECHNICAL_PROFILES.identifiers()); project_run.add_argument("--test-backend",choices=["local","docker"]); project_run.add_argument("--docker-image"); project_run.add_argument("--laravel-database-engine",choices=["sqlite","mysql"]); project_run.add_argument("--mysql-image"); project_run.add_argument("--tasks-only",action="store_true",help="execute a v2 multi-component plan without global validation"); project_run.add_argument("--allow-local-test-execution",action="store_true"); project_run.add_argument("--allow-docker-test-execution",action="store_true"); project_run.add_argument("--max-corrections",type=int,default=3); project_run.add_argument("--timeout",type=float,default=600.); project_run.add_argument("--test-timeout",type=float,default=300.); project_run.add_argument("--project-timeout",type=float,default=3600.); project_run.add_argument("--max-agent-calls",type=int); project_run.add_argument("--max-input-tokens",type=int); project_run.add_argument("--max-output-tokens",type=int); project_run.add_argument("--verbose",action="store_true")
    project_runs=subcommands.add_parser("project-runs",help="inspect persisted project runs")
    prsub=project_runs.add_subparsers(dest="project_runs_command",required=True); prsub.add_parser("list"); prshow=prsub.add_parser("show"); prshow.add_argument("run_id")
    prstatus=prsub.add_parser("status",help="inspect a persisted Project Run without launching agents"); prstatus.add_argument("run_id")
    prresume=prsub.add_parser("resume",help="resume a verified Project Run between tasks"); prresume.add_argument("run_id"); prresume.add_argument("--allow-local-test-execution",action="store_true"); prresume.add_argument("--allow-docker-test-execution",action="store_true"); prresume.add_argument("--max-agent-calls",type=int); prresume.add_argument("--max-input-tokens",type=int); prresume.add_argument("--max-output-tokens",type=int); prresume.add_argument("--verbose",action="store_true")
    prvalidate=prsub.add_parser("validate",help="run deterministic global validation for a completed Project Run"); prvalidate.add_argument("run_id"); prvalidate.add_argument("--allow-local-test-execution",action="store_true"); prvalidate.add_argument("--allow-docker-test-execution",action="store_true")
    prreview=prsub.add_parser("review",help="run read-only semantic global review"); prreview.add_argument("run_id"); prreview.add_argument("--allow-local-test-execution",action="store_true"); prreview.add_argument("--allow-docker-test-execution",action="store_true"); prreview.add_argument("--model"); prreview.add_argument("--effort"); prreview.add_argument("--timeout",type=float,default=600.); prreview.add_argument("--verbose",action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command=="project-run":
        sink = _verbose_event if args.verbose else None
        def factory(manager,runs): return Orchestrator(DeveloperAgent(CodexClient(event_sink=sink)),ReviewerAgent(CodexClient(event_sink=sink)),TestRunner(),workspace_manager=manager,runs_dir=runs)
        validator=ProjectValidator()
        final_validation=ProjectFinalValidationDependencies(validator,ProjectGlobalReviewer(GlobalReviewerAgent(CodexClient(event_sink=sink)),validator))
        try:
            metadata=__import__("devloop.planning",fromlist=["load_persisted_plan_metadata"]).load_persisted_plan_metadata(PlanStore().open(args.plan),args.plan)
            if metadata is not None and metadata.multi_component:
                if args.test_preset is not None or args.test_backend is not None or args.docker_image is not None or args.laravel_database_engine is not None or args.mysql_image is not None:
                    raise ValueError("technical options are persisted per component for a multi-component plan")
                preset="multi-component"; backend="local"; image=None; engine="sqlite"; mysql=None; final=not args.tasks_only
            else:
                preset=args.test_preset or (metadata.test_preset if metadata is not None else None) or PYTHON_UNITTEST_PROFILE.identifier; backend=args.test_backend or "local"; image=args.docker_image; engine=args.laravel_database_engine or "sqlite"; mysql=args.mysql_image; final=True
            result=ProjectOrchestrator(factory,progress=_progress(args.verbose),final_validation=final_validation).run(ProjectRunConfig(args.plan,args.project,preset,args.allow_local_test_execution,backend,image,args.allow_docker_test_execution,args.max_corrections,args.timeout,args.test_timeout,args.project_timeout,args.max_agent_calls,args.max_input_tokens,args.max_output_tokens,enable_final_validation=final,laravel_database_engine=engine,mysql_image=mysql,tasks_only=args.tasks_only))
        except ValueError as exc: print(f"Exécution projet impossible : {exc}"); return 2
        suffix = "\nValidation globale : non effectuée (--tasks-only)" if result.status == "tasks_completed" else ""
        print(f"Project run : {result.run_id}\nStatut : {result.status}\nTâches réussies : {', '.join(result.completed_tasks) or 'aucune'}\nArtefacts : {result.directory}{suffix}"); return 0 if result.status in {"succeeded", "tasks_completed"} else 1
    if args.command=="project-runs":
        root=Path(__file__).resolve().parents[1]/"project-runs"
        if args.project_runs_command=="list":
            for d in sorted(root.glob("project-*"),reverse=True) if root.is_dir() else ():
                try: report=ProjectStateStore(d).load()
                except ValueError: report=load_json(d/"report.json") or {}
                print(f"{d.name} | {report.get('plan_id','-')} | {report.get('status','-')} | tâches={len(report.get('completed',[]))}")
            return 0
        if args.project_runs_command=="status":
            inspector=ProjectOrchestrator(lambda manager,runs: None, project_runs_dir=root)
            try: info=inspector.status(args.run_id)
            except ValueError as exc: print(f"Project run introuvable : {exc}"); return 2
            print(f"Project run : {info['run_id']}\nStatut : {info['status']}\nTâches terminées : {', '.join(info.get('completed',[])) or 'aucune'}\nTâche active : {info.get('active_task') or '-'}\nCheckpoint : {info.get('last_checkpoint') or '-'}\nWorkflow enfant : {info.get('active_workflow_id') or '-'}\nBudget : {info.get('budget') or '-'}\nValidation finale : {info.get('final_validation') or '-'}\nÉtape sûre : {info.get('safe_step') or '-'}\nReprise : {'oui' if info.get('resume_eligible') else 'non'}{(' — '+str(info.get('resume_reason'))) if info.get('resume_reason') else ''}\nReprise enfant : {'oui' if info.get('child_resume_eligible') else 'non'}{(' — '+str(info.get('child_resume_reason'))) if info.get('child_resume_reason') else ''}\nRéconciliation checkpoint : {'oui' if info.get('checkpoint_reconciliation_eligible') else 'non'}{(' — '+str(info.get('checkpoint_reconciliation_reason'))) if info.get('checkpoint_reconciliation_reason') else ''}")
            return 0
        if args.project_runs_command=="resume":
            sink = _verbose_event if args.verbose else None
            def factory(manager,runs): return Orchestrator(DeveloperAgent(CodexClient(event_sink=sink)),ReviewerAgent(CodexClient(event_sink=sink)),TestRunner(),workspace_manager=manager,runs_dir=runs)
            validator=ProjectValidator(project_runs_dir=root)
            final_validation=ProjectFinalValidationDependencies(validator,ProjectGlobalReviewer(GlobalReviewerAgent(CodexClient(event_sink=sink),runs_dir=root/"global-review-runs"),validator,project_runs_dir=root))
            runner=ProjectOrchestrator(factory,project_runs_dir=root,progress=_progress(args.verbose),final_validation=final_validation)
            try: result=runner.resume(args.run_id,allow_local_test_execution=args.allow_local_test_execution,allow_docker_test_execution=args.allow_docker_test_execution,max_agent_calls=args.max_agent_calls,max_input_tokens=args.max_input_tokens,max_output_tokens=args.max_output_tokens)
            except ValueError as exc: print(f"Reprise projet impossible : {exc}"); return 2
            print(f"Project run : {result.run_id}\nStatut : {result.status}\nTâches réussies : {', '.join(result.completed_tasks) or 'aucune'}\nArtefacts : {result.directory}"); return 0 if result.status=="succeeded" else 1
        if args.project_runs_command=="validate":
            validator=ProjectValidator(project_runs_dir=root)
            try: result=validator.validate(args.run_id,allow_local_test_execution=args.allow_local_test_execution,allow_docker_test_execution=args.allow_docker_test_execution)
            except ValueError as exc: print(f"Validation projet impossible : {exc}"); return 2
            print(f"Project run : {result.run_id}\nValidation globale : {result.status}\nMotif : {result.reason}\nRapport : {result.report_path}")
            return 0 if result.status=="succeeded" else 1
        if args.project_runs_command=="review":
            sink=_verbose_event if args.verbose else None
            validator=ProjectValidator(project_runs_dir=root)
            reviewer=ProjectGlobalReviewer(GlobalReviewerAgent(CodexClient(event_sink=sink),runs_dir=root/"global-review-runs"),validator,project_runs_dir=root)
            try: result=reviewer.review(args.run_id,allow_local_test_execution=args.allow_local_test_execution,allow_docker_test_execution=args.allow_docker_test_execution,model=args.model,reasoning_effort=args.effort,timeout_seconds=args.timeout)
            except ValueError as exc: print(f"Revue globale impossible : {exc}"); return 2
            print(f"Project run : {result.run_id}\nRevue globale : {result.status}\nMotif : {result.reason}\nRapport : {result.report_path}")
            return 0 if result.status=="approved" else 1
        report=load_json(root/args.run_id/"report.json")
        if report is None: print("Project run introuvable."); return 2
        print(json.dumps(report,ensure_ascii=False,indent=2)); return 0
    if args.command == "plan":
        try:
            selected=profile(args.profile,args.config) if args.profile else None
            if args.config is not None and selected is None: raise ValueError("--config requires --profile")
            if selected and selected.is_multi_component and args.test_preset is not None: raise ValueError("--test-preset is incompatible with a multi-component profile")
            preset=None if selected and selected.is_multi_component else (args.test_preset or (str(selected.values.get("test_preset")) if selected and "test_preset" in selected.values else PYTHON_UNITTEST_PROFILE.identifier))
            result=ProjectPlanner(PlannerAgent(CodexClient(event_sink=_verbose_event if args.verbose else None))).create(selected.project if selected else args.project,args.spec,test_preset=preset,project_profile=selected,model=args.planner_model,reasoning_effort=args.planner_effort,timeout_seconds=args.timeout)
        except ValueError as exc: print(f"Planification impossible : {exc}"); return 2
        print(f"Plan : {result.paths.directory.name}"); print(f"Statut : {result.status}"); print(f"Artefacts : {result.paths.directory}")
        return 0 if result.status in {"valid","blocked"} else 1
    if args.command == "plans":
        store=PlanStore()
        if args.plans_command=="list":
            for ident in store.list():
                try: row=store.summary(ident)
                except (ValueError,OSError,json.JSONDecodeError) as exc: print(f"{ident} | métadonnées incohérentes : {exc}"); continue
                kind="multi-composants" if row.get("multi_component") else "mono-profil"; print(f"{ident} | {row.get('project_name') or '-'} | {row.get('status') or '-'} | {kind} | tâches={row.get('task_count') if row.get('task_count') is not None else '-'}")
            return 0
        try: paths=store.open(args.plan_id)
        except ValueError as exc: print(f"Plan introuvable : {exc}"); return 2
        if args.plans_command=="generate-tasks":
            try: generated=TaskGenerator(plans_dir=store.root).generate(args.plan_id)
            except ValueError as exc: print(f"Génération impossible : {exc}"); return 2
            print(f"Tâches générées : {generated.manifest}"); return 0
        if args.plans_command=="tasks":
            if not (paths.directory / "tasks" / "manifest.json").is_file(): print("Tâches indisponibles : générez-les d’abord."); return 2
            try: generated=TaskGenerator(plans_dir=store.root).generate(args.plan_id)
            except ValueError as exc: print(f"Tâches indisponibles : {exc}"); return 2
            for task_id,path in zip(generated.task_order,generated.task_paths): print(f"{task_id} | {path.name}")
            return 0
        if args.plans_command=="show":
            try:
                if not paths.plan.is_file(): print(paths.report.read_text(encoding="utf-8") if paths.report.is_file() else paths.config.read_text(encoding="utf-8")); return 0
                plan=json.loads(paths.plan.read_text(encoding="utf-8")); validation=load_json(paths.validation) or {}; summary=store.summary(args.plan_id); print(json.dumps({"summary":summary,"components":summary.get("components",[]),"decisions":plan.get("decisions",[]),"assumptions":plan.get("assumptions",[]),"blocking_questions":plan.get("blocking_questions",[]),"tasks":[{"id":x.get("id"),"title":x.get("title"),"scope_kind":x.get("scope_kind"),"component_ids":x.get("component_ids",[]),"dependencies":x.get("dependencies",[]),"acceptance_criteria":x.get("acceptance_criteria",[]),"test_strategy":x.get("test_strategy")} for x in plan.get("tasks",[])],"validation":validation},ensure_ascii=False,indent=2)); return 0
            except (ValueError,OSError,json.JSONDecodeError) as exc: print(f"Consultation impossible : {exc}"); return 2
        try: validation=ProjectPlanner(PlannerAgent(CodexClient()),plans_dir=store.root).validate(args.plan_id)
        except (ValueError,OSError,json.JSONDecodeError) as exc: print(f"Validation impossible : {exc}"); return 2
        print(json.dumps({"status":validation.status,"errors":validation.errors,"task_order":validation.task_order},ensure_ascii=False)); return 0 if validation.status in {"valid","blocked"} else 1
    if args.command == "smoke-test":
        result = CodexClient().run(
            SMOKE_PROMPT,
            args.project,
            sandbox="read-only",
            timeout_seconds=args.timeout,
            model=args.model,
        )
        if result.status is RunStatus.SUCCEEDED and result.final_response.strip() == "DEVLOOP_OK":
            print(f"Smoke test passed. Run logs: {result.paths.run_dir}")
            return 0
        print(f"Smoke test failed: {result.status}. Run logs: {result.paths.run_dir}")
        if result.error_message:
            print(result.error_message)
        return 1
    if args.command == "smoke-test-json":
        result = CodexClient().run(
            SMOKE_JSON_PROMPT,
            args.project,
            sandbox="read-only",
            timeout_seconds=args.timeout,
            model=args.model,
            output_schema=SMOKE_JSON_SCHEMA,
        )
        if result.status is RunStatus.SUCCEEDED and result.structured_response == SMOKE_JSON_EXPECTED:
            print(f"JSON smoke test passed. Run logs: {result.paths.run_dir}")
            return 0
        print(f"JSON smoke test failed: {result.status}. Run logs: {result.paths.run_dir}")
        if result.error_message:
            print(result.error_message)
        return 1
    if args.command == "develop":
        try:
            task = load_task(args.task)
            execution = DeveloperAgent(CodexClient()).implement(
                task, args.project, model=args.model, timeout_seconds=args.timeout
            )
        except ValueError as exc:
            print(f"Develop failed before Codex execution: {exc}")
            return 2
        result = execution.codex_result
        print(f"Projet cible : {Path(args.project).resolve()}")
        print(f"Tâche : {args.task.resolve()}")
        print(f"Statut technique : {result.status}")
        print(f"Statut déclaré : {execution.report.status if execution.report else 'indisponible'}")
        print(f"Durée : {result.duration_seconds:.1f} s")
        usage = result.usage
        print(
            "Consommation : "
            f"entrée={usage.input_tokens}, cache={usage.cached_input_tokens}, "
            f"écriture_cache={usage.cache_write_input_tokens}, sortie={usage.output_tokens}, "
            f"raisonnement={usage.reasoning_output_tokens}"
        )
        print(f"Logs : {result.paths.run_dir}")
        if execution.report:
            print(f"Résumé : {execution.report.summary}")
            print("Fichiers déclarés : " + (", ".join(execution.report.files_changed) or "aucun"))
            print("Problèmes déclarés : " + ("; ".join(execution.report.known_issues) or "aucun"))
        elif result.error_message:
            print(result.error_message)
        return 0 if execution.technical_succeeded else 1
    if args.command == "review":
        try:
            task = load_task(args.task)
            developer_report = _load_developer_report(args.developer_report) if args.developer_report else None
            test_report = None
            if args.test_preset:
                test_report = TestRunner().run_preset(args.project, args.test_preset,
                    allow_local_execution=args.allow_local_test_execution, timeout_seconds=args.test_timeout)
            execution = ReviewerAgent(CodexClient()).review(task, args.project, developer_report=developer_report,
                test_report=test_report, base_ref=args.base_ref, model=args.model, timeout_seconds=args.timeout)
        except ValueError as exc:
            print(f"Review failed before Codex execution: {exc}")
            return 2
        result = execution.codex_result
        print(f"Projet cible : {Path(args.project).resolve()}")
        print(f"Tâche : {args.task.resolve()}")
        print(f"Statut technique : {result.status}")
        print(f"Verdict Reviewer : {execution.report.status if execution.report else 'indisponible'}")
        if test_report:
            print(f"Tests indépendants : {test_report.status}, tests={test_report.tests_run}, code={test_report.exit_code}")
            print(f"Logs tests : {test_report.paths.run_dir}")
        if execution.report:
            report = execution.report
            criterion_text = {item.id: item.text for item in task.identified_acceptance_criteria}
            print(f"Résumé : {report.summary}")
            for criterion in report.acceptance_criteria:
                print(f"Critère {criterion.criterion_id} [{criterion.status}] : "
                      f"{criterion_text.get(criterion.criterion_id, 'inconnu')} — {criterion.evidence}")
            for issue in report.issues:
                print(f"Problème {issue.id} [{issue.severity}] : {issue.description}")
                print(f"  Correction : {issue.suggested_fix}")
            print("Recommandations : " + ("; ".join(report.recommendations) or "aucune"))
            print("Limites : " + ("; ".join(report.limitations) or "aucune"))
        print(f"Durée : {result.duration_seconds:.1f} s")
        usage = result.usage
        print(f"Consommation : entrée={usage.input_tokens}, cache={usage.cached_input_tokens}, sortie={usage.output_tokens}")
        print(f"Logs : {result.paths.run_dir}")
        if not execution.report and result.error_message:
            print(result.error_message)
        return 0 if execution.technical_succeeded else 1
    if args.command == "run":
        try: values=_run_values(args)
        except ValueError as exc: print(f"Configuration run invalide : {exc}"); return 2
        config = OrchestratorConfig(values["project"], values["task"], values["test_preset"], args.allow_local_test_execution,
                                    test_backend=values["test_backend"], docker_image=values.get("docker_image"),
                                    docker_memory=values["docker_memory"], docker_cpus=values["docker_cpus"], docker_pids_limit=values["docker_pids_limit"],
                                    allow_docker_test_execution=args.allow_docker_test_execution,
                                    max_corrections=values["max_corrections"], agent_timeout_seconds=values["timeout"],
                                    test_timeout_seconds=values["test_timeout"], run_timeout_seconds=values["run_timeout"],
                                    developer_model=values.get("developer_model"), reviewer_model=values.get("reviewer_model"),
                                    developer_effort=values.get("developer_effort"), reviewer_effort=values.get("reviewer_effort"),
                                    mode=values["mode"], workspace_mode=values["workspace"], checkpoint=values["checkpoint"],
                                    max_agent_calls=values.get("max_agent_calls"), max_input_tokens=values.get("max_input_tokens"), max_output_tokens=values.get("max_output_tokens"),
                                    laravel_database_engine=values["laravel_database_engine"], mysql_image=values.get("mysql_image"),
                                    profile_name=args.profile, profile_source=str(args.config or default_path()) if args.profile else None)
        sink = _verbose_event if args.verbose else None
        orchestrator = Orchestrator(DeveloperAgent(CodexClient(event_sink=sink)), ReviewerAgent(CodexClient(event_sink=sink)), TestRunner(),
                                    progress=_progress(args.verbose))
        try:
            result = orchestrator.run(config)
        except ValueError as exc:
            print(f"Run failed before execution: {exc}")
            return 2
        print(f"Statut global : {result.status}")
        print(f"Motif : {result.reason}")
        print(f"Itérations : {result.iterations}, corrections : {result.corrections}")
        if result.workspace:
            print(f"Workspace : {result.workspace.workspace_dir}")
            print(f"Branche : {result.workspace.workspace_branch} ({result.workspace.base_commit})")
        if result.checkpoint:
            print(f"Checkpoint : {result.checkpoint.status} {result.checkpoint.commit_hash or ''}")
        print(f"Durée : {result.duration_seconds:.1f} s")
        print(f"Logs globaux : {result.paths.run_dir}")
        return 0 if result.status is WorkflowStatus.SUCCEEDED else 1
    if args.command == "status":
        try:
            plan = ResumeManager(Path(__file__).resolve().parents[1] / "runs").inspect(args.workflow_id)
        except ValueError as exc:
            print(f"Workflow non reprenable : {exc}")
            return 1
        print(f"Workflow : {plan.workflow_id}")
        print(f"Workspace : {plan.workspace.workspace_dir}")
        print(f"Branche : {plan.workspace.workspace_branch}")
        print(f"Dernière étape : {plan.state.get('last_completed_step') or plan.state.get('current_step') or plan.state.get('phase')}")
        print(f"Étape de reprise : {plan.next_step}")
        print(f"Corrections : {plan.state.get('corrections')}")
        print("Éligible à la reprise : oui")
        return 0
    if args.command == "resume":
        sink = _verbose_event if args.verbose else None
        orchestrator = Orchestrator(DeveloperAgent(CodexClient(event_sink=sink)), ReviewerAgent(CodexClient(event_sink=sink)), TestRunner(),
                                    progress=_progress(args.verbose))
        try:
            result = orchestrator.resume(args.workflow_id, allow_local_test_execution=args.allow_local_test_execution,
                allow_docker_test_execution=args.allow_docker_test_execution,
                max_agent_calls=args.max_agent_calls, max_input_tokens=args.max_input_tokens,
                max_output_tokens=args.max_output_tokens)
        except ValueError as exc:
            print(f"Reprise refusée : {exc}")
            return 2
        print(f"Workflow repris : {args.workflow_id}")
        if result.workspace:
            print(f"Workspace : {result.workspace.workspace_dir}")
            print(f"Branche : {result.workspace.workspace_branch}")
        print(f"Statut global : {result.status}")
        print(f"Motif : {result.reason}")
        print(f"Corrections : {result.corrections}")
        if result.checkpoint:
            print(f"Checkpoint : {result.checkpoint.status} {result.checkpoint.commit_hash or ''}")
        print(f"Logs globaux : {result.paths.run_dir}")
        return 0 if result.status is WorkflowStatus.SUCCEEDED else 1
    if args.command == "list":
        for item in list_workflows(Path(__file__).resolve().parents[1] / "runs", status=args.status, project=args.project):
            print(f"{item.workflow_id} | {item.status or 'inconnu'} | {item.mode or '-'} | corrections={item.corrections} | checkpoint={item.checkpoint or '-'} | reprise={'oui' if item.resume_eligible else 'non'} | {item.project or '-'}")
        return 0
    if args.command == "report":
        root = Path(__file__).resolve().parents[1] / "runs" / args.workflow_id
        payload = load_json(root / "report.json") or load_json(root / "state.json")
        if payload is None:
            print("Rapport indisponible ou corrompu."); return 1
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2)); return 0
        print(f"Workflow : {args.workflow_id}\nStatut : {payload.get('status', payload.get('phase', 'inconnu'))}\nMotif : {payload.get('reason', '-')}")
        print(f"Durée active : {payload.get('active_duration_seconds', payload.get('duration_seconds', 'inconnue'))}")
        checkpoint=payload.get('checkpoint')
        if isinstance(checkpoint,dict): print(f"Checkpoint : {checkpoint.get('status')} {checkpoint.get('commit_hash') or ''}")
        return 0
    if args.command == "projects":
        try:
            profiles=load_profiles(args.config or default_path())
            if args.projects_command=="list":
                for name,item in profiles.items():
                    suffix = (" | composants=" + ",".join(component.identifier for component in item.topological_components())
                              if item.is_multi_component else "")
                    print(f"{name} | {item.project} | {item.task}{suffix}")
            else:
                item=profiles.get(args.name)
                if item is None: raise ValueError(f"unknown project profile: {args.name}")
                print(json.dumps(item.as_json(),ensure_ascii=False,indent=2))
            return 0
        except ValueError as exc: print(f"Configuration projet invalide : {exc}"); return 1
    return 2


def _load_developer_report(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unable to read developer report: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("developer report must be a JSON object")
    return value

def _run_values(args: object) -> dict[str, object]:
    if args.profile and args.project: raise ValueError("--profile and --project cannot be combined")
    base={"mode":"develop","workspace":"direct","checkpoint":False,"test_preset":PYTHON_UNITTEST_PROFILE.identifier,"test_backend":"local","docker_image":None,"docker_memory":"512m","docker_cpus":"1","docker_pids_limit":128,"laravel_database_engine":"sqlite","mysql_image":None,"max_corrections":3,"timeout":600.0,"test_timeout":300.0,"run_timeout":1800.0}
    if args.profile:
        item=profile(args.profile,args.config or default_path())
        if item.is_multi_component:
            raise ValueError("a multi-component project profile is consultative only; multi-component execution is not implemented")
        base.update(item.values); base["project"]=item.project; base["task"]=item.task
    else:
        if not args.project or not args.task: raise ValueError("--project and --task are required without --profile")
        base.update({"project":args.project,"task":args.task})
    for key in ("task","mode","workspace","checkpoint","test_preset","test_backend","docker_image","docker_memory","docker_cpus","docker_pids_limit","laravel_database_engine","mysql_image","max_corrections","timeout","test_timeout","run_timeout","developer_model","reviewer_model","developer_effort","reviewer_effort","max_agent_calls","max_input_tokens","max_output_tokens"):
        value=getattr(args,key,None)
        if value is not None:
            base[key]=(base["project"] / value if key=="task" and args.profile and not value.is_absolute() else value)
    return base

def _progress(verbose: bool):
    started = __import__('time').monotonic()
    def emit(message: str) -> None:
        print(f"[DevLoop +{__import__('time').monotonic()-started:.1f}s] {message}",flush=True)
    return emit

def _verbose_event(event: CodexEvent) -> None:
    """Expose only type and short non-control text, never raw event payloads."""
    item = event.payload.get("item")
    kind = item.get("type") if isinstance(item, dict) else None
    label = f" ({kind})" if isinstance(kind, str) else ""
    print(f"[Codex] {event.event_type}{label}",flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
