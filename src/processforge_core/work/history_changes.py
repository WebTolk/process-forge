"""Identify changed Work documents while their compatibility files are published."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from .start_intent import StartIntentError


def _safe(path: Path) -> Path:
    from ..maintenance.storage_migration import _safe as safe_path

    return safe_path(path)


def _scanned(directory: Path, *, optional: bool = True) -> list[os.DirEntry[str]]:
    """Only absence is optional. Path.glob can silently suppress unreadable directories."""
    try:
        with os.scandir(_safe(directory)) as children:
            return list(children)
    except FileNotFoundError as error:
        if optional:
            return []
        raise StartIntentError("work_history_source_unavailable") from error
    except OSError as error:
        raise StartIntentError("work_history_source_unavailable") from error


def entries(directory: Path, *, optional: bool = True) -> list[Path]:
    return sorted(
        directory / child.name for child in _scanned(directory, optional=optional)
    )


def changed_files(directory: Path, known: dict[str, str | None]) -> list[Path]:
    """List new names and changes to standalone sources; managed entries need no stat."""
    changed = []
    for entry in _scanned(directory):
        if not os.path.normcase(entry.name).endswith(".yaml"):
            continue
        identifier = Path(entry.name).stem
        if identifier in known:
            previous = known[identifier]
            if previous is None:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                # Win32 directory records may omit the file identity. Preserve
                # detection of replacements with identical size and timestamps.
                if os.name == "nt" and not info.st_ino:
                    info = os.stat(entry.path, follow_symlinks=False)
            except OSError as error:
                raise StartIntentError("work_history_source_unavailable") from error
            if previous == _signature(info):
                continue
        changed.append(directory / entry.name)
    return sorted(changed)


def directory_entry(path: Path) -> bool:
    try:
        return S_ISDIR(_safe(path).stat().st_mode)
    except OSError as error:
        raise StartIntentError("work_history_source_unavailable") from error


def source_signature(path: Path, *, optional: bool = False) -> str:
    try:
        info = _safe(path).stat()
    except FileNotFoundError as error:
        if optional:
            return ""
        raise StartIntentError("work_history_source_unavailable") from error
    except OSError as error:
        raise StartIntentError("work_history_source_unavailable") from error
    return _signature(info)


def _signature(info: os.stat_result) -> str:
    if not S_ISREG(info.st_mode):
        raise StartIntentError("work_history_source_invalid")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def publication_key(signature: str) -> str:
    """Keep the physical identity, size and write time that survive atomic rename."""
    return signature.rsplit(":", 1)[0]


def history_root(flow: Path) -> Path:
    return flow / "runs/.work-start-storage/history"


def tracks_work_documents(flow: Path) -> bool:
    return (history_root(flow).parent / "start-intent.json").exists()


def assignment_stamp(flow: Path) -> str:
    try:
        return str((flow / "assignments").stat().st_mtime_ns)
    except FileNotFoundError:
        return "absent"


def stamp_matches(root: Path, flow: Path) -> bool:
    try:
        return _safe(root / "assignments.stamp").read_text(
            encoding="ascii"
        ) == assignment_stamp(flow)
    except (FileNotFoundError, UnicodeDecodeError):
        return False


def write_stamp(root: Path, observed: str) -> None:
    _safe(root / "assignments.stamp").write_text(observed, encoding="ascii")


@contextmanager
def track_history_write(path: Path) -> Iterator[bool]:
    """Record a short-lived invalidation before the file changes, including on failure.

    File publication may already hold a transaction in the project database.
    This lock never opens SQLite and is released before returning to the caller.
    """
    if path.name == "run.yaml" and path.parent.parent.name == "runs":
        kind, identifier, flow = "run", path.parent.name, path.parents[2]
    elif path.suffix == ".yaml" and path.parent.name == "assignments":
        kind, identifier, flow = "assignment", path.stem, path.parents[1]
    else:
        yield False
        return
    root = history_root(flow)
    if not tracks_work_documents(flow):
        yield False
        return
    if not identifier or identifier in {".", ".."} or root.is_symlink():
        raise StartIntentError("work_history_source_invalid")
    from ..runtime.execution_admission import registry_file_lock

    _safe(root).mkdir(exist_ok=True)
    with registry_file_lock(root / "publication", stale_after_seconds=0):
        changes = root / kind
        changes.mkdir(exist_ok=True)
        if changes.is_symlink():
            raise StartIntentError("work_history_source_invalid")
        _safe(changes / identifier).touch()
        # A concurrent external rename may also have advanced the directory mtime.
        # Only the catalog acknowledges it after inspecting the directory.
        yield True
