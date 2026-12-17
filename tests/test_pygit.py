"""Unit and workflow tests for pygit."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pygit import BlobObject, CommitObject, GitIndex, GitRepository, TagObject, TreeEntry, TreeObject


class TestPyGitCore(unittest.TestCase):
    def test_blob_tree_commit_tag_roundtrip(self) -> None:
        blob = BlobObject(b"hello\n")
        self.assertEqual(BlobObject.from_bytes(blob.to_bytes()), blob)

        tree = TreeObject(
            entries=[
                TreeEntry(mode="100644", name="b.txt", sha1="aa" * 20),
                TreeEntry(mode="40000", name="sub", sha1="bb" * 20),
                TreeEntry(mode="100644", name="a.txt", sha1="cc" * 20),
            ]
        )
        decoded = TreeObject.from_bytes(tree.to_bytes())
        self.assertEqual([e.name for e in decoded.entries], ["a.txt", "b.txt", "sub"])

        commit = CommitObject(
            tree="11" * 20,
            parents=["22" * 20],
            author="Tester <t@example.com> 1700000000 +0000",
            committer="Tester <t@example.com> 1700000000 +0000",
            message="Multi-line header test\n\nBody text\n",
        )
        parsed_commit = CommitObject.from_bytes(commit.to_bytes())
        self.assertEqual(parsed_commit.tree, "11" * 20)
        self.assertEqual(parsed_commit.parents, ["22" * 20])
        self.assertIn("Body text", parsed_commit.message)

        tag = TagObject("11" * 20, "commit", "v1.0", "Tester <t@example.com> 1700000000 +0000", "Release")
        self.assertEqual(TagObject.from_bytes(tag.to_bytes()).tag_name, "v1.0")

    def test_add_commit_branch_checkout_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root)
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("print('v1')\n", encoding="utf-8")
            (root / "notes.txt").write_text("first\n", encoding="utf-8")

            repo.add(["."])
            st1 = repo.status()
            self.assertEqual(st1.staged_new, ["notes.txt", "src/main.py"])
            c1 = repo.commit("Initial commit")

            repo.checkout("feature", create_branch=True)
            (root / "src" / "main.py").write_text("print('v2')\n", encoding="utf-8")
            self.assertIn("+print('v2')", repo.diff_worktree())
            repo.add(["src/main.py"])
            c2 = repo.commit("Feature update")
            self.assertNotEqual(c1, c2)

            repo.checkout("main")
            self.assertEqual((root / "src" / "main.py").read_text(encoding="utf-8"), "print('v1')\n")
            self.assertEqual(len(repo.log()), 1)

            tag_oid = repo.create_tag("v1.0", annotated=True, message="First release")
            self.assertEqual(repo.resolve_ref("v1.0"), c1)
            self.assertEqual(repo.cat_file(tag_oid, "-t"), "tag")


if __name__ == "__main__":
    unittest.main()
