"""Granular unit, edge-case, negative, security, and CLI tests for pygit."""

from __future__ import annotations

import hashlib
import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pygit import (
    BlobObject,
    CommitObject,
    GitIndex,
    GitRepository,
    IndexEntry,
    ObjectStore,
    TagObject,
    TreeEntry,
    TreeObject,
    hash_raw_object,
)
from pygit.cli import main as cli_main
from pygit.object_store import frame_object, split_framed_object


class TestObjectStoreAndCodecs(unittest.TestCase):
    def test_empty_blob_matches_canonical_git_sha1(self) -> None:
        self.assertEqual(
            hash_raw_object("blob", b""),
            "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
        )
        self.assertEqual(
            hash_raw_object("blob", b"what is up, doc?"),
            "bd9dbf5aae1a3862dd1526723246b20206e5fc37",
        )

    def test_object_store_write_read_and_prefix_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ObjectStore(Path(tmp) / ".git")
            oid = store.write_raw("blob", b"hello store\n")
            self.assertTrue(store.exists(oid))
            self.assertEqual(store.read_raw(oid), ("blob", b"hello store\n"))
            self.assertEqual(store.read_raw(oid[:7]), ("blob", b"hello store\n"))
            self.assertEqual(store.resolve_prefix(oid[:4]), oid)

            with self.assertRaises(ValueError):
                store.resolve_prefix(oid[:3])
            with self.assertRaises(ValueError):
                store.resolve_prefix("../evil")
            with self.assertRaises(ValueError):
                store.resolve_prefix("zzzz1234")
            with self.assertRaises(FileNotFoundError):
                store.resolve_prefix("deadbeef")

            # Force prefix ambiguity by placing a second loose object in the same 2-byte bucket.
            fake_sibling = oid[:2] + oid[2:6] + ("0" * 34)
            if fake_sibling == oid:
                fake_sibling = oid[:2] + oid[2:6] + ("1" * 34)
            sibling_path = store.objects_dir / fake_sibling[:2] / fake_sibling[2:]
            sibling_path.write_bytes(b"placeholder")
            with self.assertRaises(ValueError):
                store.resolve_prefix(oid[:6])

    def test_object_store_rejects_corrupt_zlib_digest_and_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ObjectStore(Path(tmp) / ".git")
            oid = store.write_raw("blob", b"integrity check")
            obj_path = store.objects_dir / oid[:2] / oid[2:]

            # 1. Corrupt zlib stream
            obj_path.write_bytes(b"not-a-zlib-stream")
            with self.assertRaises(ValueError):
                store.read_raw(oid)

            # 2. Valid zlib framing but wrong SHA-1 content for that object path
            obj_path.write_bytes(zlib.compress(frame_object("blob", b"tampered content")))
            with self.assertRaises(ValueError):
                store.read_raw(oid)

        # 3. Direct framing parser rejections
        for bad_raw in (
            b"blob 5no-nul",
            b"blob5\x00hello",
            b"unknown 5\x00hello",
            b"blob -1\x00",
            b"blob +5\x00hello",
            b"blob 10\x00short",
            b"\xff\xfe 1\x00a",
        ):
            with self.assertRaises(ValueError):
                split_framed_object(bad_raw)

        with self.assertRaises(ValueError):
            frame_object("invalid", b"data")

    def test_tree_directory_sorting_and_malformed_tree_rejection(self) -> None:
        # Git sorts directory 'foo' as 'foo/' (ASCII 47), after 'foo-' (45) and 'foo.' (46)
        tree = TreeObject(
            entries=[
                TreeEntry(mode="040000", name="foo", sha1="aa" * 20),
                TreeEntry(mode="100644", name="foo.txt", sha1="bb" * 20),
                TreeEntry(mode="100644", name="foo-bar", sha1="cc" * 20),
                TreeEntry(mode="100644", name="foo0", sha1="dd" * 20),
            ]
        )
        decoded = TreeObject.from_bytes(tree.to_bytes())
        self.assertEqual([e.name for e in decoded.entries], ["foo-bar", "foo.txt", "foo", "foo0"])
        self.assertEqual(decoded.entries[2].mode, "40000")

        # Reject unsafe or malformed tree entries
        for bad_name in ("", ".", "..", ".git", "a/b", "a\\b"):
            with self.assertRaises(ValueError):
                TreeObject([TreeEntry(mode="100644", name=bad_name, sha1="11" * 20)]).to_bytes()
        with self.assertRaises(ValueError):
            TreeObject.from_bytes(b"100644 ..\x00" + b"\x11" * 20)
        with self.assertRaises(ValueError):
            TreeObject.from_bytes(b"100644 truncated\x00" + b"\x11" * 10)
        with self.assertRaises(ValueError):
            TreeObject.from_bytes(b"999999 badmode\x00" + b"\x11" * 20)

    def test_commit_and_tag_codecs_including_merge_and_multiline_headers(self) -> None:
        blob = BlobObject(b"hello\n")
        self.assertEqual(BlobObject.from_bytes(blob.to_bytes()), blob)

        commit = CommitObject(
            tree="11" * 20,
            parents=["22" * 20, "33" * 20],
            author="Tester <t@example.com> 1700000000 +0000",
            committer="Tester <t@example.com> 1700000000 +0000",
            message="Merge branch 'feature'\n\nLine 2\n",
        )
        parsed = CommitObject.from_bytes(commit.to_bytes())
        self.assertEqual(parsed.tree, "11" * 20)
        self.assertEqual(parsed.parents, ["22" * 20, "33" * 20])
        self.assertIn("Line 2", parsed.message)

        with self.assertRaises(ValueError):
            CommitObject.from_bytes(b"author only\n\nmsg\n")

        tag = TagObject("11" * 20, "commit", "v1.0", "Tester <t@example.com> 1700000000 +0000", "Release")
        parsed_tag = TagObject.from_bytes(tag.to_bytes())
        self.assertEqual(parsed_tag.tag_name, "v1.0")
        self.assertEqual(parsed_tag.object_sha, "11" * 20)

        with self.assertRaises(ValueError):
            TagObject.from_bytes(b"object notasha\ntype commit\ntag v1\n\nmsg\n")


