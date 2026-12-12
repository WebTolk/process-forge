"""POSIX mode-preserving replacement; extended ACL support is not implied."""

from __future__ import annotations

import os
import stat
from pathlib import Path


class PosixFileSecurity:
    """Preserve POSIX file publication modes and describe descriptor support."""

    def descriptor(self, path: Path) -> None:
        """Return the unavailable descriptor value for POSIX paths."""
        return None

    def fingerprint(self, path: Path) -> str:
        """Fingerprint a POSIX file's permission mode."""
        return str(stat.S_IMODE(path.stat().st_mode))

    def restore(self, path: Path, descriptor: bytes) -> None:
        """Reject restoration of unsupported file security descriptors."""
        raise OSError("file_security_descriptor_unsupported")

    def replace(self, target: Path, staged: Path, mode: int) -> None:
        """Replace the destination after applying the desired POSIX mode."""
        staged.chmod(mode)
        os.replace(staged, target)
