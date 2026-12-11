"""Bounded Run discovery for repeated automatic Inspector passes."""

from __future__ import annotations

import os
import stat
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from ..common.file_change_time import file_change_time, settled_file_change_time
from ..process_execution import TERMINAL_RUN_STATUSES
from .consistency import RunTaskInputReader

_FileStamp = tuple[int, int, int, int]
_RunStamp = tuple[_FileStamp, int]
_TerminalRun = tuple[_RunStamp, float]
_MAX_OBSERVATION_AGE_SECONDS = 60.0


class _RunMetadataDenied(Exception):
    """The canonical discovery would skip this inaccessible candidate."""


def _file_stamp(info: os.stat_result) -> _FileStamp | None:
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _readable_stamp(path: Path) -> _RunStamp | None:
    observed_ns = time.time_ns()
    try:
        stamp = _file_stamp(path.stat())
    except PermissionError as exc:
        # Path.glob ignores a candidate denied at its existence check.
        raise _RunMetadataDenied from exc
    except OSError:
        return None
    if stamp is None:
        return None
    try:
        # A successful open checks read access even if file metadata is public.
        with path.open("rb") as stream:
            fd = stream.fileno()
            opened = os.fstat(fd)
            if _file_stamp(opened) != stamp:
                return None
            changed = file_change_time(fd, opened)
            if changed is not None and settled_file_change_time(changed, observed_ns):
                return stamp, changed
            return None
    except OSError:
        # Use the same read and error behavior as explicit discovery.
        return None


class InspectorRunDiscovery:
    """Reuse terminal observations within one Runtime's discovery reader."""

    def __init__(
        self, *, max_projects: int = 16, max_terminal_runs: int = 4096
    ) -> None:
        """Initialize the limits for discovering persisted project runs."""
        if (
            type(max_projects) is not int
            or max_projects < 1
            or type(max_terminal_runs) is not int
            or max_terminal_runs < 0
        ):
            raise ValueError("invalid Inspector Run discovery limits")
        self._max_projects = max_projects
        self._max_terminal_runs = max_terminal_runs
        self._terminal: OrderedDict[Path, dict[str, _TerminalRun]] = OrderedDict()
        self._inputs = RunTaskInputReader()
        self._lock = Lock()

    def active_run_ids(self, project_root: Path) -> list[str]:
        """Observe one project's current candidates in canonical path order."""
        project_root = project_root.resolve()
        with self._lock:
            previous = self._terminal.pop(project_root, {})
            active, terminal = self._scan(project_root, previous)
            if terminal:
                if len(self._terminal) == self._max_projects:
                    self._terminal.popitem(last=False)
                self._terminal[project_root] = terminal
        return active

    def _scan(
        self, project_root: Path, previous: dict[str, _TerminalRun]
    ) -> tuple[list[str], dict[str, _TerminalRun]]:
        active: list[tuple[Path, str]] = []
        terminal: dict[str, _TerminalRun] = {}
        now = time.monotonic()
        # Reserve room for observed entries even in an overflowing history.
        # An evicted or untracked Run is always read on discovery.
        new_slots = self._max_terminal_runs - len(previous)
        root = self._inputs.run_directory(project_root)
        if not root.is_dir():
            return [], terminal
        try:
            entries = os.scandir(root)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return [], terminal
        with entries:
            for entry in entries:
                path = root / entry.name / "run.yaml"
                try:
                    if not entry.is_dir():
                        continue
                except PermissionError:
                    # Path.glob stops scanning this directory in this case.
                    break
                except OSError:
                    if not path.parent.is_dir():
                        continue
                try:
                    cached = previous.get(entry.name)
                    stamp = _readable_stamp(path)
                    if (
                        cached is not None
                        and stamp == cached[0]
                        and now - cached[1] < _MAX_OBSERVATION_AGE_SECONDS
                    ):
                        terminal[entry.name] = cached
                        continue
                    status, run_id = self._inputs.read_run_activity(path)
                    if run_id is not None:
                        active.append((path, run_id))
                    elif (
                        status in TERMINAL_RUN_STATUSES
                        and stamp is not None
                        and (cached is not None or new_slots > 0)
                        and stamp == _readable_stamp(path)
                    ):
                        # Pair the terminal status with a stable file observation.
                        terminal[entry.name] = (stamp, now)
                        if cached is None:
                            new_slots -= 1
                except (FileNotFoundError, NotADirectoryError, _RunMetadataDenied):
                    # Publication and removal can race the scan. A later pass
                    # observes the current directory and never reuses this entry.
                    continue
        return [run_id for _, run_id in sorted(active)], terminal
