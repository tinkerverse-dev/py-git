"""DIRC v2 binary Git index (.git/index) parser and writer."""

from __future__ import annotations

import hashlib
import os
import stat
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .object_store import is_valid_sha1

DIRC_SIGNATURE = b"DIRC"
DIRC_VERSION = 2
ENTRY_HEADER_STRUCT = struct.Struct(">IIIIIIIIII20sH")


def _validate_index_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or norm.endswith("/") or "\x00" in norm:
        raise ValueError(f"Invalid index path: {rel_path!r}")
    parts = norm.split("/")
    if any(p in {"", ".", "..", ".git"} for p in parts):
        raise ValueError(f"Unsafe index path component: {rel_path!r}")
    return norm


@dataclass
class IndexEntry:
    """Single staged file entry stored in .git/index (version 2)."""

    ctime_s: int
    ctime_ns: int
    mtime_s: int
    mtime_ns: int
    dev: int
    ino: int
    mode: int
    uid: int
    gid: int
    file_size: int
    sha1: str
    flags: int
    path: str

    @classmethod
    def from_stat(cls, rel_path: str, st: os.stat_result, sha1: str) -> "IndexEntry":
        norm_path = _validate_index_path(rel_path)
        if not is_valid_sha1(sha1):
            raise ValueError(f"Invalid SHA-1 for index entry: {sha1!r}")
        git_mode = 0o100755 if (st.st_mode & stat.S_IXUSR) else 0o100644
        name_len = min(len(norm_path.encode("utf-8")), 0x0FFF)
        return cls(
            ctime_s=int(st.st_ctime) & 0xFFFFFFFF,
            ctime_ns=int(getattr(st, "st_ctime_ns", 0) % 1_000_000_000),
            mtime_s=int(st.st_mtime) & 0xFFFFFFFF,
            mtime_ns=int(getattr(st, "st_mtime_ns", 0) % 1_000_000_000),
            dev=int(st.st_dev) & 0xFFFFFFFF,
            ino=int(st.st_ino) & 0xFFFFFFFF,
            mode=git_mode,
            uid=int(getattr(st, "st_uid", 0)) & 0xFFFFFFFF,
            gid=int(getattr(st, "st_gid", 0)) & 0xFFFFFFFF,
            file_size=int(st.st_size) & 0xFFFFFFFF,
            sha1=sha1.lower(),
            flags=name_len,
            path=norm_path,
        )


