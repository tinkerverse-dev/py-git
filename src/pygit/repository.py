"""High-level Git repository operations operating on worktree, index, refs, and objects."""

from __future__ import annotations

import difflib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .index import GitIndex, IndexEntry
from .object_store import ObjectStore, hash_raw_object
from .objects import BlobObject, CommitObject, TagObject, TreeEntry, TreeObject


@dataclass(frozen=True)
class RepoStatus:
    """Categorized working tree vs index vs HEAD changes."""

    branch: str
    staged_new: List[str]
    staged_modified: List[str]
    staged_deleted: List[str]
    unstaged_modified: List[str]
    unstaged_deleted: List[str]
    untracked: List[str]


def _default_signature(author_env: str, email_env: str, fallback_name: str, fallback_email: str) -> str:
    name = os.environ.get(author_env, fallback_name)
    email = os.environ.get(email_env, fallback_email)
    ts = int(time.time())
    return f"{name} <{email}> {ts} +0000"


class GitRepository:
    """Represents an initialized Git repository on disk."""

    def __init__(self, worktree: Path) -> None:
        self.worktree = worktree.resolve()
        self.git_dir = self.worktree / ".git"
        if not self.git_dir.is_dir():
            raise FileNotFoundError(f"Not a git repository: {self.worktree}")
        self.store = ObjectStore(self.git_dir)
        self.index_path = self.git_dir / "index"

    @classmethod
    def init(cls, path: Path, default_branch: str = "main") -> "GitRepository":
        worktree = path.resolve()
        git_dir = worktree / ".git"
        for sub in ("objects/info", "objects/pack", "refs/heads", "refs/tags"):
            (git_dir / sub).mkdir(parents=True, exist_ok=True)
        (git_dir / "HEAD").write_text(f"ref: refs/heads/{default_branch}\n", encoding="utf-8")
        (git_dir / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n",
            encoding="utf-8",
        )
        return cls(worktree)

    @classmethod
    def discover(cls, start: Path | None = None) -> "GitRepository":
        curr = (start or Path.cwd()).resolve()
        while True:
            if (curr / ".git").is_dir():
                return cls(curr)
            if curr.parent == curr:
                raise FileNotFoundError("No .git directory found in current or parent paths")
            curr = curr.parent

    def current_head(self) -> Tuple[Optional[str], Optional[str]]:
        """Return (branch_ref_or_none, commit_sha_or_none)."""
        head_raw = (self.git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head_raw.startswith("ref: "):
            ref = head_raw[5:].strip()
            ref_path = self.git_dir / ref
            sha = ref_path.read_text(encoding="utf-8").strip() if ref_path.is_file() else None
            return ref, sha
        return None, head_raw

    def head_commit_sha(self) -> Optional[str]:
        _, sha = self.current_head()
        return sha

    def active_branch_name(self) -> str:
        ref, sha = self.current_head()
        if ref and ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return f"detached@{sha[:7]}" if sha else "detached"

    def resolve_ref(self, name: str) -> str:
        if name == "HEAD":
            sha = self.head_commit_sha()
            if not sha:
                raise ValueError("HEAD does not point to any commit yet")
            return sha
        for candidate in (
            self.git_dir / name,
            self.git_dir / "refs" / "heads" / name,
            self.git_dir / "refs" / "tags" / name,
        ):
            if candidate.is_file():
                oid = candidate.read_text(encoding="utf-8").strip()
                obj_type, payload = self.store.read_raw(oid)
                if obj_type == "tag":
                    return TagObject.from_bytes(payload).object_sha
                return oid
        return self.store.resolve_prefix(name)

    def hash_object(self, file_path: Path, obj_type: str = "blob", write: bool = True) -> str:
        raw = file_path.read_bytes()
        if write:
            return self.store.write_raw(obj_type, raw)
        return hash_raw_object(obj_type, raw)

    def cat_file(self, oid: str, mode: str = "-p") -> str:
        full_oid = self.resolve_ref(oid)
        obj_type, payload = self.store.read_raw(full_oid)
        if mode == "-t":
            return obj_type
        if mode == "-s":
            return str(len(payload))
        if obj_type == "blob":
            return payload.decode("utf-8", errors="replace")
        if obj_type == "tree":
            tree = TreeObject.from_bytes(payload)
            lines = []
            for e in tree.entries:
                kind = "tree" if e.mode in {"40000", "040000"} else "blob"
                mode_padded = e.mode.rjust(6, "0")
                lines.append(f"{mode_padded} {kind} {e.sha1}\t{e.name}")
            return "\n".join(lines)
        return payload.decode("utf-8", errors="replace")

    def _collect_worktree_files(self, rel_targets: List[str]) -> List[Path]:
        files: List[Path] = []
        for target in rel_targets:
            full = (self.worktree / target).resolve() if target != "." else self.worktree
            if not str(full).startswith(str(self.worktree)):
                raise ValueError(f"Path outside worktree: {target}")
            if full.is_file():
                files.append(full)
            elif full.is_dir():
                for item in sorted(full.rglob("*")):
                    if ".git" in item.relative_to(self.worktree).parts:
                        continue
                    if item.is_file():
                        files.append(item)
            else:
                raise FileNotFoundError(f"Pathspec did not match any files: {target}")
        return files

    def add(self, paths: List[str]) -> int:
        """Stage files into the DIRC v2 index and write blob objects."""
        index = GitIndex.load(self.index_path)
        files = self._collect_worktree_files(paths)
        for fpath in files:
            rel = fpath.relative_to(self.worktree).as_posix()
            raw = fpath.read_bytes()
            oid = self.store.write_raw("blob", raw)
            entry = IndexEntry.from_stat(rel, fpath.stat(), oid)
            index.add(entry)
        index.save(self.index_path)
        return len(files)

    def _write_tree_from_dict(self, mapping: Dict[str, Tuple[int, str]]) -> str:
        """Recursively serialize a flat path -> (mode, blob_sha) map into Git tree objects."""
        direct_entries: List[TreeEntry] = []
        subdirs: Dict[str, Dict[str, Tuple[int, str]]] = {}

        for rel_path, val in mapping.items():
            if "/" not in rel_path:
                mode_int, sha1 = val
                direct_entries.append(TreeEntry(mode=f"{mode_int:o}", name=rel_path, sha1=sha1))
            else:
                top, rest = rel_path.split("/", 1)
                subdirs.setdefault(top, {})[rest] = val

        for dirname, submap in subdirs.items():
            sub_oid = self._write_tree_from_dict(submap)
            direct_entries.append(TreeEntry(mode="40000", name=dirname, sha1=sub_oid))

        tree = TreeObject(entries=direct_entries)
        return self.store.write_raw("tree", tree.to_bytes())

    def _flatten_tree(self, tree_sha: str, prefix: str = "") -> Dict[str, Tuple[int, str]]:
        obj_type, payload = self.store.read_raw(tree_sha)
        if obj_type != "tree":
            raise ValueError(f"Expected tree object, got {obj_type}")
        tree = TreeObject.from_bytes(payload)
        out: Dict[str, Tuple[int, str]] = {}
        for entry in tree.entries:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.mode in {"40000", "040000"}:
                out.update(self._flatten_tree(entry.sha1, rel))
            else:
                out[rel] = (int(entry.mode, 8), entry.sha1)
        return out

    def commit(self, message: str, author: str | None = None, committer: str | None = None) -> str:
        """Write index trees as a new CommitObject and advance current branch / HEAD."""
        index = GitIndex.load(self.index_path)
        entries = index.entries()
        if not entries:
            raise ValueError("Nothing staged in index to commit")
        flat: Dict[str, Tuple[int, str]] = {e.path: (e.mode, e.sha1) for e in entries}
        tree_sha = self._write_tree_from_dict(flat)

        ref, parent_sha = self.current_head()
        parents = [parent_sha] if parent_sha else []
        author_str = author or _default_signature("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "Developer", "dev@example.com")
        committer_str = committer or _default_signature("GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "Developer", "dev@example.com")

        commit_obj = CommitObject(
            tree=tree_sha,
            parents=parents,
            author=author_str,
            committer=committer_str,
            message=message,
        )
        commit_sha = self.store.write_raw("commit", commit_obj.to_bytes())
        if ref:
            ref_path = self.git_dir / ref
            ref_path.parent.mkdir(parents=True, exist_ok=True)
            ref_path.write_text(commit_sha + "\n", encoding="utf-8")
        else:
            (self.git_dir / "HEAD").write_text(commit_sha + "\n", encoding="utf-8")
        return commit_sha

    def log(self, max_count: int = 20) -> List[Tuple[str, CommitObject]]:
        sha = self.head_commit_sha()
        history: List[Tuple[str, CommitObject]] = []
        while sha and len(history) < max_count:
            obj_type, payload = self.store.read_raw(sha)
            if obj_type != "commit":
                break
            c = CommitObject.from_bytes(payload)
            history.append((sha, c))
            sha = c.parents[0] if c.parents else None
        return history

    def status(self) -> RepoStatus:
        index = GitIndex.load(self.index_path)
        idx_map = {e.path: e.sha1 for e in index.entries()}

        head_map: Dict[str, str] = {}
        head_sha = self.head_commit_sha()
        if head_sha:
            _, c_payload = self.store.read_raw(head_sha)
            commit = CommitObject.from_bytes(c_payload)
            head_map = {k: v[1] for k, v in self._flatten_tree(commit.tree).items()}

        staged_new = sorted(k for k in idx_map if k not in head_map)
        staged_modified = sorted(k for k in idx_map if k in head_map and idx_map[k] != head_map[k])
        staged_deleted = sorted(k for k in head_map if k not in idx_map)

        worktree_files: Dict[str, Path] = {}
        for item in self.worktree.rglob("*"):
            if ".git" in item.relative_to(self.worktree).parts:
                continue
            if item.is_file():
                worktree_files[item.relative_to(self.worktree).as_posix()] = item

        unstaged_modified: List[str] = []
        unstaged_deleted: List[str] = []
        for path, staged_sha in sorted(idx_map.items()):
            if path not in worktree_files:
                unstaged_deleted.append(path)
            else:
                cur_sha = hash_raw_object("blob", worktree_files[path].read_bytes())
                if cur_sha != staged_sha:
                    unstaged_modified.append(path)

        untracked = sorted(k for k in worktree_files if k not in idx_map)
        return RepoStatus(
            branch=self.active_branch_name(),
            staged_new=staged_new,
            staged_modified=staged_modified,
            staged_deleted=staged_deleted,
            unstaged_modified=unstaged_modified,
            unstaged_deleted=unstaged_deleted,
            untracked=untracked,
        )

    def create_branch(self, name: str, start_point: str = "HEAD") -> str:
        target = self.resolve_ref(start_point)
        ref_path = self.git_dir / "refs" / "heads" / name
        if ref_path.exists():
            raise FileExistsError(f"Branch already exists: {name}")
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(target + "\n", encoding="utf-8")
        return target

    def list_branches(self) -> List[Tuple[str, bool]]:
        heads_dir = self.git_dir / "refs" / "heads"
        active = self.active_branch_name()
        if not heads_dir.is_dir():
            return []
        names = sorted(
            p.relative_to(heads_dir).as_posix()
            for p in heads_dir.rglob("*")
            if p.is_file()
        )
        return [(n, n == active) for n in names]

    def checkout(self, target: str, create_branch: bool = False) -> str:
        if create_branch:
            self.create_branch(target)
        branch_ref = self.git_dir / "refs" / "heads" / target
        if branch_ref.is_file():
            commit_sha = branch_ref.read_text(encoding="utf-8").strip()
            new_head = f"ref: refs/heads/{target}\n"
        else:
            commit_sha = self.resolve_ref(target)
            new_head = commit_sha + "\n"

        _, c_payload = self.store.read_raw(commit_sha)
        target_tree = self._flatten_tree(CommitObject.from_bytes(c_payload).tree)

        # Clean previously tracked files in index before writing target snapshot
        old_index = GitIndex.load(self.index_path)
        for entry in old_index.entries():
            old_file = self.worktree / entry.path
            if entry.path not in target_tree and old_file.is_file():
                old_file.unlink()

        new_index = GitIndex()
        for rel_path, (mode, blob_sha) in sorted(target_tree.items()):
            obj_type, blob_bytes = self.store.read_raw(blob_sha)
            if obj_type != "blob":
                raise ValueError(f"Expected blob for {rel_path}, got {obj_type}")
            dest = self.worktree / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob_bytes)
            if mode == 0o100755:
                os.chmod(dest, 0o755)
            new_index.add(IndexEntry.from_stat(rel_path, dest.stat(), blob_sha))

        new_index.save(self.index_path)
        (self.git_dir / "HEAD").write_text(new_head, encoding="utf-8")
        return commit_sha

    def create_tag(self, name: str, target: str = "HEAD", annotated: bool = False, message: str = "") -> str:
        target_sha = self.resolve_ref(target)
        tag_path = self.git_dir / "refs" / "tags" / name
        tag_path.parent.mkdir(parents=True, exist_ok=True)
        if not annotated:
            tag_path.write_text(target_sha + "\n", encoding="utf-8")
            return target_sha
        tagger = _default_signature("GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "Developer", "dev@example.com")
        tag_obj = TagObject(
            object_sha=target_sha,
            target_type="commit",
            tag_name=name,
            tagger=tagger,
            message=message or f"Release {name}",
        )
        tag_oid = self.store.write_raw("tag", tag_obj.to_bytes())
        tag_path.write_text(tag_oid + "\n", encoding="utf-8")
        return tag_oid

    def diff_worktree(self) -> str:
        """Produce unified diff between staged index blobs and working tree files."""
        index = GitIndex.load(self.index_path)
        chunks: List[str] = []
        for entry in index.entries():
            _, staged_bytes = self.store.read_raw(entry.sha1)
            staged_lines = staged_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
            wt_file = self.worktree / entry.path
            wt_lines = (
                wt_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                if wt_file.is_file()
                else []
            )
            if staged_lines != wt_lines:
                diff = difflib.unified_diff(
                    staged_lines,
                    wt_lines,
                    fromfile=f"a/{entry.path}",
                    tofile=f"b/{entry.path}",
                )
                chunks.append("".join(diff))
        return "".join(chunks)
