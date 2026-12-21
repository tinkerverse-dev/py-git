"""Data models and codecs for Git Blob, Tree, Commit, and Tag objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Tuple

from .object_store import is_valid_sha1

VALID_TREE_MODES = frozenset({"40000", "040000", "100644", "100755", "120000", "160000"})


def _validate_tree_entry_name(name: str) -> None:
    if not name or name in {".", "..", ".git"}:
        raise ValueError(f"Invalid tree entry name: {name!r}")
    if "/" in name or "\\" in name or "\x00" in name:
        raise ValueError(f"Tree entry name contains forbidden separator: {name!r}")


@dataclass(frozen=True)
class BlobObject:
    """Represents raw file bytes stored as a Git blob."""

    content: bytes
    obj_type: str = "blob"

    def to_bytes(self) -> bytes:
        return self.content

    @classmethod
    def from_bytes(cls, data: bytes) -> "BlobObject":
        return cls(content=data)


@dataclass(frozen=True)
class TreeEntry:
    """Single entry within a Git tree object."""

    mode: str
    name: str
    sha1: str

    def sort_key(self) -> bytes:
        # Git sorts directory entries as if their name ends with '/'
        suffix = b"/" if self.mode in {"40000", "040000"} else b""
        return self.name.encode("utf-8") + suffix


@dataclass
class TreeObject:
    """Represents a directory snapshot mapping names to blob or subtree SHA-1 IDs."""

    entries: List[TreeEntry] = field(default_factory=list)
    obj_type: str = "tree"

    def to_bytes(self) -> bytes:
        ordered = sorted(self.entries, key=lambda e: e.sort_key())
        chunks: List[bytes] = []
        seen_names = set()
        for entry in ordered:
            if entry.name in seen_names:
                raise ValueError(f"Duplicate tree entry name: {entry.name!r}")
            seen_names.add(entry.name)
            if entry.mode not in VALID_TREE_MODES:
                raise ValueError(f"Invalid tree entry mode: {entry.mode!r}")
            _validate_tree_entry_name(entry.name)
            if not is_valid_sha1(entry.sha1):
                raise ValueError(f"Invalid SHA-1 in tree entry {entry.name!r}: {entry.sha1!r}")
            mode_str = "40000" if entry.mode in {"040000", "40000"} else entry.mode
            header = f"{mode_str} {entry.name}\0".encode("utf-8")
            chunks.append(header + bytes.fromhex(entry.sha1))
        return b"".join(chunks)

    @classmethod
    def from_bytes(cls, data: bytes) -> "TreeObject":
        entries: List[TreeEntry] = []
        seen_names = set()
        pos = 0
        total = len(data)
        while pos < total:
            space = data.find(b" ", pos)
            if space < 0:
                raise ValueError("Malformed tree entry: missing space after mode")
            try:
                mode = data[pos:space].decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError("Malformed tree entry: non-ASCII mode") from exc
            if mode not in VALID_TREE_MODES:
                raise ValueError(f"Malformed tree entry: invalid mode {mode!r}")
            nul = data.find(b"\x00", space + 1)
            if nul < 0 or nul + 21 > total:
                raise ValueError("Malformed tree entry: truncated name or SHA-1")
            try:
                name = data[space + 1 : nul].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Malformed tree entry: invalid UTF-8 name") from exc
            _validate_tree_entry_name(name)
            if name in seen_names:
                raise ValueError(f"Duplicate tree entry name: {name!r}")
            seen_names.add(name)
            sha1 = data[nul + 1 : nul + 21].hex()
            entries.append(TreeEntry(mode=mode, name=name, sha1=sha1))
            pos = nul + 21
        return cls(entries=entries)


def parse_header_and_body(data: bytes) -> Tuple[List[Tuple[str, str]], str]:
    """Parse key/value commit or tag headers separated from message body by blank line."""
    text = data.decode("utf-8", errors="replace")
    headers: List[Tuple[str, str]] = []
    lines = text.split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line == "":
            body = "\n".join(lines[idx + 1 :])
            return headers, body
        if " " not in line:
            raise ValueError(f"Malformed header line: {line!r}")
        key, val = line.split(" ", 1)
        val_lines = [val]
        while idx + 1 < len(lines) and lines[idx + 1].startswith(" "):
            idx += 1
            val_lines.append(lines[idx][1:])
        headers.append((key, "\n".join(val_lines)))
        idx += 1
    return headers, ""


def encode_header_and_body(headers: List[Tuple[str, str]], body: str) -> bytes:
    """Serialize header pairs and message body into Git UTF-8 wire representation."""
    out: List[str] = []
    for key, value in headers:
        lines = value.split("\n")
        out.append(f"{key} {lines[0]}")
        for cont in lines[1:]:
            out.append(f" {cont}")
    out.append("")
    out.append(body)
    return "\n".join(out).encode("utf-8")


@dataclass
class CommitObject:
    """Represents a Git commit linking a tree snapshot to parent commits."""

    tree: str
    parents: List[str]
    author: str
    committer: str
    message: str
    obj_type: str = "commit"

    def to_bytes(self) -> bytes:
        if not is_valid_sha1(self.tree):
            raise ValueError(f"Invalid commit tree SHA-1: {self.tree!r}")
        for parent in self.parents:
            if not is_valid_sha1(parent):
                raise ValueError(f"Invalid commit parent SHA-1: {parent!r}")
        headers: List[Tuple[str, str]] = [("tree", self.tree.lower())]
        for parent in self.parents:
            headers.append(("parent", parent.lower()))
        headers.append(("author", self.author))
        headers.append(("committer", self.committer))
        msg = self.message if self.message.endswith("\n") else self.message + "\n"
        return encode_header_and_body(headers, msg)

    @classmethod
    def from_bytes(cls, data: bytes) -> "CommitObject":
        headers, body = parse_header_and_body(data)
        tree = ""
        parents: List[str] = []
        author = ""
        committer = ""
        for key, value in headers:
            if key == "tree":
                tree = value
            elif key == "parent":
                parents.append(value)
            elif key == "author":
                author = value
            elif key == "committer":
                committer = value
        if not is_valid_sha1(tree):
            raise ValueError(f"Malformed commit object: invalid tree SHA-1 {tree!r}")
        for parent in parents:
            if not is_valid_sha1(parent):
                raise ValueError(f"Malformed commit object: invalid parent SHA-1 {parent!r}")
        return cls(
            tree=tree.lower(),
            parents=[p.lower() for p in parents],
            author=author,
            committer=committer,
            message=body,
        )


@dataclass
class TagObject:
    """Represents an annotated Git tag object."""

    object_sha: str
    target_type: str
    tag_name: str
    tagger: str
    message: str
    obj_type: str = "tag"

    def to_bytes(self) -> bytes:
        if not is_valid_sha1(self.object_sha):
            raise ValueError(f"Invalid tag target SHA-1: {self.object_sha!r}")
        if not self.tag_name:
            raise ValueError("Tag name must be non-empty")
        headers = [
            ("object", self.object_sha.lower()),
            ("type", self.target_type),
            ("tag", self.tag_name),
            ("tagger", self.tagger),
        ]
        msg = self.message if self.message.endswith("\n") else self.message + "\n"
        return encode_header_and_body(headers, msg)

    @classmethod
    def from_bytes(cls, data: bytes) -> "TagObject":
        headers, body = parse_header_and_body(data)
        fields = dict(headers)
        object_sha = fields.get("object", "")
        tag_name = fields.get("tag", "")
        if not is_valid_sha1(object_sha):
            raise ValueError(f"Malformed tag object: invalid object SHA-1 {object_sha!r}")
        if not tag_name:
            raise ValueError("Malformed tag object: missing tag name")
        return cls(
            object_sha=object_sha.lower(),
            target_type=fields.get("type", "commit"),
            tag_name=tag_name,
            tagger=fields.get("tagger", ""),
            message=body,
        )
