"""Read terminal state inside an observed smoke-test process."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from ctypes import wintypes
from pathlib import Path


def check_worker_terminal() -> dict[str, object]:
    """Require a hidden or absent console on Windows and no terminal on POSIX."""
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32")
        user = ctypes.WinDLL("user32")
        kernel.GetConsoleWindow.argtypes = []
        kernel.GetConsoleWindow.restype = wintypes.HWND
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.IsWindowVisible.restype = wintypes.BOOL
        window = kernel.GetConsoleWindow() or 0
        visible = bool(window and user.IsWindowVisible(window))
        if visible:
            raise AssertionError(f"worker has a visible console window: {window}")
        return {"window": window, "visible": visible}

    tty_fds = [fd for fd in (0, 1, 2) if os.isatty(fd)]
    if tty_fds:
        raise AssertionError(f"worker has TTY standard streams: {tty_fds}")
    if sys.platform == "linux":
        # Field 7 follows the parenthesized process name, which may contain ')'.
        fields = Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()
        tty_number = int(fields[4])
        if tty_number != 0:
            raise AssertionError(f"worker has a controlling terminal: {tty_number}")
    try:
        tty = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as error:
        if error.errno not in {errno.ENXIO, errno.ENOENT}:
            raise
    else:
        os.close(tty)
        raise AssertionError("worker can open /dev/tty")
    return {"window": 0, "visible": False}
