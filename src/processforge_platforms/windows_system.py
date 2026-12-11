"""Resolve the Windows system directory using the native API."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path


def windows_system_directory() -> Path:
    """Return the absolute directory for Windows system executables."""
    if sys.platform != "win32":
        raise OSError("Windows system directory unavailable")

    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.GetSystemDirectoryW
    query.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    query.restype = wintypes.UINT

    buffer = ctypes.create_unicode_buffer(260)
    length = query(buffer, len(buffer))
    if length >= len(buffer):
        buffer = ctypes.create_unicode_buffer(length)
        length = query(buffer, len(buffer))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    directory = Path(buffer.value)
    if length >= len(buffer) or not directory.is_absolute():
        raise OSError("Invalid Windows system directory")
    return directory
