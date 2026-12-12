"""Existing raw-byte file digests shared by concrete Core readers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileDigestReader:
    """Compute SHA-256 digests of the original bytes without normalization."""

    def sha256_file(self, path: Path) -> str:
        """Hash a file in bounded chunks and return the hexadecimal digest."""
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def sha256_bytes(self, content: bytes) -> str:
        """Return the hexadecimal digest of in-memory bytes."""
        return hashlib.sha256(content).hexdigest()

    def sha256_optional_file(self, path: Path) -> str | None:
        """Return the file digest, with None for a path without a file."""
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
