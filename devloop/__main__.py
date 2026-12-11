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
from .workflow_reports import list_workflows, load_json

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
    review.add_argument("--test-preset", choices=[TestRunner.PYTHON_UNITTEST], help="independent test preset")
    review.add_argument("--test-timeout", type=float, default=300.0, help="test timeout in seconds (default: 300)")
    review.add_argument("--allow-local-test-execution", action="store_true", help="explicitly run trusted local test code")
    review.add_argument("--model", help="optional Codex model override")
    run = subcommands.add_parser("run", help="develop, test, review and correct a task autonomously")
    run.add_argument("--project", type=Path, required=True, help="clean Git project to modify")
    run.add_argument("--task", type=Path, required=True, help="original Markdown task file")
    run.add_argument("--mode", choices=["develop", "repair"], default="develop")
    run.add_argument("--workspace", choices=["direct", "worktree"], default="direct")
    run.add_argument("--checkpoint", action="store_true", help="commit an approved worktree checkpoint")
    run.add_argument("--test-preset", choices=[TestRunner.PYTHON_UNITTEST], required=True)
    run.add_argument("--allow-local-test-execution", action="store_true")
    run.add_argument("--max-corrections", type=int, default=3)
    run.add_argument("--timeout", type=float, default=600.0, help="agent timeout in seconds")
    run.add_argument("--test-timeout", type=float, default=300.0)
    run.add_argument("--run-timeout", type=float, default=1800.0)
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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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
        config = OrchestratorConfig(args.project, args.task, args.test_preset, args.allow_local_test_execution,
                                    max_corrections=args.max_corrections, agent_timeout_seconds=args.timeout,
                                    test_timeout_seconds=args.test_timeout, run_timeout_seconds=args.run_timeout,
                                    developer_model=args.developer_model, reviewer_model=args.reviewer_model,
                                    developer_effort=args.developer_effort, reviewer_effort=args.reviewer_effort,
                                    mode=args.mode, workspace_mode=args.workspace, checkpoint=args.checkpoint,
                                    max_agent_calls=args.max_agent_calls, max_input_tokens=args.max_input_tokens,
                                    max_output_tokens=args.max_output_tokens)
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
    return 2


def _load_developer_report(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unable to read developer report: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError("developer report must be a JSON object")
    return value

def _progress(verbose: bool):
    started = __import__('time').monotonic()
    def emit(message: str) -> None:
        print(f"[DevLoop +{__import__('time').monotonic()-started:.1f}s] {message}")
    return emit

def _verbose_event(event: CodexEvent) -> None:
    """Expose only type and short non-control text, never raw event payloads."""
    item = event.payload.get("item")
    kind = item.get("type") if isinstance(item, dict) else None
    label = f" ({kind})" if isinstance(kind, str) else ""
    print(f"[Codex] {event.event_type}{label}")


if __name__ == "__main__":
    raise SystemExit(main())
