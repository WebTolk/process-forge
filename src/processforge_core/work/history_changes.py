"""Identify changed Work documents while their compatibility files are published."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .start_intent import StartIntentError


def _safe(path: Path) -> Path:
    from ..maintenance.storage_migration import _safe as safe_path

    return safe_path(path)


def history_root(flow: Path) -> Path:
    return flow / "runs/.work-start-storage/history"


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


def write_stamp(root: Path, flow: Path) -> None:
    _safe(root / "assignments.stamp").write_text(
        assignment_stamp(flow), encoding="ascii"
    )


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
    if not (root.parent / "start-intent.json").exists():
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
        if kind == "assignment" and not stamp_matches(root, flow):
            _safe(root / "discover").touch()
        try:
            yield True
        finally:
            if kind == "assignment":
                write_stamp(root, flow)
