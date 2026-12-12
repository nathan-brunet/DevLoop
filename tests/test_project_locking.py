from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from devloop.orchestrator import ProjectLock


class ProjectLockIntegrationTests(unittest.TestCase):
    """Use real Git metadata and a second interpreter, never a mocked lock."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init")
        self._git(self.repo, "config", "user.email", "tests@example.invalid")
        self._git(self.repo, "config", "user.name", "DevLoop Tests")
        (self.repo / "app.py").write_text("value = 1\n", encoding="utf-8")
        self._git(self.repo, "add", "app.py")
        self._git(self.repo, "commit", "-m", "initial")
        self.worktree = self.root / "worktree"
        self._git(self.repo, "worktree", "add", "-b", "test-lock", str(self.worktree))
        self.locks = self.root / "locks"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _git(self, repo: Path, *arguments: str) -> None:
        subprocess.run(["git", "-C", str(repo), *arguments], text=True, encoding="utf-8", capture_output=True, check=True)

    def test_worktree_lock_is_refused_in_another_process_and_released(self) -> None:
        code = (
            "from pathlib import Path; from devloop.orchestrator import ProjectLock; "
            "import sys; "
            "\ntry:\n with ProjectLock(Path(sys.argv[1]), Path(sys.argv[2])): pass\nexcept ValueError: sys.exit(7)"
        )
        with ProjectLock(self.locks, self.repo):
            blocked = subprocess.run([sys.executable, "-c", code, str(self.locks), str(self.worktree)], check=False)
            self.assertEqual(blocked.returncode, 7)
        released = subprocess.run([sys.executable, "-c", code, str(self.locks), str(self.worktree)], check=False)
        self.assertEqual(released.returncode, 0)

    def test_independent_repository_does_not_conflict(self) -> None:
        other = self.root / "other"
        other.mkdir()
        self._git(other, "init")
        with ProjectLock(self.locks, self.repo), ProjectLock(self.locks, other):
            self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
