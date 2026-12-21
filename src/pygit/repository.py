"""High-level Git repository operations operating on worktree, index, refs, and objects."""

from __future__ import annotations

import difflib
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .index import GitIndex, IndexEntry
from .object_store import ObjectStore, hash_raw_object
from .objects import CommitObject, TagObject, TreeEntry, TreeObject

FORBIDDEN_REF_CHARS = set(" ~^:?*[\\\x7f")


def _is_within(child: Path, parent: Path) -> bool:
    """Return True if resolved child path is equal to or inside resolved parent path."""
    try:
        return os.path.commonpath([str(child.resolve()), str(parent.resolve())]) == str(parent.resolve())
    except ValueError:
        return False


def _validate_ref_name(name: str) -> str:
    """Validate branch/tag reference name against Git ref-format rules and path traversal."""
    if not name or name.startswith("/") or name.endswith("/") or name.endswith("."):
        raise ValueError(f"Invalid reference name: {name!r}")
    if ".." in name or "//" in name or "@{" in name or name == "@":
        raise ValueError(f"Invalid reference name: {name!r}")
    if any(ord(ch) < 32 or ch in FORBIDDEN_REF_CHARS for ch in name):
        raise ValueError(f"Invalid reference name: {name!r}")
    for part in name.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock") or part in {".", "..", ".git"}:
            raise ValueError(f"Invalid reference component in {name!r}")
    return name


def _validate_rel_path(rel_path: str) -> str:
    """Validate that a repository-relative path cannot traverse outside the worktree."""
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or norm.endswith("/") or "\x00" in norm:
        raise ValueError(f"Unsafe repository path: {rel_path!r}")
    parts = norm.split("/")
    if any(p in {"", ".", "..", ".git"} for p in parts):
        raise ValueError(f"Unsafe repository path component: {rel_path!r}")
    return norm


