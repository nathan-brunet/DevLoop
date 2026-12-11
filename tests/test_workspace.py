from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devloop.agents.developer import validate_git_target_project
from devloop.workspace import WorkspaceManager


class WorkspaceManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self._git("init")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "DevLoop Test")
        (self.project / "app.py").write_text("value = 1\n", encoding="utf-8")
        self._git("add", "app.py")
        self._git("commit", "-m", "initial")
        self.manager = WorkspaceManager(workspaces_dir=self.root / "workspaces")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git(self, *arguments: str | Path) -> subprocess.CompletedProcess[str]:
        command = ["git", "-C", str(self.project), *map(str, arguments)]
        return subprocess.run(command, text=True, encoding="utf-8", errors="replace", capture_output=True, check=True)

    def test_creates_branch_backed_worktree_at_base_commit(self) -> None:
        base = self._git("rev-parse", "HEAD").stdout.strip()
        info = self.manager.create(self.project, workspace_id="test-one")
        self.assertEqual(info.base_commit, base)
        self.assertTrue((info.workspace_dir / ".git").is_file())
        self.assertEqual(self._git_at(info.workspace_dir, "rev-parse", "HEAD"), base)
        self.assertEqual(self._git_at(info.workspace_dir, "branch", "--show-current"), "devloop/test-one")
        self.assertEqual(validate_git_target_project(info.workspace_dir, require_clean=True), info.workspace_dir)

    def test_changes_are_isolated_and_workspace_is_retained(self) -> None:
        info = self.manager.create(self.project, workspace_id="isolation")
        (info.workspace_dir / "app.py").write_text("value = 2\n", encoding="utf-8")
        self.assertEqual((self.project / "app.py").read_text(encoding="utf-8"), "value = 1\n")
        self.assertTrue(info.workspace_dir.is_dir())

    def test_rejects_dirty_source_existing_destination_and_branch(self) -> None:
        (self.project / "dirty.txt").write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            self.manager.create(self.project, workspace_id="dirty")
        (self.project / "dirty.txt").unlink()
        destination = self.root / "workspaces" / "exists"
        destination.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "destination already exists"):
            self.manager.create(self.project, workspace_id="exists")
        self._git("branch", "devloop/existing")
        with self.assertRaisesRegex(ValueError, "branch already exists"):
            self.manager.create(self.project, workspace_id="existing")

    def test_rejects_destination_inside_source_and_devloop_repository(self) -> None:
        manager = WorkspaceManager(workspaces_dir=self.project / "nested-workspaces")
        with self.assertRaisesRegex(ValueError, "inside the original"):
            manager.create(self.project, workspace_id="nested")
        with self.assertRaisesRegex(ValueError, "DevLoop itself"):
            self.manager.create(Path(__file__).resolve().parents[1], workspace_id="devloop")

    @staticmethod
    def _git_at(project: Path, *arguments: str) -> str:
        completed = subprocess.run(["git", "-C", str(project), *arguments], text=True, encoding="utf-8",
                                   errors="replace", capture_output=True, check=True)
        return completed.stdout.strip()


if __name__ == "__main__":
    unittest.main()
