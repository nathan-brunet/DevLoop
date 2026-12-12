from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.resume import PERSISTENCE_FORMAT_VERSION, ResumeManager
from devloop.run_state import RunStateStore, WorkflowStatus
from devloop.test_runner import project_fingerprint
from devloop.workspace import WorkspaceManager


class ResumeManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self._git(self.source, "init")
        self._git(self.source, "config", "user.email", "tests@example.invalid")
        self._git(self.source, "config", "user.name", "DevLoop Tests")
        (self.source / "app.py").write_text("value = 1\n", encoding="utf-8")
        self._git(self.source, "add", "app.py")
        self._git(self.source, "commit", "-m", "initial")
        self.workspace = WorkspaceManager(workspaces_dir=self.root / "workspaces").create(self.source, workspace_id="resume-case")
        self.runs = self.root / "runs"
        self.task = self.root / "TASK.md"
        self.task.write_text("# Task\n\n## Critères d'acceptation\n- works\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git(self, project: Path, *arguments: str) -> str:
        completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, capture_output=True, check=True)
        return completed.stdout.strip()

    def _workflow(self, phase: str = "implemented", *, next_step: str = "tests", expected_head: str | None = None):
        text = self.task.read_text(encoding="utf-8")
        config = {"persistence_format": PERSISTENCE_FORMAT_VERSION, "workflow_id": None,
                  "project": str(self.workspace.workspace_dir), "original_project_dir": str(self.source),
                  "workspace_mode": "worktree", "workspace_dir": str(self.workspace.workspace_dir),
                  "workspace_branch": self.workspace.workspace_branch, "workspace_id": self.workspace.workspace_id,
                  "base_commit": self.workspace.base_commit, "task": str(self.task), "test_preset": "python-unittest",
                  "max_corrections": 3, "agent_timeout_seconds": 10.0, "test_timeout_seconds": 10.0,
                  "run_timeout_seconds": 30.0, "developer_model": None, "reviewer_model": None,
                  "mode": "repair", "checkpoint": False}
        store = RunStateStore(self.runs, text, config)
        config["workflow_id"] = store.paths.run_dir.name
        store.update_config(config)
        state = {"persistence_format": PERSISTENCE_FORMAT_VERSION, "workflow_id": store.paths.run_dir.name,
                 "phase": phase, "current_step": phase, "last_completed_step": "developer", "next_step": next_step,
                 "iterations": 1, "corrections": 0, "expected_head": expected_head or self._git(self.workspace.workspace_dir, "rev-parse", "HEAD"),
                 "expected_fingerprint": project_fingerprint(self.workspace.workspace_dir), "task_sha256": __import__("hashlib").sha256(text.encode()).hexdigest(),
                 "protected_files": {}, "history": [], "pending_problems": []}
        store.save_state(state)
        return store, state

    def test_loads_verifiable_worktree_and_determines_next_step(self) -> None:
        store, _ = self._workflow()
        plan = ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        self.assertEqual(plan.next_step, "tests")
        self.assertEqual(plan.workspace.workspace_dir, self.workspace.workspace_dir)

    def test_determines_test_review_and_correction_resume_points(self) -> None:
        store, state = self._workflow("testing_running", next_step="review")
        self.assertEqual(ResumeManager(self.runs).inspect(store.paths.run_dir.name).next_step, "tests")
        state["phase"], state["next_step"] = "review_running", "review"
        state["last_test_report"] = {"stage": "tests", "status": "passed",
                                     "project_fingerprint": state["expected_fingerprint"]}
        store.save_state(state)
        self.assertEqual(ResumeManager(self.runs).inspect(store.paths.run_dir.name).next_step, "review")
        state["phase"], state["next_step"], state["pending_problems"] = "reviewed", "correction", ["REV-1: fix"]
        store.save_state(state)
        self.assertEqual(ResumeManager(self.runs).inspect(store.paths.run_dir.name).next_step, "correction")

    def test_refuses_direct_corrupt_terminal_and_partial_developer_states(self) -> None:
        store, state = self._workflow("implementation_running")
        with self.assertRaisesRegex(ValueError, "partial"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        state["phase"] = str(WorkflowStatus.SUCCEEDED)
        store.save_state(state)
        with self.assertRaisesRegex(ValueError, "terminal"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        store.paths.state.write_text("not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unable to read"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)

    def test_refuses_external_workspace_or_task_changes(self) -> None:
        store, _ = self._workflow()
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "workspace changed"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        (self.workspace.workspace_dir / "app.py").write_text("value = 1\n", encoding="utf-8")
        self.task.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "original task changed"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)

    def test_refuses_direct_lock_protected_and_correction_limit(self) -> None:
        store, state = self._workflow("reviewed", next_step="correction")
        state["protected_files"] = {"tests/test_existing.py": "missing"}
        store.save_state(state)
        with self.assertRaisesRegex(ValueError, "protected"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        state["protected_files"] = {}
        state["corrections"] = 3
        store.save_state(state)
        with self.assertRaisesRegex(ValueError, "correction limit"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        state["corrections"] = 0
        store.save_state(state)
        lock = self.runs / "locks" / (__import__("hashlib").sha256(str(self.source.resolve()).encode()).hexdigest() + ".lock")
        lock.parent.mkdir(exist_ok=True)
        lock.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "active"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)

    def test_recognizes_single_checkpoint_created_before_persistence(self) -> None:
        old_head = self._git(self.workspace.workspace_dir, "rev-parse", "HEAD")
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        self._git(self.workspace.workspace_dir, "add", "app.py")
        self._git(self.workspace.workspace_dir, "commit", "-m", "devloop: complete TASK\n\nWorkflow: PLACEHOLDER")
        store, state = self._workflow("checkpoint_intent", next_step="checkpoint", expected_head=old_head)
        message = self._git(self.workspace.workspace_dir, "log", "-1", "--format=%B")
        self._git(self.workspace.workspace_dir, "commit", "--amend", "-m", message.replace("PLACEHOLDER", store.paths.run_dir.name))
        state["expected_fingerprint"] = project_fingerprint(self.workspace.workspace_dir)
        state["last_reviewer_report"] = {"stage": "review", "report_status": "approved"}
        state["last_test_report"] = {"stage": "tests", "status": "passed",
                                     "project_fingerprint": state["expected_fingerprint"]}
        store.save_state(state)
        plan = ResumeManager(self.runs).inspect(store.paths.run_dir.name)
        self.assertEqual(plan.existing_checkpoint, self._git(self.workspace.workspace_dir, "rev-parse", "HEAD"))

    def test_refuses_checkpoint_resume_with_unconfirmed_docker_cleanup(self) -> None:
        store, state = self._workflow("checkpoint_intent", next_step="checkpoint")
        config = store.load_config(); config["test_backend"] = "docker"; store.update_config(config)
        state["last_reviewer_report"] = {"stage": "review", "report_status": "approved"}
        state["last_test_report"] = {"stage": "tests", "status": "passed", "backend": "docker",
            "image_identity": "sha256:image", "snapshot_fingerprint": "snapshot", "cleanup": "unconfirmed",
            "project_fingerprint": state["expected_fingerprint"]}
        store.save_state(state)
        with self.assertRaisesRegex(ValueError, "cleanup evidence"):
            ResumeManager(self.runs).inspect(store.paths.run_dir.name)


if __name__ == "__main__":
    unittest.main()
