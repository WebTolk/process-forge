"""Bounded historical capture reuse for automatic Inspector observations."""

from __future__ import annotations

import os
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from ..project.metadata import ProjectMetadataReader
from .collection import (
    _CAPTURE_READ_ERRORS,
    CapturedAttempt,
    CapturedAttemptReader,
    _capture_selection,
    _CaptureSelection,
)
from .input import MAX_BYTES

_MAX_ENTRIES = 512
_MAX_CACHED_BYTES = 8 * 1024 * 1024
_MAX_METADATA_AGE_SECONDS = 60.0
_FileStamp = tuple[int, int, int, int]

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation_time", ctypes.c_longlong),
            ("access_time", ctypes.c_longlong),
            ("write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    _file_basic_info = 0  # FILE_INFO_BY_HANDLE_CLASS.FileBasicInfo
    _query_file_info = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    _query_file_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _query_file_info.restype = wintypes.BOOL

    def _change_time(fd: int, info: os.stat_result) -> int | None:
        # Windows st_ctime is creation time. Query the actual change time
        # on the handle that proves the caller still has read access.
        basic = _FileBasicInfo()
        if _query_file_info(
            msvcrt.get_osfhandle(fd),
            _file_basic_info,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
        ):
            return int(basic.change_time) or None
        return None
else:

    def _change_time(fd: int, info: os.stat_result) -> int | None:
        return info.st_ctime_ns or None


class _FileIdentityUnavailable(Exception):
    """The filesystem did not supply an identity usable for memoization."""


@dataclass(frozen=True)
class _ProofFile:
    path: Path
    stamp: _FileStamp
    change_time: int | None
    raw: bytes


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _file_stamp(info: os.stat_result) -> _FileStamp:
    if (
        not stat.S_ISREG(info.st_mode)
        or _is_reparse_point(info)
        or info.st_size > MAX_BYTES
    ):
        raise ValueError("capture_proof_file_invalid")
    if not info.st_ino:
        raise _FileIdentityUnavailable
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_proof(
    path: Path, stamp: _FileStamp, previous: _ProofFile | None = None
) -> _ProofFile:
    with path.open("rb") as stream:
        fd = stream.fileno()
        opened = os.fstat(fd)
        if _file_stamp(opened) != stamp:
            raise ValueError("capture_proof_changed")
        changed = _change_time(fd, opened)
        if (
            previous is not None
            and changed is not None
            and previous.stamp == stamp
            and previous.change_time == changed
        ):
            raw = previous.raw
        else:
            raw = stream.read(stamp[2] + 1)
            current = os.fstat(fd)
            if _file_stamp(current) != stamp or _change_time(fd, current) != changed:
                raise ValueError("capture_proof_changed")
    if len(raw) != stamp[2] or _file_stamp(path.lstat()) != stamp:
        raise ValueError("capture_proof_changed")
    return _ProofFile(path, stamp, changed, raw)


def _proof_directories(project: Path, files: list[_ProofFile]) -> tuple[Path, ...]:
    directories = {project}
    for proof in files:
        for parent in proof.path.parents:
            if parent == project:
                break
            directories.add(parent)
    return tuple(sorted(directories, key=lambda path: len(path.parts)))


@dataclass(frozen=True)
class _MemoEntry:
    selection: _CaptureSelection
    project_id: str
    observation: CapturedAttempt
    files: tuple[_ProofFile, ...]
    directories: tuple[Path, ...]
    byte_count: int
    verified_at: float

    def proofs_match(self, *, check_bytes: bool = False) -> bool:
        # Check each shared ancestor before opening the known proof files. The
        # full reader already resolved these paths within the correct roots.
        for directory in self.directories:
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
                return False
        # A current open still checks read access. On filesystems without a
        # usable change time we compare exact bytes on every observation.
        for previous in self.files:
            stamp = _file_stamp(previous.path.lstat())
            candidate = None if check_bytes else previous
            if (
                stamp != previous.stamp
                or _read_proof(previous.path, stamp, candidate) != previous
            ):
                return False
        return True


class InspectorCaptureMemo:
    """Reuse verified historical facts for the lifetime of one Runtime instance."""

    def __init__(self) -> None:
        self._entries: OrderedDict[tuple[str, str, str], _MemoEntry] = OrderedDict()
        self._byte_count = 0
        self._lock = Lock()

    def read(
        self,
        project_root: Path,
        task: dict[str, Any],
        state: dict[str, Any],
        *,
        run_id: str,
    ) -> CapturedAttempt | None:
        """Observe while the caller holds the attempt lifecycle lock."""
        try:
            selection = _capture_selection(task, state, run_id)
            if selection is None:
                return None
            project = project_root.resolve()
            key = str(project), run_id, selection.reference.assignment_id
            with self._lock:
                entry = self._entries.pop(key, None)
                if entry is not None:
                    self._byte_count -= entry.byte_count

            project_id = ProjectMetadataReader(project).project_id()
            if (
                entry is None
                or entry.selection != selection
                or entry.project_id != project_id
                or time.monotonic() - entry.verified_at >= _MAX_METADATA_AGE_SECONDS
                or not entry.proofs_match()
            ):
                entry = self._verify(project, project_id, selection)
                if entry is None:
                    return None

            if entry.byte_count <= _MAX_CACHED_BYTES:
                with self._lock:
                    prior = self._entries.pop(key, None)
                    if prior is not None:
                        self._byte_count -= prior.byte_count
                    while (
                        len(self._entries) >= _MAX_ENTRIES
                        or self._byte_count + entry.byte_count > _MAX_CACHED_BYTES
                    ):
                        _, evicted = self._entries.popitem(last=False)
                        self._byte_count -= evicted.byte_count
                    self._entries[key] = entry
                    self._byte_count += entry.byte_count
            return entry.observation
        except _FileIdentityUnavailable:
            return CapturedAttemptReader(project_root).read(task, state, run_id=run_id)
        except _CAPTURE_READ_ERRORS:
            return None

    @staticmethod
    def _verify(
        project: Path, project_id: str, selection: _CaptureSelection
    ) -> _MemoEntry | None:
        files: list[_ProofFile] = []

        def read_file(path: Path) -> bytes:
            proof = _read_proof(path, _file_stamp(path.lstat()))
            files.append(proof)
            return proof.raw

        observation = CapturedAttemptReader._read(
            project, selection, read_file=read_file, project_id=project_id
        )
        if observation is None:
            return None
        # Pin the exact bytes the verifier used, then reopen after parsing to
        # exclude a proof that changed during verification. Prepared input and
        # capsule bind the context ID as well as the run, assignment and attempt.
        entry = _MemoEntry(
            selection,
            project_id,
            observation,
            tuple(files),
            _proof_directories(project, files),
            sum(len(proof.raw) for proof in files),
            time.monotonic(),
        )
        return entry if entry.proofs_match(check_bytes=True) else None
