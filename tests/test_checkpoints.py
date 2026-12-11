from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devloop.checkpoints import CheckpointManager, CheckpointStatus
from devloop.tasks import DevelopmentTask
from devloop.test_runner import TestStatus, project_fingerprint
from devloop.workspace import WorkspaceInfo, WorkspaceManager


class CheckpointManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self._git(self.project, "init")
        self._git(self.project, "config", "user.email", "test@example.invalid")
        self._git(self.project, "config", "user.name", "DevLoop Test")
        (self.project / "app.py").write_text("value = 1\n", encoding="utf-8")
        (self.project / "remove.py").write_text("obsolete = True\n", encoding="utf-8")
        (self.project / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        self._git(self.project, "add", "app.py", "remove.py", ".gitignore")
        self._git(self.project, "commit", "-m", "initial")
        self.workspace = WorkspaceManager(workspaces_dir=self.root / "workspaces").create(self.project, workspace_id="checkpoint")
        self.manager = CheckpointManager()
        self.task = DevelopmentTask("TASK-001", "Checkpoint", "Description", ("works",))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git(self, project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                              errors="replace", capture_output=True, check=True)

    def _create(self, **kwargs):
        return self.manager.create(self.workspace, self.task, expected_head=self.workspace.base_commit,
                                   approved_fingerprint=project_fingerprint(self.workspace.workspace_dir), corrections=1,
                                   tests_status=TestStatus.PASSED, reviewer_status="approved", workflow_id="wf-1", **kwargs)

    def test_creates_checkpoint_and_preserves_original_repository(self) -> None:
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        report = self._create()
        self.assertEqual(report.status, CheckpointStatus.CREATED)
        self.assertEqual(report.parent_commit, self.workspace.base_commit)
        self.assertIn("app.py", report.files)
        self.assertEqual(self._git(self.project, "rev-parse", "HEAD").stdout.strip(), self.workspace.base_commit)
        self.assertEqual((self.project / "app.py").read_text(encoding="utf-8"), "value = 1\n")
        self.assertTrue(report.message.startswith("devloop: complete TASK-001"))

    def test_no_changes_and_ignored_files_do_not_commit(self) -> None:
        (self.workspace.workspace_dir / "trace.ignored").write_text("ignored", encoding="utf-8")
        report = self._create()
        self.assertEqual(report.status, CheckpointStatus.NO_CHANGES)

    def test_new_files_and_deletions_are_committed(self) -> None:
        (self.workspace.workspace_dir / "new.py").write_text("new = True\n", encoding="utf-8")
        (self.workspace.workspace_dir / "remove.py").unlink()
        report = self._create()
        self.assertEqual(report.status, CheckpointStatus.CREATED)
        self.assertEqual(set(report.files), {"new.py", "remove.py"})

    def test_refuses_stale_head_fingerprint_branch_protected_or_sensitive_files(self) -> None:
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        report = self.manager.create(self.workspace, self.task, expected_head="bad", approved_fingerprint="bad",
                                     corrections=0, tests_status=TestStatus.PASSED, reviewer_status="approved")
        self.assertEqual(report.status, CheckpointStatus.FAILED)
        self.assertIn("HEAD", report.error_message)
        report = self._create(protected_files_modified=("tests/test_existing.py",))
        self.assertEqual(report.status, CheckpointStatus.FAILED)
        self.assertIn("protected", report.error_message)
        sensitive = self.workspace.workspace_dir / ".env"
        sensitive.write_text("TOKEN=x", encoding="utf-8")
        report = self._create()
        self.assertEqual(report.status, CheckpointStatus.FAILED)
        self.assertIn("sensitive", report.error_message)

    def test_refuses_unapproved_review_or_unexpected_branch_without_losing_work(self) -> None:
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        report = self.manager.create(self.workspace, self.task, expected_head=self.workspace.base_commit,
                                     approved_fingerprint=project_fingerprint(self.workspace.workspace_dir), corrections=0,
                                     tests_status=TestStatus.FAILED, reviewer_status="changes_required")
        self.assertEqual(report.status, CheckpointStatus.FAILED)

    def test_git_identity_or_commit_error_preserves_worktree_changes(self) -> None:
        (self.workspace.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        with patch.object(self.manager, "_commit", side_effect=ValueError("Git command failed: Author identity unknown")):
            report = self._create()
        self.assertEqual(report.status, CheckpointStatus.FAILED)
        self.assertIn("identity", report.error_message)
        self.assertEqual((self.workspace.workspace_dir / "app.py").read_text(encoding="utf-8"), "value = 2\n")
        self.assertEqual((self.workspace.workspace_dir / "app.py").read_text(encoding="utf-8"), "value = 2\n")
        wrong = WorkspaceInfo(self.workspace.workspace_id, self.workspace.original_project_dir,
                              self.workspace.workspace_dir, "main", self.workspace.base_commit)
        report = self.manager.create(wrong, self.task, expected_head=self.workspace.base_commit,
                                     approved_fingerprint=project_fingerprint(self.workspace.workspace_dir), corrections=0,
                                     tests_status=TestStatus.PASSED, reviewer_status="approved")
        self.assertEqual(report.status, CheckpointStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
