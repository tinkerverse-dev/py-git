"""Bidirectional interoperability tests verifying pygit directly against system git."""

from __future__ import annotations

import os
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

    def test_pygit_repo_passes_git_fsck_strict_with_nested_dirs_exec_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root, default_branch="main")
            (root / "nested" / "dir").mkdir(parents=True)
            (root / "README.md").write_text("clean room git\n", encoding="utf-8")
            (root / "nested" / "dir" / "data.txt").write_text("alpha\nbeta\n", encoding="utf-8")
            script = root / "run.sh"
            script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            os.chmod(script, 0o755)

            repo.add(["README.md", "nested/dir/data.txt", "run.sh"])
            c1 = repo.commit(
                "Initial interop commit",
                author="Dev <dev@example.com> 1700000000 +0000",
                committer="Dev <dev@example.com> 1700000000 +0000",
            )

            (root / "README.md").write_text("clean room git v2\n", encoding="utf-8")
            repo.add(["README.md"])
            c2 = repo.commit(
                "Second commit",
                author="Dev <dev@example.com> 1700000010 +0000",
                committer="Dev <dev@example.com> 1700000010 +0000",
            )
            repo.create_tag("v0.1.0", annotated=True, message="Annotated tag")
            repo.create_tag("v0.0.1", target=c1, annotated=False)

            fsck = self._git(root, "fsck", "--full", "--strict")
            self.assertEqual(fsck.returncode, 0)

            log_out = self._git(root, "log", "--oneline").stdout
            self.assertIn(c2[:7], log_out)
            self.assertIn(c1[:7], log_out)

            status_out = self._git(root, "status", "--porcelain").stdout.strip()
            self.assertEqual(status_out, "")

            ls_out = self._git(root, "ls-tree", "-r", "HEAD").stdout
            self.assertIn("100755 blob", ls_out)
            self.assertIn("run.sh", ls_out)
            self.assertEqual(self._git(root, "rev-parse", "v0.1.0^{commit}").stdout.strip(), c2)
            self.assertEqual(self._git(root, "rev-parse", "v0.0.1").stdout.strip(), c1)

    def test_tree_directory_slash_sort_order_passes_git_fsck_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root)
            (root / "foo").mkdir()
            (root / "foo" / "inside.txt").write_text("dir entry\n", encoding="utf-8")
            (root / "foo-bar").write_text("hyphen comes before slash\n", encoding="utf-8")
            (root / "foo.txt").write_text("dot comes before slash\n", encoding="utf-8")
            (root / "foo0").write_text("digit comes after slash\n", encoding="utf-8")

            repo.add(["."])
            repo.commit(
                "Verify Git canonical tree sort order",
                author="Dev <dev@example.com> 1700000020 +0000",
                committer="Dev <dev@example.com> 1700000020 +0000",
            )
            # git fsck --strict rejects misordered tree entries!
            fsck = self._git(root, "fsck", "--full", "--strict")
            self.assertEqual(fsck.returncode, 0)

    def test_bidirectional_system_git_and_pygit_commits_and_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
            self._git(root, "config", "user.name", "Alice")
            self._git(root, "config", "user.email", "alice@example.com")
            (root / "sub").mkdir()
            (root / "hello.txt").write_text("from system git\n", encoding="utf-8")
            (root / "sub" / "mod.txt").write_text("sub v1\n", encoding="utf-8")
            self._git(root, "add", ".")
            self._git(root, "commit", "-m", "Commit from git binary")
            self._git(root, "branch", "side")

            pyrepo = GitRepository.discover(root)
            history = pyrepo.log()
            self.assertEqual(len(history), 1)
            self.assertIn("Commit from git binary", history[0][1].message)

            idx = GitIndex.load(pyrepo.index_path)
            self.assertIsNotNone(idx.get("hello.txt"))
            self.assertIsNotNone(idx.get("sub/mod.txt"))
            self.assertEqual(pyrepo.status().untracked, [])

            # Switch branch with pygit, add a second commit with pygit, verify with system git!
            pyrepo.checkout("side")
            (root / "hello.txt").write_text("updated by pygit\n", encoding="utf-8")
            pyrepo.add(["hello.txt"])
            c2 = pyrepo.commit(
                "Commit from pygit on side",
                author="Alice <alice@example.com> 1700000050 +0000",
                committer="Alice <alice@example.com> 1700000050 +0000",
            )

            fsck = self._git(root, "fsck", "--full", "--strict")
            self.assertEqual(fsck.returncode, 0)
            self.assertEqual(self._git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "side")
            self.assertEqual(self._git(root, "rev-parse", "HEAD").stdout.strip(), c2)
            self.assertEqual(self._git(root, "status", "--porcelain").stdout.strip(), "")

            # Switch back to main via system git and confirm pygit sees clean state
            self._git(root, "checkout", "main")
            self.assertEqual(pyrepo.active_branch_name(), "main")
            self.assertEqual((root / "hello.txt").read_text(encoding="utf-8"), "from system git\n")


    def test_non_ascii_filename_and_annotated_blob_tag_pass_git_fsck_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "utf8_blob_tag"
            repo = GitRepository.init(root)
            (root / "caf\u00e9.txt").write_text("bonjour\n", encoding="utf-8")
            blob_sha = repo.hash_object(root / "caf\u00e9.txt", write=True)
            repo.add(["caf\u00e9.txt"])
            repo.commit(
                "Add UTF-8 file",
                author="Alice <alice@example.com> 1700000100 +0000",
                committer="Alice <alice@example.com> 1700000100 +0000",
            )
            repo.create_tag("blob-v1", target=blob_sha, annotated=True, message="Tag directly on blob")

            fsck = self._git(root, "fsck", "--full", "--strict")
            self.assertEqual(fsck.returncode, 0, msg=fsck.stdout + fsck.stderr)
            self.assertEqual(repo.resolve_ref("blob-v1"), blob_sha)
            status = self._git(root, "status", "--porcelain")
            self.assertEqual(status.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
