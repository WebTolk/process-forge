"""Read and publish the JSON records used by agent sessions."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from processforge_core.maintenance.temporary_disposal import atomic_staging


class SessionStateWriteError(OSError):
    """Report a safe publication failure while retaining the native cause."""

    def __init__(self, code: str, cause: OSError) -> None:
        super().__init__(cause.errno, code)
        self.code = code
        winerror = getattr(cause, "winerror", None)
        if winerror is not None:
            self.winerror = winerror


def read_session_json(path: Path) -> dict[str, Any]:
    """Read one published snapshot, allowing a concurrent Windows rename."""
    try:
        if sys.platform == "win32":
            from processforge_platforms.windows_shared_read import read_published_file

            raw = read_published_file(path)
        else:
            raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    return json.loads(raw.decode("utf-8"))


def _publish(staged: Path, path: Path) -> None:
    if sys.platform == "win32":
        from processforge_platforms.windows_publication import (
            SharingTimeout,
            try_replace_shared_file,
        )

        try:
            if try_replace_shared_file(staged, path):
                return
        except SharingTimeout as error:
            raise SessionStateWriteError(
                "session_state_sharing_timeout", error
            ) from error
    staged.replace(path)


def write_session_json(path: Path, data: dict[str, Any]) -> None:
    """Replace one record after its complete JSON has reached the staging file."""
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with atomic_staging(path) as staged:
            with staged.open("w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            _publish(staged, path)
    except SessionStateWriteError:
        raise
    except OSError as error:
        raise SessionStateWriteError("session_state_write_failed", error) from error
