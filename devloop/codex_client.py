"""A file-backed client for Codex CLI's non-interactive JSONL interface."""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Sequence

from .config import CodexRunConfig
from .models import CodexRunResult, RunPaths, RunStatus


class CodexClient:
    """Run ``codex exec`` without a shell and retain an audit trail per run."""

    def __init__(self, executable: str | None = None) -> None:
        # The .cmd shim avoids PowerShell's script execution restrictions on Windows.
        self.executable = executable or ("codex.cmd" if os.name == "nt" else "codex")

    def run(
        self,
        prompt: str,
        project_dir: Path | str,
        *,
        sandbox: str = "workspace-write",
        timeout_seconds: float = 300.0,
        model: str | None = None,
        runs_dir: Path | str | None = None,
    ) -> CodexRunResult:
        """Execute a prompt and return a result even for expected failures.

        The prompt is sent to standard input using Codex's ``-`` prompt marker;
        no shell is used and no environment data is written to run logs.
        """
        config = CodexRunConfig(
            prompt=prompt,
            project_dir=Path(project_dir),
            sandbox=sandbox,
            timeout_seconds=timeout_seconds,
            model=model,
            runs_dir=Path(runs_dir) if runs_dir is not None else None,
        )
        return self._execute(config)

    def _execute(self, config: CodexRunConfig) -> CodexRunResult:
        project_dir = config.project_dir.resolve()
        base_runs_dir = (config.runs_dir or project_dir / "runs").resolve()
        run_dir = base_runs_dir / self._run_id()
        run_dir.mkdir(parents=True, exist_ok=False)
        paths = RunPaths(
            run_dir=run_dir,
            prompt=run_dir / "prompt.md",
            events=run_dir / "events.jsonl",
            stderr=run_dir / "stderr.log",
            response=run_dir / "response.txt",
            metadata=run_dir / "metadata.json",
        )
        paths.prompt.write_text(config.prompt, encoding="utf-8")

        command = self._command(config, paths.response, project_dir)
        started = time.monotonic()
        exit_code: int | None = None
        stdout = ""
        stderr = ""
        status = RunStatus.SUCCEEDED
        error_message: str | None = None

        try:
            completed = subprocess.run(
                command,
                input=config.prompt,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                cwd=project_dir,
                timeout=config.timeout_seconds,
                check=False,
            )
            exit_code = completed.returncode
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            if exit_code != 0:
                status = RunStatus.CODEX_ERROR
                error_message = f"Codex exited with code {exit_code}."
        except FileNotFoundError:
            status = RunStatus.EXECUTABLE_NOT_FOUND
            error_message = f"Codex executable not found: {self.executable}"
        except subprocess.TimeoutExpired as exc:
            status = RunStatus.TIMED_OUT
            stdout = self._as_text(exc.stdout)
            stderr = self._as_text(exc.stderr)
            error_message = f"Codex timed out after {config.timeout_seconds:g} seconds."

        duration = time.monotonic() - started
        paths.events.write_text(stdout, encoding="utf-8")
        paths.stderr.write_text(stderr, encoding="utf-8")
        final_response = self._read_response(paths.response)
        if status is RunStatus.SUCCEEDED and final_response is None:
            status = RunStatus.MISSING_FINAL_RESPONSE
            error_message = "Codex completed without writing a final response."

        result = CodexRunResult(
            status=status,
            final_response=final_response,
            exit_code=exit_code,
            duration_seconds=duration,
            paths=paths,
            error_message=error_message,
        )
        self._write_metadata(result, config, command)
        return result

    def _command(self, config: CodexRunConfig, response_path: Path, project_dir: Path) -> list[str]:
        command = [
            self.executable,
            "exec",
            "--json",
            # ``exec`` in current Codex CLI releases accepts the policy through
            # its configuration override (the interactive-only flag is rejected).
            "--config",
            'approval_policy="never"',
            "--sandbox",
            config.sandbox,
            "--cd",
            str(project_dir),
            "--output-last-message",
            str(response_path),
        ]
        if config.model is not None:
            command.extend(["--model", config.model])
        command.append("-")
        return command

    @staticmethod
    def _read_response(response_path: Path) -> str | None:
        if not response_path.is_file():
            return None
        response = response_path.read_text(encoding="utf-8", errors="replace")
        return response if response.strip() else None

    @staticmethod
    def _as_text(value: str | bytes | None) -> str:
        if value is None:
            return ""
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value

    @staticmethod
    def _run_id() -> str:
        return f"{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _write_metadata(result: CodexRunResult, config: CodexRunConfig, command: Sequence[str]) -> None:
        metadata = {
            "status": result.status,
            "exit_code": result.exit_code,
            "duration_seconds": result.duration_seconds,
            "error_message": result.error_message,
            "sandbox": config.sandbox,
            "timeout_seconds": config.timeout_seconds,
            "model": config.model,
            "project_dir": str(config.project_dir.resolve()),
            "command": list(command),
            "files": {
                "prompt": result.paths.prompt.name,
                "events": result.paths.events.name,
                "stderr": result.paths.stderr.name,
                "response": result.paths.response.name,
            },
        }
        result.paths.metadata.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
