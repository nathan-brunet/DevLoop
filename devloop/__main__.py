"""Command-line entry point for DevLoop."""

from __future__ import annotations

import argparse
from pathlib import Path

from .agents.developer import DeveloperAgent
from .codex_client import CodexClient
from .models import RunStatus
from .tasks import load_task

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
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
