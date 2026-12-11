from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.codex_client import CodexClient
from devloop.models import RunStatus


class CodexClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name) / "project"
        self.project.mkdir()
        self.runs = self.project / "runs"
        self.client = CodexClient(executable="fake-codex")
        self.schema = {
            "type": "object",
            "properties": {"status": {"type": "string"}},
            "required": ["status"],
            "additionalProperties": False,
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_success_sends_prompt_via_stdin_and_persists_logs(self) -> None:
        def fake_run(command, **kwargs):
            response_path = Path(command[command.index("--output-last-message") + 1])
            response_path.write_text("DEVLOOP_OK\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, '{"type":"item.completed"}\n', "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run) as run:
            result = self.client.run("say hi", self.project, sandbox="read-only", runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.SUCCEEDED)
        self.assertEqual(result.final_response, "DEVLOOP_OK\n")
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["input"], "say hi")
        self.assertTrue(kwargs["text"])
        command = run.call_args.args[0]
        self.assertIn("--json", command)
        self.assertEqual(command[-1], "-")
        self.assertEqual(command[command.index("--config") + 1], 'approval_policy="never"')
        self.assertEqual(result.paths.prompt.read_text(encoding="utf-8"), "say hi")
        self.assertIn("item.completed", result.paths.events.read_text(encoding="utf-8"))
        metadata = json.loads(result.paths.metadata.read_text(encoding="utf-8"))
        self.assertEqual(metadata["status"], "succeeded")
        self.assertNotIn("environment", metadata)

    def test_nonzero_exit_is_codex_error(self) -> None:
        with patch(
            "devloop.codex_client.subprocess.run",
            return_value=subprocess.CompletedProcess(["fake-codex"], 7, "event\n", "failed\n"),
        ):
            result = self.client.run("test", self.project, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.CODEX_ERROR)
        self.assertEqual(result.exit_code, 7)
        self.assertIn("failed", result.paths.stderr.read_text(encoding="utf-8"))

    def test_timeout_is_recorded(self) -> None:
        timeout = subprocess.TimeoutExpired(["fake-codex"], 2, output=b"partial\n", stderr=b"slow\n")
        with patch("devloop.codex_client.subprocess.run", side_effect=timeout):
            result = self.client.run("test", self.project, timeout_seconds=2, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.TIMED_OUT)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.paths.events.read_text(encoding="utf-8"), "partial\n")
        self.assertEqual(result.paths.stderr.read_text(encoding="utf-8"), "slow\n")

    def test_missing_executable_is_recorded(self) -> None:
        with patch("devloop.codex_client.subprocess.run", side_effect=FileNotFoundError):
            result = self.client.run("test", self.project, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.EXECUTABLE_NOT_FOUND)
        self.assertTrue(result.paths.metadata.is_file())

    def test_missing_response_is_reported(self) -> None:
        with patch(
            "devloop.codex_client.subprocess.run",
            return_value=subprocess.CompletedProcess(["fake-codex"], 0, "event\n", ""),
        ):
            result = self.client.run("test", self.project, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.MISSING_FINAL_RESPONSE)

    def test_valid_structured_response_is_parsed_validated_and_persisted(self) -> None:
        def fake_run(command, **kwargs):
            response_path = Path(command[command.index("--output-last-message") + 1])
            response_path.write_text('{"status": "ok"}\n', encoding="utf-8")
            events = (
                '{"type":"thread.started","thread_id":"thread-123"}\n'
                '{"type":"turn.completed","usage":{"input_tokens":12,'
                '"cached_input_tokens":5,"cache_write_input_tokens":2,'
                '"output_tokens":3,"reasoning_output_tokens":1}}\n'
            )
            return subprocess.CompletedProcess(command, 0, events, "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run) as run:
            result = self.client.run("json", self.project, runs_dir=self.runs, output_schema=self.schema)

        command = run.call_args.args[0]
        schema_path = Path(command[command.index("--output-schema") + 1])
        self.assertEqual(result.status, RunStatus.SUCCEEDED)
        self.assertEqual(result.structured_response, {"status": "ok"})
        self.assertEqual(schema_path, result.paths.output_schema)
        self.assertEqual(json.loads(schema_path.read_text(encoding="utf-8")), self.schema)
        self.assertEqual(result.thread_id, "thread-123")
        self.assertEqual(result.usage.input_tokens, 12)
        self.assertEqual(result.usage.cached_input_tokens, 5)
        self.assertEqual(result.usage.cache_write_input_tokens, 2)
        self.assertEqual(result.usage.output_tokens, 3)
        self.assertEqual(result.usage.reasoning_output_tokens, 1)
        metadata = json.loads(result.paths.metadata.read_text(encoding="utf-8"))
        self.assertEqual(metadata["thread_id"], "thread-123")
        self.assertEqual(metadata["usage"]["input_tokens"], 12)

    def test_malformed_structured_response_is_not_success(self) -> None:
        def fake_run(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text("{bad json", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run):
            result = self.client.run("json", self.project, runs_dir=self.runs, output_schema=self.schema)

        self.assertEqual(result.status, RunStatus.MALFORMED_STRUCTURED_RESPONSE)
        self.assertIsNone(result.structured_response)

    def test_schema_nonconforming_response_is_not_success(self) -> None:
        def fake_run(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text('{"status": 3}', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run):
            result = self.client.run("json", self.project, runs_dir=self.runs, output_schema=self.schema)

        self.assertEqual(result.status, RunStatus.STRUCTURED_RESPONSE_SCHEMA_VIOLATION)
        self.assertEqual(result.structured_response, {"status": 3})

    def test_invalid_schema_is_recorded_without_starting_codex(self) -> None:
        invalid_schema = {"type": 3}
        with patch("devloop.codex_client.subprocess.run") as run:
            result = self.client.run("json", self.project, runs_dir=self.runs, output_schema=invalid_schema)

        self.assertEqual(result.status, RunStatus.INVALID_OUTPUT_SCHEMA)
        self.assertIn("Invalid output schema", result.error_message)
        self.assertTrue(result.paths.metadata.is_file())
        run.assert_not_called()

    def test_no_schema_preserves_plain_text_behavior(self) -> None:
        def fake_run(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text("plain text", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run) as run:
            result = self.client.run("text", self.project, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.SUCCEEDED)
        self.assertEqual(result.final_response, "plain text")
        self.assertIsNone(result.structured_response)
        self.assertNotIn("--output-schema", run.call_args.args[0])

    def test_missing_usage_and_malformed_events_are_ignored(self) -> None:
        def fake_run(command, **kwargs):
            Path(command[command.index("--output-last-message") + 1]).write_text("text", encoding="utf-8")
            events = "not json\n{\"type\":\"turn.completed\",\"usage\":\"bad\"}\n"
            return subprocess.CompletedProcess(command, 0, events, "")

        with patch("devloop.codex_client.subprocess.run", side_effect=fake_run):
            result = self.client.run("text", self.project, runs_dir=self.runs)

        self.assertEqual(result.status, RunStatus.SUCCEEDED)
        self.assertEqual(result.usage.input_tokens, None)
        self.assertIsNone(result.thread_id)


if __name__ == "__main__":
    unittest.main()
