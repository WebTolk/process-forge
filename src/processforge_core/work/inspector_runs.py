"""Bounded Run discovery for repeated automatic Inspector passes."""

from __future__ import annotations

import os
import stat
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from ..common.file_change_time import (
    file_change_time,
    settled_file_change_time,
    supports_file_change_time_reuse,
)
from ..process_execution import TERMINAL_RUN_STATUSES
from .consistency import RunTaskInputReader

_FileStamp = tuple[int, int, int, int]
_RunStamp = tuple[_FileStamp, int]
_TerminalRun = tuple[_RunStamp, float]
_MAX_OBSERVATION_AGE_SECONDS = 60.0


def _file_stamp(info: os.stat_result) -> _FileStamp | None:
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _opened_stamp(fd: int, expected: _FileStamp) -> _RunStamp | None:
    observed_ns = time.time_ns()
    try:
        opened = os.fstat(fd)
        if _file_stamp(opened) != expected:
            return None
        changed = file_change_time(fd, opened)
        if changed is not None and settled_file_change_time(changed, observed_ns):
            return expected, changed
    except OSError:
        pass
    return None


class InspectorRunDiscovery:
    """Reuse terminal observations within one Runtime's discovery reader."""

    def __init__(
        self, *, max_projects: int = 16, max_terminal_runs: int = 4096
    ) -> None:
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

    def _observe(
        self, path: Path, cached: _TerminalRun | None, track: bool, now: float
    ) -> tuple[str | None, _TerminalRun | None]:
        try:
            info = path.stat()
        except PermissionError:
            # Canonical glob discovery skips entries denied at the metadata check.
            return None, None
        except OSError:
            # Preserve the canonical reader's handling of missing and invalid paths.
            return self._inputs.read_run_activity(path)[1], None
        if not stat.S_ISREG(info.st_mode):
            return None, None

        expected = _file_stamp(info) if track else None
        # A fresh open checks read access even when a terminal observation is reused.
        with path.open(encoding="utf-8", errors="replace") as stream:
            stamp = (
                _opened_stamp(stream.fileno(), expected)
                if expected is not None
                else None
            )
            if (
                cached is not None
                and stamp == cached[0]
                and now - cached[1] < _MAX_OBSERVATION_AGE_SECONDS
            ):
                return None, cached
            text = stream.read()
            if stamp is not None and _opened_stamp(stream.fileno(), stamp[0]) != stamp:
                stamp = None

        status, run_id = self._inputs.read_run_activity(path, text=text)
        if stamp is not None and status in TERMINAL_RUN_STATUSES:
            try:
                if _file_stamp(path.stat()) == stamp[0]:
                    return None, (stamp, now)
            except OSError:
                pass
        return run_id, None

    def _scan(
        self, project_root: Path, previous: dict[str, _TerminalRun]
    ) -> tuple[list[str], dict[str, _TerminalRun]]:
        active: list[tuple[Path, str]] = []
        terminal: dict[str, _TerminalRun] = {}
        now = time.monotonic()
        reuse = supports_file_change_time_reuse()
        # Reserve room for observed entries even in an overflowing history.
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
                cached = previous.get(entry.name)
                try:
                    run_id, observation = self._observe(
                        path,
                        cached,
                        reuse and (cached is not None or new_slots > 0),
                        now,
                    )
                except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                    # Publication or removal can race directory discovery.
                    continue
                if run_id is not None:
                    active.append((path, run_id))
                elif observation is not None:
                    terminal[entry.name] = observation
                    if cached is None:
                        new_slots -= 1
        return [run_id for _, run_id in sorted(active)], terminal