def _paths_collide(a: str, b: str) -> bool:
    """Return True if two repo-relative paths are identical or one is an ancestor directory of the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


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
        _validate_ref_name(default_branch)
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
    def discover(cls, start: Optional[Path] = None) -> "GitRepository":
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
            ref_path = (self.git_dir / ref).resolve()
            if not _is_within(ref_path, self.git_dir):
                raise ValueError(f"Unsafe HEAD symbolic reference: {ref!r}")
            sha = ref_path.read_text(encoding="utf-8").strip() if ref_path.is_file() else None
            return ref, sha
        return None, head_raw or None

    def head_commit_sha(self) -> Optional[str]:
        _, sha = self.current_head()
        return sha

    def active_branch_name(self) -> str:
        ref, sha = self.current_head()
        if ref and ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return f"detached@{sha[:7]}" if sha else "detached"

    def resolve_ref(self, name: str) -> str:
        if not name or not name.strip():
            raise ValueError("Reference name must be non-empty")
        name = name.strip()
        if name == "HEAD":
            sha = self.head_commit_sha()
            if not sha:
                raise ValueError("HEAD does not point to any commit yet")
            return sha
        if ".." not in name and "\\" not in name and not name.startswith("/"):
            candidates: List[Path] = []
            if name.startswith("refs/"):
                candidates.append(self.git_dir / name)
            candidates.extend(
                (
                    self.git_dir / "refs" / "heads" / name,
                    self.git_dir / "refs" / "tags" / name,
                )
            )
            refs_root = (self.git_dir / "refs").resolve()
            for candidate in candidates:
                resolved_cand = candidate.resolve()
                if not _is_within(resolved_cand, refs_root):
                    continue
                if resolved_cand.is_file():
                    oid = resolved_cand.read_text(encoding="utf-8").strip()
                    seen_tags: Set[str] = set()
                    while True:
                        obj_type, payload = self.store.read_raw(oid)
                        if obj_type != "tag":
                            return oid
                        if oid in seen_tags:
                            raise ValueError(f"Cyclic annotated tag reference: {oid}")
                        seen_tags.add(oid)
                        oid = TagObject.from_bytes(payload).object_sha
        return self.store.resolve_prefix(name)

    def hash_object(self, file_path: Path, obj_type: str = "blob", write: bool = True) -> str:
        raw = file_path.read_bytes()
        if write:
            return self.store.write_raw(obj_type, raw)
        return hash_raw_object(obj_type, raw)

    def cat_file(self, oid: str, mode: str = "-p") -> str:
        if mode not in {"-p", "-t", "-s"}:
            raise ValueError(f"Unsupported cat-file mode: {mode!r}")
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

    def ls_tree(self, target: str = "HEAD", recursive: bool = False) -> List[Tuple[str, str, str, str]]:
        """List tree entries as (mode_6digit, kind, sha1, path) for a commit or tree ref."""
        oid = self.resolve_ref(target)
        obj_type, payload = self.store.read_raw(oid)
        if obj_type == "commit":
            tree_sha = CommitObject.from_bytes(payload).tree
        elif obj_type == "tree":
            tree_sha = oid
        else:
            raise ValueError(f"Target {target!r} is a {obj_type}, not a commit or tree")
        return self._walk_tree(tree_sha, prefix="", recursive=recursive)

    def _walk_tree(
        self,
        tree_sha: str,
        prefix: str,
        recursive: bool,
        active: Optional[Set[str]] = None,
    ) -> List[Tuple[str, str, str, str]]:
        seen = set() if active is None else active
        if tree_sha in seen:
            raise ValueError(f"Cyclic tree object detected: {tree_sha}")
        seen.add(tree_sha)
        try:
            obj_type, payload = self.store.read_raw(tree_sha)
            if obj_type != "tree":
                raise ValueError(f"Expected tree object, got {obj_type}")
            tree = TreeObject.from_bytes(payload)
            rows: List[Tuple[str, str, str, str]] = []
            for entry in tree.entries:
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                is_dir = entry.mode in {"40000", "040000"}
                if is_dir and recursive:
                    rows.extend(self._walk_tree(entry.sha1, rel, recursive=True, active=seen))
                else:
                    kind = "tree" if is_dir else "blob"
                    rows.append((entry.mode.rjust(6, "0"), kind, entry.sha1, rel))
            return rows
        finally:
            seen.remove(tree_sha)

    def show_ref(self) -> List[Tuple[str, str]]:
        """Return all local branch and tag refs sorted as (sha1, full_ref_name)."""
        refs_dir = self.git_dir / "refs"
        if not refs_dir.is_dir():
            return []
        out: List[Tuple[str, str]] = []
        for ref_file in sorted(refs_dir.rglob("*")):
            if ref_file.is_file():
                rel = "refs/" + ref_file.relative_to(refs_dir).as_posix()
                sha = ref_file.read_text(encoding="utf-8").strip()
                out.append((sha, rel))
        return out

    def _validate_worktree_item(self, item: Path, label: str) -> None:
        resolved = item.resolve()
        if not _is_within(resolved, self.worktree):
            raise ValueError(f"Path outside worktree: {label}")
        if resolved != self.worktree and ".git" in resolved.relative_to(self.worktree).parts:
            raise ValueError(f"Refusing to stage path inside .git: {label}")

    def _collect_worktree_files(self, rel_targets: List[str]) -> List[Path]:
        files: List[Path] = []
        seen: Set[Path] = set()
        for target in rel_targets:
            raw_path = self.worktree if target == "." else (self.worktree / target)
            full = raw_path.resolve()
            self._validate_worktree_item(raw_path, target)
            if full.is_file():
                if full not in seen:
                    seen.add(full)
                    files.append(full)
            elif full.is_dir():
                for item in sorted(full.rglob("*")):
                    rel_parts = item.relative_to(self.worktree).parts
                    if ".git" in rel_parts:
                        continue
                    if item.is_symlink():
                        self._validate_worktree_item(item, item.relative_to(self.worktree).as_posix())
                        if not item.exists():
                            raise ValueError(f"Broken symlink in worktree: {item.relative_to(self.worktree).as_posix()}")
                    if item.is_file():
                        resolved_item = item.resolve()
                        if resolved_item not in seen:
                            seen.add(resolved_item)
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
            norm = _validate_rel_path(rel_path)
            if "/" not in norm:
                mode_int, sha1 = val
                direct_entries.append(TreeEntry(mode=f"{mode_int:o}", name=norm, sha1=sha1))
            else:
                top, rest = norm.split("/", 1)
                subdirs.setdefault(top, {})[rest] = val

        for dirname, submap in subdirs.items():
            sub_oid = self._write_tree_from_dict(submap)
            direct_entries.append(TreeEntry(mode="40000", name=dirname, sha1=sub_oid))

        tree = TreeObject(entries=direct_entries)
        return self.store.write_raw("tree", tree.to_bytes())

    def _flatten_tree(
        self,
        tree_sha: str,
        prefix: str = "",
        active: Optional[Set[str]] = None,
    ) -> Dict[str, Tuple[int, str]]:
        seen = set() if active is None else active
        if tree_sha in seen:
            raise ValueError(f"Cyclic tree object detected: {tree_sha}")
        seen.add(tree_sha)
        try:
            obj_type, payload = self.store.read_raw(tree_sha)
            if obj_type != "tree":
                raise ValueError(f"Expected tree object, got {obj_type}")
            tree = TreeObject.from_bytes(payload)
            out: Dict[str, Tuple[int, str]] = {}
            for entry in tree.entries:
                rel = _validate_rel_path(f"{prefix}/{entry.name}" if prefix else entry.name)
                if entry.mode in {"40000", "040000"}:
                    out.update(self._flatten_tree(entry.sha1, rel, active=seen))
                else:
                    out[rel] = (int(entry.mode, 8), entry.sha1)
            return out
        finally:
            seen.remove(tree_sha)

    def commit(self, message: str, author: Optional[str] = None, committer: Optional[str] = None) -> str:
        """Write index trees as a new CommitObject and advance current branch / HEAD."""
        if not message or not message.strip():
            raise ValueError("Commit message must be non-empty")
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
            ref_path = (self.git_dir / ref).resolve()
            if not _is_within(ref_path, self.git_dir):
                raise ValueError(f"Unsafe branch reference path: {ref!r}")
            ref_path.parent.mkdir(parents=True, exist_ok=True)
            ref_path.write_text(commit_sha + "\n", encoding="utf-8")
        else:
            (self.git_dir / "HEAD").write_text(commit_sha + "\n", encoding="utf-8")
        return commit_sha

    def log(self, max_count: int = 20) -> List[Tuple[str, CommitObject]]:
        if max_count < 0:
            raise ValueError("max_count must be non-negative")
        sha = self.head_commit_sha()
        history: List[Tuple[str, CommitObject]] = []
        visited: Set[str] = set()
        while sha and len(history) < max_count:
            if sha in visited:
                raise ValueError(f"Cyclic commit history detected at {sha}")
            visited.add(sha)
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
            if item.is_symlink():
                resolved = item.resolve()
                if (
                    not _is_within(resolved, self.worktree)
                    or (resolved != self.worktree and ".git" in resolved.relative_to(self.worktree).parts)
                    or not item.exists()
                ):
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
        _validate_ref_name(name)
        target = self.resolve_ref(start_point)
        heads_dir = (self.git_dir / "refs" / "heads").resolve()
        ref_path = (heads_dir / name).resolve()
        if not _is_within(ref_path, heads_dir):
            raise ValueError(f"Branch name escapes refs/heads: {name!r}")
        if ref_path.exists():
            raise FileExistsError(f"Branch already exists: {name}")
        ref_path.parent.mkdir(parents=True, exist_ok=True)
        ref_path.write_text(target + "\n", encoding="utf-8")
        return target

    def list_branches(self) -> List[Tuple[str, bool]]:
        heads_dir = self.git_dir / "refs" / "heads"
        ref, _ = self.current_head()
        active = ref[len("refs/heads/") :] if (ref and ref.startswith("refs/heads/")) else None
        if not heads_dir.is_dir():
            return []
        names = sorted(
            p.relative_to(heads_dir).as_posix()
            for p in heads_dir.rglob("*")
            if p.is_file()
        )
        return [(n, n == active) for n in names]

    def list_tags(self) -> List[str]:
        tags_dir = self.git_dir / "refs" / "tags"
        if not tags_dir.is_dir():
            return []
        return sorted(
            p.relative_to(tags_dir).as_posix()
            for p in tags_dir.rglob("*")
            if p.is_file()
        )

    def _prune_empty_parents(self, path: Path) -> None:
        curr = path.parent
        while curr != self.worktree and _is_within(curr, self.worktree):
            if curr == self.git_dir or ".git" in curr.relative_to(self.worktree).parts:
                break
            try:
                curr.rmdir()
            except OSError:
                break
            curr = curr.parent

    def checkout(self, target: str, create_branch: bool = False, force: bool = False) -> str:
        """Switch branch or detached commit, guarding uncommitted changes unless force=True."""
        if create_branch:
            commit_sha = self.create_branch(target)
            new_head = f"ref: refs/heads/{target}\n"
            if commit_sha == self.head_commit_sha():
                (self.git_dir / "HEAD").write_text(new_head, encoding="utf-8")
                return commit_sha
        else:
            valid_branch_name = False
            try:
                _validate_ref_name(target)
                valid_branch_name = True
            except ValueError:
                valid_branch_name = False
            branch_ref = (self.git_dir / "refs" / "heads" / target).resolve() if valid_branch_name else None
            heads_dir = (self.git_dir / "refs" / "heads").resolve()
            if branch_ref is not None and _is_within(branch_ref, heads_dir) and branch_ref.is_file():
                commit_sha = branch_ref.read_text(encoding="utf-8").strip()
                new_head = f"ref: refs/heads/{target}\n"
            else:
                commit_sha = self.resolve_ref(target)
                new_head = commit_sha + "\n"

        obj_type, c_payload = self.store.read_raw(commit_sha)
        if obj_type != "commit":
            raise ValueError(f"Checkout target {target!r} is a {obj_type}, not a commit")
        target_tree = self._flatten_tree(CommitObject.from_bytes(c_payload).tree)

        materialized: List[Tuple[str, int, str, bytes]] = []
        for rel_path, (mode, blob_sha) in sorted(target_tree.items()):
            safe_rel = _validate_rel_path(rel_path)
            dest = (self.worktree / safe_rel).resolve()
            if not _is_within(dest, self.worktree) or ".git" in dest.relative_to(self.worktree).parts:
                raise ValueError(f"Checkout path escapes worktree: {rel_path!r}")
            b_type, blob_bytes = self.store.read_raw(blob_sha)
            if b_type != "blob":
                raise ValueError(f"Expected blob for {rel_path}, got {b_type}")
            materialized.append((safe_rel, mode, blob_sha, blob_bytes))

        if not force:
            st = self.status()
            if (
                st.staged_new
                or st.staged_modified
                or st.staged_deleted
                or st.unstaged_modified
                or st.unstaged_deleted
            ):
                raise ValueError(
                    "Working tree or index has uncommitted changes; commit or pass force=True"
                )
            for untracked_path in st.untracked:
                if any(_paths_collide(untracked_path, t_path) for t_path in target_tree):
                    raise ValueError(
                        f"Untracked working tree file would be overwritten by checkout: {untracked_path}"
                    )

        old_index = GitIndex.load(self.index_path)
        for entry in old_index.entries():
            old_file = self.worktree / entry.path
            if entry.path not in target_tree and old_file.is_file():
                old_file.unlink()
                self._prune_empty_parents(old_file)

        new_index = GitIndex()
        for rel_path, mode, blob_sha, blob_bytes in materialized:
            dest = self.worktree / rel_path
            # Clear colliding file along ancestor path or colliding directory at dest (when force=True).
            ancestor = self.worktree
            for part in Path(rel_path).parts[:-1]:
                ancestor = ancestor / part
                if ancestor.is_file() or ancestor.is_symlink():
                    ancestor.unlink()
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_dir() and not dest.is_symlink():
                shutil.rmtree(dest)
            elif dest.is_symlink():
                dest.unlink()
            dest.write_bytes(blob_bytes)
            if mode == 0o100755:
                os.chmod(dest, 0o755)
            else:
                os.chmod(dest, 0o644)
            new_index.add(IndexEntry.from_stat(rel_path, dest.stat(), blob_sha))

        new_index.save(self.index_path)
        (self.git_dir / "HEAD").write_text(new_head, encoding="utf-8")
        return commit_sha

    def create_tag(
        self,
        name: str,
        target: str = "HEAD",
        annotated: bool = False,
        message: str = "",
        force: bool = False,
    ) -> str:
        _validate_ref_name(name)
        target_sha = self.resolve_ref(target)
        tags_dir = (self.git_dir / "refs" / "tags").resolve()
        tag_path = (tags_dir / name).resolve()
        if not _is_within(tag_path, tags_dir):
            raise ValueError(f"Tag name escapes refs/tags: {name!r}")
        if tag_path.exists() and not force:
            raise FileExistsError(f"Tag already exists: {name}")
        tag_path.parent.mkdir(parents=True, exist_ok=True)
        if not annotated:
            tag_path.write_text(target_sha + "\n", encoding="utf-8")
            return target_sha
        target_type, _ = self.store.read_raw(target_sha)
        tagger = _default_signature("GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "Developer", "dev@example.com")
        tag_obj = TagObject(
            object_sha=target_sha,
            target_type=target_type,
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
