"""Opaque file-security operations selected at the native platform boundary."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Protocol


class FileReplacementError(OSError):
    """The native replacement could not preserve required file metadata."""


class FileSecurity(Protocol):
    """Describe the metadata and replacement operations used by installers."""

    def descriptor(self, path: Path) -> bytes | None:
        """Read the native descriptor when the platform provides one."""
        ...

    def fingerprint(self, path: Path) -> str:
        """Identify the file security metadata used for restoration checks."""
        ...

    def restore(self, path: Path, descriptor: bytes) -> None:
        """Restore the supplied native security metadata to the file."""
        ...

    def replace(self, target: Path, staged: Path, mode: int) -> None:
        """Activate the staged file and preserve the required metadata."""
        ...


@lru_cache(maxsize=2)
def file_security_for(platform: str) -> FileSecurity:
    """Load only the selected adapter; unknown platforms have no fallback."""
    if platform == "nt":
        from .windows_file_security import WindowsFileSecurity

        return WindowsFileSecurity()
    if platform == "posix":
        from .posix_file_security import PosixFileSecurity

        return PosixFileSecurity()
    raise OSError("file_security_platform_unsupported")


def native_file_security() -> FileSecurity:
    """Select the file security adapter for the current host platform."""
    return file_security_for(os.name)
