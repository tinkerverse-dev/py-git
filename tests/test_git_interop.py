"""Interoperability tests verifying pygit repositories directly against system git."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pygit import GitIndex, GitRepository


@unittest.skipUnless(shutil.which("git"), "system git binary required for interop verification")
class TestSystemGitInterop(unittest.TestCase):
    def _git(self, repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo_path), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_pygit_repo_passes_git_fsck_and_cat_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root, default_branch="main")
            (root / "nested" / "dir").mkdir(parents=True)
            (root / "README.md").write_text("clean room git\n", encoding="utf-8")
            (root / "nested" / "dir" / "data.txt").write_text("alpha\nbeta\n", encoding="utf-8")

            repo.add(["README.md", "nested/dir/data.txt"])
            c1 = repo.commit("Initial interop commit", author="Dev <dev@example.com> 1700000000 +0000", committer="Dev <dev@example.com> 1700000000 +0000")

            (root / "README.md").write_text("clean room git v2\n", encoding="utf-8")
            repo.add(["README.md"])
            c2 = repo.commit("Second commit", author="Dev <dev@example.com> 1700000010 +0000", committer="Dev <dev@example.com> 1700000010 +0000")
            repo.create_tag("v0.1.0", annotated=True, message="Annotated tag")

            fsck = self._git(root, "fsck", "--full", "--strict")
            self.assertEqual(fsck.returncode, 0)

            log_out = self._git(root, "log", "--oneline").stdout
            self.assertIn(c2[:7], log_out)
            self.assertIn(c1[:7], log_out)

            status_out = self._git(root, "status", "--porcelain").stdout.strip()
            self.assertEqual(status_out, "")

    def test_pygit_reads_repository_created_by_system_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
            self._git(root, "config", "user.name", "Alice")
            self._git(root, "config", "user.email", "alice@example.com")
            (root / "hello.txt").write_text("from system git\n", encoding="utf-8")
            self._git(root, "add", "hello.txt")
            self._git(root, "commit", "-m", "Commit from git binary")

            pyrepo = GitRepository.discover(root)
            history = pyrepo.log()
            self.assertEqual(len(history), 1)
            self.assertIn("Commit from git binary", history[0][1].message)

            idx = GitIndex.load(pyrepo.index_path)
            self.assertIsNotNone(idx.get("hello.txt"))
            self.assertEqual(pyrepo.status().untracked, [])


if __name__ == "__main__":
    unittest.main()
