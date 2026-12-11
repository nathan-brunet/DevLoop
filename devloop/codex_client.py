"""A file-backed client for Codex CLI's non-interactive JSONL interface."""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import threading

from jsonschema.validators import validator_for
from jsonschema.exceptions import SchemaError

from .config import CodexRunConfig, JsonValue
from .models import CodexEvent, CodexRunResult, CodexUsage, RunPaths, RunStatus


class CodexClient:
    """Run ``codex exec`` without a shell and retain an audit trail per run."""

    def __init__(self, executable: str | None = None, *, event_sink: Callable[[CodexEvent], None] | None = None) -> None:
        # The .cmd shim avoids PowerShell's script execution restrictions on Windows.
        self.executable = executable or ("codex.cmd" if os.name == "nt" else "codex")
        self._event_sink = event_sink

    def run(
        self,
        prompt: str,
        project_dir: Path | str,
        *,
        sandbox: str = "workspace-write",
        timeout_seconds: float = 300.0,
        model: str | None = None,
        reasoning_effort: str | None = None,
        runs_dir: Path | str | None = None,
        output_schema: Mapping[str, JsonValue] | None = None,
        event_sink: Callable[[CodexEvent], None] | None = None,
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
            reasoning_effort=reasoning_effort,
            runs_dir=Path(runs_dir) if runs_dir is not None else None,
            output_schema=output_schema,
        )
        return self._execute(config, event_sink or self._event_sink)

    def _execute(self, config: CodexRunConfig, event_sink: Callable[[CodexEvent], None] | None = None) -> CodexRunResult:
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
            output_schema=run_dir / "output_schema.json" if config.output_schema is not None else None,
        )
        paths.prompt.write_text(config.prompt, encoding="utf-8")

        schema, schema_error = self._prepare_schema(config.output_schema, paths.output_schema)
        if schema_error is not None:
            paths.events.write_text("", encoding="utf-8")
            paths.stderr.write_text("", encoding="utf-8")
            paths.response.write_text("", encoding="utf-8")
            result = CodexRunResult(
                status=RunStatus.INVALID_OUTPUT_SCHEMA,
                final_response=None,
                exit_code=None,
                duration_seconds=0.0,
                paths=paths,
                error_message=schema_error,
            )
            self._write_metadata(result, config, [])
            return result

        command = self._command(config, paths.response, project_dir, paths.output_schema)
        started = time.monotonic()
        exit_code: int | None = None
        stdout = ""
        stderr = ""
        status = RunStatus.SUCCEEDED
        error_message: str | None = None

        try:
            if event_sink is None:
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
            else:
                exit_code, stdout, stderr = self._stream(command, config, project_dir, paths.events, paths.stderr, event_sink)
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
        if event_sink is None:
            paths.events.write_text(stdout, encoding="utf-8")
            paths.stderr.write_text(stderr, encoding="utf-8")
        final_response = self._read_response(paths.response)
        usage, thread_id = self._usage_from_events(stdout)
        structured_response: JsonValue | None = None
        if status is RunStatus.SUCCEEDED and final_response is None:
            status = RunStatus.MISSING_FINAL_RESPONSE
            error_message = "Codex completed without writing a final response."
        elif status is RunStatus.SUCCEEDED and schema is not None:
            structured_response, response_error = self._validate_structured_response(final_response, schema)
            if response_error is not None:
                status, error_message = response_error

        result = CodexRunResult(
            status=status,
            final_response=final_response,
            exit_code=exit_code,
            duration_seconds=duration,
            paths=paths,
            error_message=error_message,
            structured_response=structured_response,
            usage=usage,
            thread_id=thread_id,
        )
        self._write_metadata(result, config, command)
        return result

    @staticmethod
    def _stream(command: list[str], config: CodexRunConfig, project: Path, events_path: Path, stderr_path: Path,
                sink: Callable[[CodexEvent], None]) -> tuple[int, str, str]:
        """Drain both pipes concurrently; notification failure never affects Codex."""
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", errors="replace", cwd=project)
        assert process.stdin and process.stdout and process.stderr
        process.stdin.write(config.prompt)
        process.stdin.close()
        out: list[str] = []
        err: list[str] = []
        def drain(handle: Any, target: list[str], path: Path, notify: bool) -> None:
            with path.open("a", encoding="utf-8") as saved:
                for line in iter(handle.readline, ""):
                    target.append(line); saved.write(line); saved.flush()
                    if notify:
                        CodexClient._notify(sink, line)
        threads = [threading.Thread(target=drain, args=(process.stdout, out, events_path, True)),
                   threading.Thread(target=drain, args=(process.stderr, err, stderr_path, False))]
        for thread in threads: thread.start()
        try:
            code = process.wait(timeout=config.timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill(); code = process.wait()
            raise subprocess.TimeoutExpired(command, config.timeout_seconds, "".join(out), "".join(err))
        finally:
            for thread in threads: thread.join()
        return code, "".join(out), "".join(err)

    @staticmethod
    def _notify(sink: Callable[[CodexEvent], None], line: str) -> None:
        try:
            payload = json.loads(line)
            if not isinstance(payload, dict): return
            event_type = payload.get("type")
            if not isinstance(event_type, str): return
            sink(CodexEvent(event_type, payload, line.rstrip("\r\n")))
        except (json.JSONDecodeError, TypeError, ValueError):
            return

    def _command(
        self,
        config: CodexRunConfig,
        response_path: Path,
        project_dir: Path,
        output_schema_path: Path | None,
    ) -> list[str]:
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
        if config.reasoning_effort is not None:
            command.extend(["--config", f'model_reasoning_effort="{config.reasoning_effort}"'])
        if output_schema_path is not None:
            command.extend(["--output-schema", str(output_schema_path)])
        command.append("-")
        return command

    @staticmethod
    def _prepare_schema(
        output_schema: Mapping[str, JsonValue] | None,
        schema_path: Path | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if output_schema is None:
            return None, None
        try:
            schema_json = json.dumps(output_schema, indent=2, sort_keys=True)
            schema = json.loads(schema_json)
            validator_for(schema).check_schema(schema)
        except (TypeError, ValueError, SchemaError) as exc:
            return None, f"Invalid output schema: {exc}"
        if schema_path is None:
            return None, "Invalid output schema: no schema artifact path was created."
        schema_path.write_text(f"{schema_json}\n", encoding="utf-8")
        return schema, None

    @staticmethod
    def _validate_structured_response(
        final_response: str,
        schema: dict[str, Any],
    ) -> tuple[JsonValue | None, tuple[RunStatus, str] | None]:
        try:
            response = json.loads(final_response)
        except json.JSONDecodeError as exc:
            return None, (RunStatus.MALFORMED_STRUCTURED_RESPONSE, f"Malformed JSON response: {exc.msg}.")
        errors = sorted(validator_for(schema)(schema).iter_errors(response), key=lambda error: list(error.path))
        if errors:
            return response, (
                RunStatus.STRUCTURED_RESPONSE_SCHEMA_VIOLATION,
                f"Structured response does not conform to the output schema: {errors[0].message}",
            )
        return response, None

    @staticmethod
    def _usage_from_events(events: str) -> tuple[CodexUsage, str | None]:
        """Read the final turn's counters without aggregating JSONL events."""
        thread_id: str | None = None
        final_usage: dict[str, Any] | None = None
        for line in events.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            candidate_thread_id = event.get("thread_id")
            if isinstance(candidate_thread_id, str):
                thread_id = candidate_thread_id
            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                final_usage = event["usage"]
        if final_usage is None:
            return CodexUsage(), thread_id
        return (
            CodexUsage(
                input_tokens=CodexClient._integer_or_none(final_usage.get("input_tokens")),
                cached_input_tokens=CodexClient._integer_or_none(final_usage.get("cached_input_tokens")),
                cache_write_input_tokens=CodexClient._integer_or_none(final_usage.get("cache_write_input_tokens")),
                output_tokens=CodexClient._integer_or_none(final_usage.get("output_tokens")),
                reasoning_output_tokens=CodexClient._integer_or_none(final_usage.get("reasoning_output_tokens")),
            ),
            thread_id,
        )

    @staticmethod
    def _integer_or_none(value: object) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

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
            "thread_id": result.thread_id,
            "usage": {
                "input_tokens": result.usage.input_tokens,
                "cached_input_tokens": result.usage.cached_input_tokens,
                "cache_write_input_tokens": result.usage.cache_write_input_tokens,
                "output_tokens": result.usage.output_tokens,
                "reasoning_output_tokens": result.usage.reasoning_output_tokens,
            },
            "sandbox": config.sandbox,
            "timeout_seconds": config.timeout_seconds,
            "model": config.model,
            "reasoning_effort": config.reasoning_effort,
            "project_dir": str(config.project_dir.resolve()),
            "command": list(command),
            "files": {
                "prompt": result.paths.prompt.name,
                "events": result.paths.events.name,
                "stderr": result.paths.stderr.name,
                "response": result.paths.response.name,
                "output_schema": result.paths.output_schema.name if result.paths.output_schema else None,
            },
        }
        result.paths.metadata.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
