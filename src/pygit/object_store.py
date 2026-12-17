"""Loose object store (.git/objects/xx/yyyy...) using SHA-1 and zlib."""

from __future__ import annotations

import hashlib
import zlib
from pathlib import Path
from typing import Tuple


def frame_object(obj_type: str, payload: bytes) -> bytes:
    """Wrap raw payload with Git header '<type> <byte_length>\0'."""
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
    header = raw[:nul_pos].decode("ascii")
    space_pos = header.find(" ")
    if space_pos < 0:
        raise ValueError(f"Corrupt Git object header: {header!r}")
    obj_type = header[:space_pos]
    declared_size = int(header[space_pos + 1 :])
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
        if len(oid) != 40 or not all(c in "0123456789abcdef" for c in oid.lower()):
            raise ValueError(f"Invalid SHA-1 object ID: {oid!r}")
        norm = oid.lower()
        return self.objects_dir / norm[:2] / norm[2:]

    def exists(self, oid: str) -> bool:
        return self._object_path(oid).is_file()

    def write_raw(self, obj_type: str, payload: bytes) -> str:
        """Persist a loose object and return its 40-character SHA-1 digest."""
        framed = frame_object(obj_type, payload)
        oid = hashlib.sha1(framed).hexdigest()
        dest = self._object_path(oid)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(zlib.compress(framed))
            tmp.replace(dest)
        return oid

    def read_raw(self, oid: str) -> Tuple[str, bytes]:
        """Load and validate a loose object by full SHA-1 or unambiguous prefix."""
        resolved = self.resolve_prefix(oid)
        dest = self._object_path(resolved)
        if not dest.is_file():
            raise FileNotFoundError(f"Git object not found: {oid}")
        decompressed = zlib.decompress(dest.read_bytes())
        return split_framed_object(decompressed)

    def resolve_prefix(self, prefix: str) -> str:
        """Resolve an abbreviated SHA-1 prefix (>= 4 hex chars) to a full 40-char ID."""
        norm = prefix.lower().strip()
        if len(norm) == 40:
            return norm
        if len(norm) < 4:
            raise ValueError(f"Object prefix too short: {prefix!r}")
        bucket = self.objects_dir / norm[:2]
        if not bucket.is_dir():
            raise FileNotFoundError(f"No objects matching prefix: {prefix}")
        tail = norm[2:]
        matches = [
            norm[:2] + entry.name
            for entry in bucket.iterdir()
            if entry.is_file() and entry.name.startswith(tail)
        ]
        if not matches:
            raise FileNotFoundError(f"No objects matching prefix: {prefix}")
        if len(matches) > 1:
            raise ValueError(f"Ambiguous SHA-1 prefix: {prefix}")
        return matches[0]