class GitIndex:
    """In-memory representation of Git DIRC v2 staging area."""

    def __init__(self, entries: Optional[List[IndexEntry]] = None) -> None:
        self._entries: Dict[str, IndexEntry] = {}
        if entries:
            for item in entries:
                self.add(item)

    def add(self, entry: IndexEntry) -> None:
        norm = _validate_index_path(entry.path)
        if not is_valid_sha1(entry.sha1):
            raise ValueError(f"Invalid SHA-1 in index entry: {entry.sha1!r}")
        entry.path = norm
        entry.sha1 = entry.sha1.lower()
        self._entries[norm] = entry

    def remove(self, rel_path: str) -> None:
        self._entries.pop(rel_path.replace("\\", "/"), None)

    def get(self, rel_path: str) -> Optional[IndexEntry]:
        return self._entries.get(rel_path.replace("\\", "/"))

    def entries(self) -> List[IndexEntry]:
        # Canonical Git index sorting compares UTF-8 path byte sequences.
        return [self._entries[k] for k in sorted(self._entries, key=lambda s: s.encode("utf-8"))]

    def to_bytes(self) -> bytes:
        ordered = self.entries()
        parts: List[bytes] = [struct.pack(">4sII", DIRC_SIGNATURE, DIRC_VERSION, len(ordered))]
        for entry in ordered:
            norm = _validate_index_path(entry.path)
            if not is_valid_sha1(entry.sha1):
                raise ValueError(f"Invalid SHA-1 in index entry: {entry.sha1!r}")
            name_bytes = norm.encode("utf-8")
            flags = min(len(name_bytes), 0x0FFF) | (entry.flags & 0xF000)
            fixed = ENTRY_HEADER_STRUCT.pack(
                entry.ctime_s & 0xFFFFFFFF,
                entry.ctime_ns & 0xFFFFFFFF,
                entry.mtime_s & 0xFFFFFFFF,
                entry.mtime_ns & 0xFFFFFFFF,
                entry.dev & 0xFFFFFFFF,
                entry.ino & 0xFFFFFFFF,
                entry.mode & 0xFFFFFFFF,
                entry.uid & 0xFFFFFFFF,
                entry.gid & 0xFFFFFFFF,
                entry.file_size & 0xFFFFFFFF,
                bytes.fromhex(entry.sha1),
                flags,
            )
            raw_entry = fixed + name_bytes + b"\x00"
            pad = (8 - (len(raw_entry) % 8)) % 8
            parts.append(raw_entry + (b"\x00" * pad))
        body = b"".join(parts)
        return body + hashlib.sha1(body).digest()

    @classmethod
    def from_bytes(cls, data: bytes) -> "GitIndex":
        if len(data) < 32:
            raise ValueError("Corrupt Git index: file shorter than minimum header + checksum")
        body, digest = data[:-20], data[-20:]
        if hashlib.sha1(body).digest() != digest:
            raise ValueError("Corrupt Git index: SHA-1 trailer verification failed")
        sig, version, count = struct.unpack(">4sII", body[:12])
        if sig != DIRC_SIGNATURE:
            raise ValueError(f"Invalid index signature: {sig!r}")
        if version not in (2, 3):
            raise ValueError(f"Unsupported DIRC version: {version}")

        pos = 12
        body_len = len(body)
        parsed: List[IndexEntry] = []
        for _ in range(count):
            entry_start = pos
            if pos + ENTRY_HEADER_STRUCT.size > body_len:
                raise ValueError("Corrupt Git index: truncated entry header")
            fields = ENTRY_HEADER_STRUCT.unpack_from(body, pos)
            pos += ENTRY_HEADER_STRUCT.size
            if version == 3 and (fields[11] & 0x4000):
                if pos + 2 > body_len:
                    raise ValueError("Corrupt Git index: truncated v3 extended flags")
                pos += 2
            nul = body.find(b"\x00", pos)
            if nul < 0:
                raise ValueError("Corrupt Git index: missing NUL terminator for entry path")
            try:
                rel_path = _validate_index_path(body[pos:nul].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError("Corrupt Git index: invalid UTF-8 entry path") from exc
            entry_len = (nul + 1) - entry_start
            pad = (8 - (entry_len % 8)) % 8
            next_pos = nul + 1 + pad
            if next_pos > body_len:
                raise ValueError("Corrupt Git index: truncated entry padding")
            pos = next_pos
            parsed.append(
                IndexEntry(
                    ctime_s=fields[0],
                    ctime_ns=fields[1],
                    mtime_s=fields[2],
                    mtime_ns=fields[3],
                    dev=fields[4],
                    ino=fields[5],
                    mode=fields[6],
                    uid=fields[7],
                    gid=fields[8],
                    file_size=fields[9],
                    sha1=fields[10].hex(),
                    flags=fields[11],
                    path=rel_path,
                )
            )
        return cls(parsed)

    @classmethod
    def load(cls, index_path: Path) -> "GitIndex":
        if not index_path.is_file():
            return cls()
        return cls.from_bytes(index_path.read_bytes())

    def save(self, index_path: Path) -> None:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = index_path.parent / f".{index_path.name}.{os.getpid()}.tmp"
        try:
            tmp.write_bytes(self.to_bytes())
            tmp.replace(index_path)
        except Exception:
            if tmp.exists():
                tmp.unlink()
            raise
