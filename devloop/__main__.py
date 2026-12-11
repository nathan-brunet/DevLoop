"""Command-line entry point for DevLoop."""

from __future__ import annotations

import argparse
from pathlib import Path

from .codex_client import CodexClient
from .models import RunStatus

SMOKE_PROMPT = "Reply with exactly DEVLOOP_OK and no other text."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devloop")
    subcommands = parser.add_subparsers(dest="command", required=True)
    smoke = subcommands.add_parser("smoke-test", help="verify a real read-only Codex invocation")
    smoke.add_argument("--project", type=Path, required=True, help="Git project to expose to Codex")
    smoke.add_argument("--timeout", type=float, default=120.0, help="timeout in seconds (default: 120)")
    smoke.add_argument("--model", help="optional Codex model override")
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
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
