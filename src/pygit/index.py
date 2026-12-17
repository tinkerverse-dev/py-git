"""DIRC v2 binary Git index (.git/index) parser and writer."""

from __future__ import annotations

import hashlib
import os
import stat
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List


DIRC_SIGNATURE = b"DIRC"
DIRC_VERSION = 2
ENTRY_HEADER_STRUCT = struct.Struct(">IIIIIIIIII20sH")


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
        git_mode = 0o100755 if (st.st_mode & stat.S_IXUSR) else 0o100644
        name_len = min(len(rel_path.encode("utf-8")), 0x0FFF)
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
            path=rel_path.replace("\\", "/"),
        )


class GitIndex:
    """In-memory representation of Git DIRC v2 staging area."""

    def __init__(self, entries: List[IndexEntry] | None = None) -> None:
        self._entries: Dict[str, IndexEntry] = {}
        if entries:
            for item in entries:
                self._entries[item.path] = item

    def add(self, entry: IndexEntry) -> None:
        self._entries[entry.path] = entry

    def remove(self, rel_path: str) -> None:
        self._entries.pop(rel_path.replace("\\", "/"), None)

    def get(self, rel_path: str) -> IndexEntry | None:
        return self._entries.get(rel_path.replace("\\", "/"))

    def entries(self) -> List[IndexEntry]:
        return [self._entries[k] for k in sorted(self._entries)]

    def to_bytes(self) -> bytes:
        ordered = self.entries()
        parts: List[bytes] = [struct.pack(">4sII", DIRC_SIGNATURE, DIRC_VERSION, len(ordered))]
        for entry in ordered:
            name_bytes = entry.path.encode("utf-8")
            flags = min(len(name_bytes), 0x0FFF) | (entry.flags & 0xF000)
            fixed = ENTRY_HEADER_STRUCT.pack(
                entry.ctime_s,
                entry.ctime_ns,
                entry.mtime_s,
                entry.mtime_ns,
                entry.dev,
                entry.ino,
                entry.mode,
                entry.uid,
                entry.gid,
                entry.file_size,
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
        parsed: List[IndexEntry] = []
        for _ in range(count):
            entry_start = pos
            fields = ENTRY_HEADER_STRUCT.unpack_from(body, pos)
            pos += ENTRY_HEADER_STRUCT.size
            if version == 3 and (fields[11] & 0x4000):
                pos += 2  # skip v3 extended flags if present
            nul = body.find(b"\x00", pos)
            if nul < 0:
                raise ValueError("Corrupt Git index: missing NUL terminator for entry path")
            rel_path = body[pos:nul].decode("utf-8")
            entry_len = (nul + 1) - entry_start
            pad = (8 - (entry_len % 8)) % 8
            pos = nul + 1 + pad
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
        index_path.write_bytes(self.to_bytes())
