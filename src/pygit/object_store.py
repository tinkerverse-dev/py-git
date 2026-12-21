"""Loose object store (.git/objects/xx/yyyy...) using SHA-1 and zlib."""

from __future__ import annotations

import hashlib
import os
import zlib
from pathlib import Path
from typing import Tuple

VALID_OBJECT_TYPES = frozenset({"blob", "tree", "commit", "tag"})
HEX_CHARS = frozenset("0123456789abcdef")


def is_valid_sha1(value: str) -> bool:
    """Return True if value is a 40-character hexadecimal SHA-1 digest."""
    return len(value) == 40 and all(ch in HEX_CHARS for ch in value.lower())


def frame_object(obj_type: str, payload: bytes) -> bytes:
    """Wrap raw payload with Git header '<type> <byte_length>\0'."""
    if obj_type not in VALID_OBJECT_TYPES:
        raise ValueError(f"Unsupported Git object type: {obj_type!r}")
    header = f"{obj_type} {len(payload)}\0".encode("ascii")
    return header + payload


def hash_raw_object(obj_type: str, payload: bytes) -> str:
    """Compute the 40-char hexadecimal SHA-1 digest of a Git object."""
    return hashlib.sha1(frame_object(obj_type, payload)).hexdigest()


def split_framed_object(raw: bytes) -> Tuple[str, bytes]:
    """Split a decompressed Git object into (object_type, payload)."""
    nul_pos = raw.find(b"\x00")
    if nul_pos < 0:
        raise ValueError("Corrupt Git object: missing NUL separator in header")
    try:
        header = raw[:nul_pos].decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("Corrupt Git object: non-ASCII header") from exc
    space_pos = header.find(" ")
    if space_pos < 0:
        raise ValueError(f"Corrupt Git object header: {header!r}")
    obj_type = header[:space_pos]
    if obj_type not in VALID_OBJECT_TYPES:
        raise ValueError(f"Corrupt Git object: unknown type {obj_type!r}")
    size_str = header[space_pos + 1 :]
    if not size_str or not size_str.isascii() or not size_str.isdigit():
        raise ValueError(f"Corrupt Git object: invalid declared size {size_str!r}")
    declared_size = int(size_str)
    payload = raw[nul_pos + 1 :]
    if len(payload) != declared_size:
        raise ValueError(
            f"Object size mismatch: header declared {declared_size}, actual {len(payload)}"
        )
    return obj_type, payload


class ObjectStore:
    """Manages reading and writing loose objects under a repository .git/objects directory."""

    def __init__(self, git_dir: Path) -> None:
        self.objects_dir = git_dir / "objects"

    def _object_path(self, oid: str) -> Path:
        if not is_valid_sha1(oid):
            raise ValueError(f"Invalid SHA-1 object ID: {oid!r}")
        norm = oid.lower()
        return self.objects_dir / norm[:2] / norm[2:]

    def exists(self, oid: str) -> bool:
        return self._object_path(oid).is_file()

    def write_raw(self, obj_type: str, payload: bytes) -> str:
        """Persist a loose object atomically and return its 40-character SHA-1 digest."""
        framed = frame_object(obj_type, payload)
        oid = hashlib.sha1(framed).hexdigest()
        dest = self._object_path(oid)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.parent / f".{dest.name}.{os.getpid()}.tmp"
            try:
                tmp.write_bytes(zlib.compress(framed))
                tmp.replace(dest)
            except Exception:
                if tmp.exists():
                    tmp.unlink()
                raise
        return oid

    def read_raw(self, oid: str) -> Tuple[str, bytes]:
        """Load and validate a loose object by full SHA-1 or unambiguous prefix."""
        resolved = self.resolve_prefix(oid)
        dest = self._object_path(resolved)
        if not dest.is_file():
            raise FileNotFoundError(f"Git object not found: {oid}")
        try:
            decompressed = zlib.decompress(dest.read_bytes())
        except zlib.error as exc:
            raise ValueError(f"Corrupt Git object: invalid zlib stream for {resolved}") from exc
        actual_oid = hashlib.sha1(decompressed).hexdigest()
        if actual_oid != resolved:
            raise ValueError(
                f"Corrupt Git object: SHA-1 mismatch (expected {resolved}, got {actual_oid})"
            )
        return split_framed_object(decompressed)

    def resolve_prefix(self, prefix: str) -> str:
        """Resolve an abbreviated SHA-1 prefix (4..40 hex chars) to a full 40-char ID."""
        norm = prefix.lower().strip()
        if len(norm) < 4 or len(norm) > 40 or not all(ch in HEX_CHARS for ch in norm):
            raise ValueError(f"Invalid SHA-1 object prefix: {prefix!r}")
        if len(norm) == 40:
            return norm
        bucket = self.objects_dir / norm[:2]
        if not bucket.is_dir():
            raise FileNotFoundError(f"No objects matching prefix: {prefix}")
        tail = norm[2:]
        matches = sorted(
            norm[:2] + entry.name
            for entry in bucket.iterdir()
            if entry.is_file()
            and len(entry.name) == 38
            and all(ch in HEX_CHARS for ch in entry.name)
            and entry.name.startswith(tail)
        )
        if not matches:
            raise FileNotFoundError(f"No objects matching prefix: {prefix}")
        if len(matches) > 1:
            raise ValueError(f"Ambiguous SHA-1 prefix: {prefix}")
        return matches[0]