class TestGitIndexDIRCv2(unittest.TestCase):
    def _make_entry(self, path: str, sha1: str = "ab" * 20) -> IndexEntry:
        return IndexEntry(
            ctime_s=1700000000,
            ctime_ns=123,
            mtime_s=1700000001,
            mtime_ns=456,
            dev=1,
            ino=2,
            mode=0o100644,
            uid=501,
            gid=20,
            file_size=42,
            sha1=sha1,
            flags=len(path.encode("utf-8")),
            path=path,
        )

    def test_index_sorting_padding_and_empty_roundtrip(self) -> None:
        empty = GitIndex()
        raw_empty = empty.to_bytes()
        self.assertEqual(len(raw_empty), 32)
        self.assertEqual(GitIndex.from_bytes(raw_empty).entries(), [])

        idx = GitIndex()
        # Exercise path lengths 1..20 so every 8-byte padding remainder (0..7) is verified.
        paths = [f"{'a' * n}" for n in range(1, 21)] + ["z/file.txt", "a/nested.txt", "M/upper.txt"]
        for p in reversed(paths):
            idx.add(self._make_entry(p))

        blob = idx.to_bytes()
        reloaded = GitIndex.from_bytes(blob)
        expected_order = sorted(paths, key=lambda s: s.encode("utf-8"))
        self.assertEqual([e.path for e in reloaded.entries()], expected_order)
        self.assertEqual(reloaded.get("z/file.txt").sha1, "ab" * 20)
        reloaded.remove("z/file.txt")
        self.assertIsNone(reloaded.get("z/file.txt"))

    def test_index_rejects_corrupt_checksum_header_truncation_and_unsafe_paths(self) -> None:
        idx = GitIndex([self._make_entry("safe.txt")])
        valid = bytearray(idx.to_bytes())

        # Corrupted trailer checksum
        bad_chk = bytearray(valid)
        bad_chk[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            GitIndex.from_bytes(bytes(bad_chk))

        # Short file
        with self.assertRaises(ValueError):
            GitIndex.from_bytes(b"DIRC" + b"\x00" * 10)

        # Bad signature with valid SHA-1 trailer
        bad_sig_body = struct.pack(">4sII", b"NOPE", 2, 0)
        with self.assertRaises(ValueError):
            GitIndex.from_bytes(bad_sig_body + hashlib.sha1(bad_sig_body).digest())

        # Unsupported version 4 with valid SHA-1 trailer
        bad_ver_body = struct.pack(">4sII", b"DIRC", 4, 0)
        with self.assertRaises(ValueError):
            GitIndex.from_bytes(bad_ver_body + hashlib.sha1(bad_ver_body).digest())

        # Declared count=2 but truncated entry body
        trunc_body = struct.pack(">4sII", b"DIRC", 2, 2) + b"\x00" * 16
        with self.assertRaises(ValueError):
            GitIndex.from_bytes(trunc_body + hashlib.sha1(trunc_body).digest())

        # Unsafe paths rejected
        for bad_path in ("../escape.txt", ".git/config", "/abs/path", ""):
            with self.assertRaises(ValueError):
                GitIndex([self._make_entry(bad_path)])


class TestGitRepositoryWorkflowAndGuards(unittest.TestCase):
    def test_status_log_branch_ls_tree_show_ref_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root, default_branch="main")
            self.assertEqual(repo.log(), [])

            # Empty index / empty message rejected
            with self.assertRaises(ValueError):
                repo.commit("Nothing staged")

            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
            (root / "README.txt").write_text("hello\n", encoding="utf-8")

            self.assertEqual(repo.status().untracked, ["README.txt", "src/app.py"])
            repo.add(["."])
            st = repo.status()
            self.assertEqual(st.staged_new, ["README.txt", "src/app.py"])
            self.assertEqual(st.untracked, [])

            with self.assertRaises(ValueError):
                repo.commit("   ")

            c1 = repo.commit("Initial commit")
            self.assertEqual(len(repo.log()), 1)

            # Modify file -> unstaged_modified & diff
            (root / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
            self.assertEqual(repo.status().unstaged_modified, ["src/app.py"])
            self.assertIn("+print('v2')", repo.diff_worktree())

            # Delete file -> unstaged_deleted
            (root / "README.txt").unlink()
            self.assertEqual(repo.status().unstaged_deleted, ["README.txt"])
            (root / "README.txt").write_text("hello\n", encoding="utf-8")

            repo.add(["src/app.py"])
            self.assertEqual(repo.status().staged_modified, ["src/app.py"])
            c2 = repo.commit("Second commit")
            self.assertEqual([oid for oid, _ in repo.log(max_count=1)], [c2])
            self.assertEqual([oid for oid, _ in repo.log(max_count=5)], [c2, c1])

            # ls-tree flat & recursive
            flat_entries = repo.ls_tree("HEAD", recursive=False)
            self.assertEqual([(k, p) for _, k, _, p in flat_entries], [("blob", "README.txt"), ("tree", "src")])
            rec_entries = repo.ls_tree("HEAD", recursive=True)
            self.assertEqual([p for _, _, _, p in rec_entries], ["README.txt", "src/app.py"])

            # Tags: lightweight + annotated + duplicate rejection + show-ref
            lw = repo.create_tag("v0.1", target=c1, annotated=False)
            self.assertEqual(lw, c1)
            ann = repo.create_tag("v0.2", target="HEAD", annotated=True, message="Second release")
            self.assertEqual(repo.cat_file(ann, "-t"), "tag")
            self.assertEqual(repo.resolve_ref("v0.2"), c2)
            self.assertEqual(repo.list_tags(), ["v0.1", "v0.2"])
            with self.assertRaises(FileExistsError):
                repo.create_tag("v0.2")

            refs = dict((ref_name, sha) for sha, ref_name in repo.show_ref())
            self.assertEqual(refs["refs/heads/main"], c2)
            self.assertEqual(refs["refs/tags/v0.1"], c1)
            self.assertEqual(refs["refs/tags/v0.2"], ann)

    def test_dirty_checkout_guard_force_and_detached_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = GitRepository.init(root)
            (root / "a.txt").write_text("v1\n", encoding="utf-8")
            repo.add(["a.txt"])
            c1 = repo.commit("c1")

            repo.checkout("feature", create_branch=True)
            (root / "a.txt").write_text("v2\n", encoding="utf-8")
            (root / "only_feature.txt").write_text("extra\n", encoding="utf-8")
            repo.add(["."])
            c2 = repo.commit("c2")

            # Unstaged edit blocks checkout without force
            (root / "a.txt").write_text("dirty edit\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                repo.checkout("main")
            self.assertEqual(repo.active_branch_name(), "feature")
            self.assertEqual((root / "a.txt").read_text(encoding="utf-8"), "dirty edit\n")

            # Force checkout discards dirty edit and removes feature-only file
            repo.checkout("main", force=True)
            self.assertEqual(repo.active_branch_name(), "main")
            self.assertEqual((root / "a.txt").read_text(encoding="utf-8"), "v1\n")
            self.assertFalse((root / "only_feature.txt").exists())

            # Untracked file collision blocks checkout to feature
            (root / "only_feature.txt").write_text("untracked local\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                repo.checkout("feature")
            (root / "only_feature.txt").unlink()

            # Detached HEAD checkout by abbreviated SHA and commit on detached HEAD
            repo.checkout(c2[:7])
            self.assertTrue(repo.active_branch_name().startswith("detached@"))
            self.assertEqual(repo.list_branches(), [("feature", False), ("main", False)])
            (root / "detached.txt").write_text("orphan\n", encoding="utf-8")
            repo.add(["detached.txt"])
            c3 = repo.commit("detached commit")
            self.assertEqual(repo.head_commit_sha(), c3)
            self.assertEqual(repo.resolve_ref("feature"), c2)
            self.assertEqual(repo.resolve_ref("main"), c1)

    def test_path_traversal_and_ref_injection_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repo"
            sibling_dir = base / "repo2"
            sibling_dir.mkdir()
            (sibling_dir / "secret.txt").write_text("outside\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                GitRepository.init(repo_dir, default_branch="../../evil")

            repo = GitRepository.init(repo_dir)
            (repo_dir / "ok.txt").write_text("ok\n", encoding="utf-8")
            repo.add(["ok.txt"])
            repo.commit("init")

            # Reject sibling prefix path (repo2 starts with str(repo)) and parent traversal
            with self.assertRaises(ValueError):
                repo.add(["../repo2/secret.txt"])
            with self.assertRaises(ValueError):
                repo.add([".git/config"])

            # Reject branch and tag ref traversal
            for bad_ref in ("../escape", "a/../b", ".hidden", "foo.lock", "bad name", ""):
                with self.assertRaises(ValueError):
                    repo.create_branch(bad_ref)
                with self.assertRaises(ValueError):
                    repo.create_tag(bad_ref)

            # Reject resolve_ref traversal outside .git
            with self.assertRaises(ValueError):
                repo.resolve_ref("../../repo2/secret.txt")

            # Inject a crafted loose tree object containing '../escape.txt' and verify checkout blocks it
            blob_oid = repo.store.write_raw("blob", b"pwned")
            bad_tree_payload = b"100644 ../escape.txt\x00" + bytes.fromhex(blob_oid)
            bad_tree_oid = repo.store.write_raw("tree", bad_tree_payload)
            bad_commit = CommitObject(
                tree=bad_tree_oid,
                parents=[],
                author="Evil <e@example.com> 1700000000 +0000",
                committer="Evil <e@example.com> 1700000000 +0000",
                message="malicious tree",
            )
            bad_commit_oid = repo.store.write_raw("commit", bad_commit.to_bytes())
            with self.assertRaises(ValueError):
                repo.checkout(bad_commit_oid, force=True)
            self.assertFalse((base / "escape.txt").exists())

    def test_cli_end_to_end_and_error_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cli_repo"
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = cli_main(["init", str(root)])
            self.assertEqual(rc, 0)
            self.assertIn("Initialized empty Git repository", buf_out.getvalue())

            (root / "hello.txt").write_text("hi cli\n", encoding="utf-8")
            orig_cwd = Path.cwd()
            try:
                os.chdir(root)
                # Commit before add -> clean exit code 1 with error on stderr
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc_fail = cli_main(["commit", "-m", "empty"])
                self.assertEqual(rc_fail, 1)
                self.assertIn("error:", err_buf.getvalue())

                # hash-object, add, commit, status, log, ls-tree, tag, show-ref
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli_main(["hash-object", "-w", "hello.txt"]), 0)
                    self.assertEqual(cli_main(["add", "hello.txt"]), 0)
                    self.assertEqual(cli_main(["commit", "-m", "CLI commit"]), 0)
                    self.assertEqual(cli_main(["status"]), 0)
                    self.assertEqual(cli_main(["log", "-n", "5"]), 0)
                    self.assertEqual(cli_main(["ls-tree", "-r", "HEAD"]), 0)
                    self.assertEqual(cli_main(["tag", "v1.0"]), 0)
                    self.assertEqual(cli_main(["show-ref"]), 0)
                text = out.getvalue()
                self.assertIn("CLI commit", text)
                self.assertIn("hello.txt", text)
                self.assertIn("refs/tags/v1.0", text)
            finally:
                os.chdir(orig_cwd)

            # Subprocess CLI smoke outside any git repo returns exit code 1
            empty_dir = Path(tmp) / "no_git"
            empty_dir.mkdir()
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            proc = subprocess.run(
                [sys.executable, "-m", "pygit.cli", "status"],
                cwd=empty_dir,
                env={**os.environ, "PYTHONPATH": src_dir},
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("error:", proc.stderr)


    def test_symlink_escape_prefix_collisions_v3_flags_dup_tree_and_ref_isolation(self) -> None:
        # DIRC v3 extended flag bit (0x4000) must be cleared when re-serializing to DIRC v2
        import hashlib as _hl
        import struct as _st

        name = b"a.txt"
        sha = bytes.fromhex("e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")
        hdr = _st.pack(">4sII", b"DIRC", 3, 1)
        fixed = _st.pack(">IIIIIIIIII20sH", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0, sha, 0x4000 | len(name))
        raw_entry = fixed + b"\x00\x00" + name + b"\x00"
        pad = (8 - (len(raw_entry) % 8)) % 8
        body = hdr + raw_entry + (b"\x00" * pad)
        idx_v3 = GitIndex.from_bytes(body + _hl.sha1(body).digest())
        out_v2 = idx_v3.to_bytes()
        v2_flags = _st.unpack_from(">H", out_v2, 12 + 60)[0]
        self.assertEqual(v2_flags & 0x4000, 0)

        # TreeObject rejects duplicate entry names on both encode and decode
        dup_tree = TreeObject(
            entries=[
                TreeEntry("100644", "dup.txt", "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"),
                TreeEntry("100644", "dup.txt", "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"),
            ]
        )
        with self.assertRaises(ValueError):
            dup_tree.to_bytes()
        dup_wire = b"100644 dup.txt\x00" + sha + b"100644 dup.txt\x00" + sha
        with self.assertRaises(ValueError):
            TreeObject.from_bytes(dup_wire)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "outside.txt"
            secret.write_text("SECRET\n", encoding="utf-8")

            # Symlinks inside subdirectories escaping worktree or pointing to .git/config must be blocked
            r1_dir = base / "r1"
            r1 = GitRepository.init(r1_dir)
            (r1_dir / "sub").mkdir()
            (r1_dir / "sub" / "leak.txt").symlink_to(secret)
            with self.assertRaises(ValueError):
                r1.add(["."])
            self.assertEqual(r1.status().untracked, [])

            (r1_dir / "sub" / "leak.txt").unlink()
            (r1_dir / "sub" / "cfg.txt").symlink_to(r1_dir / ".git" / "config")
            with self.assertRaises(ValueError):
                r1.add(["."])
            self.assertEqual(r1.status().untracked, [])

            # Untracked file/directory prefix collisions blocked cleanly without deleting tracked files
            r2_dir = base / "r2"
            r2 = GitRepository.init(r2_dir)
            (r2_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
            r2.add(["keep.txt"])
            r2.commit("base")

            r2.checkout("dir-branch", create_branch=True)
            (r2_dir / "foo").mkdir()
            (r2_dir / "foo" / "bar.txt").write_text("nested\n", encoding="utf-8")
            r2.add(["foo/bar.txt"])
            r2.commit("add foo/bar.txt")

            r2.checkout("main")
            (r2_dir / "foo").write_text("untracked file\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                r2.checkout("dir-branch")
            self.assertTrue((r2_dir / "keep.txt").is_file())
            self.assertTrue((r2_dir / "foo").is_file())
            # Force checkout clears colliding untracked file and materializes foo/bar.txt
            r2.checkout("dir-branch", force=True)
            self.assertTrue((r2_dir / "foo" / "bar.txt").is_file())

            # Reverse collision: untracked file inside foo/ colliding with tracked file foo
            r2.checkout("main")
            r2.checkout("file-branch", create_branch=True)
            (r2_dir / "foo").write_text("tracked file\n", encoding="utf-8")
            r2.add(["foo"])
            r2.commit("add tracked file foo")
            r2.checkout("main")
            (r2_dir / "foo").mkdir()
            (r2_dir / "foo" / "u.txt").write_text("untracked\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                r2.checkout("file-branch")
            self.assertTrue((r2_dir / "foo" / "u.txt").is_file())
            r2.checkout("file-branch", force=True)
            self.assertTrue((r2_dir / "foo").is_file())

            # checkout("sub/../main") must be rejected and not corrupt HEAD
            with self.assertRaises(ValueError):
                r2.checkout("sub/../main")
            self.assertEqual((r2_dir / ".git" / "HEAD").read_text(encoding="utf-8").strip(), "ref: refs/heads/file-branch")

            # resolve_ref("config") must never read or leak .git/config contents
            with self.assertRaises(ValueError) as ctx_err:
                r2.resolve_ref("config")
            self.assertNotIn("repositoryformatversion", str(ctx_err.exception))


if __name__ == "__main__":
    unittest.main()
