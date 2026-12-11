"""Resolve Git using the command environment selected by the operator."""

from __future__ import annotations

import errno
import os
import shutil
import sys
from pathlib import Path


def git_executable() -> str:
    """Resolve Git to an absolute path before running it in another directory."""
    if sys.platform == "win32":
        # Python 3.11's which() prepends the current directory on Windows.
        suffixes = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(
            os.pathsep
        )
        for directory in os.get_exec_path():
            directory = directory.strip('"')
            if not directory:
                continue
            folder = Path(directory).absolute()
            for suffix in suffixes:
                if not suffix.startswith(".") or Path(suffix).name != suffix:
                    continue
                candidate = folder / ("git" + suffix)
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    else:
        executable = shutil.which("git")
        if executable is not None:
            return str(Path(executable).absolute())
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), "git")
