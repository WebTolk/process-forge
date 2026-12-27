"""Pin a closed project Work catalog and its prepared store without opening SQLite."""

from __future__ import annotations

import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ..work.start_intent import MAX_START_BYTES, valid_identifier
from ..work.start_witness import DIRECTORY, FILENAMES
from .contracts import MaintenanceError
from .execution_migration import _digest, _hash
from .import_checks import isolated_bytes, isolated_file, optional_stat
from .journal_scan import _check_links, _snapshot, _stat_signature, execution_ordered

BINDING = "data/execution-storage.json"
STORE = "data/pf.sqlite3"
CAPSULES = "contexts/assignment-capsules"
HANDOFF_DOCUMENTS = frozenset(
    {
        "handoff.yaml",
        "input-manifest.yaml",
        "expected-output.yaml",
        "return-package.yaml",
    }
)
_MAX_DOCUMENTS = 10_000
_MAX_BYTES = 64 * 1024**2


@dataclass(frozen=True)
class WorkInventory:
    """Compare exact names and content, never timestamps or absolute paths."""

    fingerprint: str
    store_hash: str
    documents: dict[str, bytes] = field(repr=False, compare=False)


def _handoff_entries(directory: Path) -> Iterator[Path]:
    """Keep the same directory throughout enumeration and the bounded reads."""
    before = directory.lstat()
    if not stat.S_ISDIR(before.st_mode) or not before.st_ino:
        raise MaintenanceError("work_import_invalid_catalog")
    for path in execution_ordered(directory):
        # Reject aliases before inspecting extensions. Win32 trims terminal
        # dots and spaces, while POSIX preserves them in the directory entry.
        if path.name.endswith((".", " ")):
            raise MaintenanceError("work_import_invalid_catalog")
        yield path
    if _stat_signature(directory.lstat()) != _stat_signature(before):
        raise MaintenanceError("migration_source_changed")


def _handoff_sidecar(path: Path) -> Iterator[Path]:
    name = path.name.lower()
    if name.endswith((".lock", ".lock.guard")):
        yield path
    elif {"yaml", "yml"}.intersection(name.split(".")[1:]):
        raise MaintenanceError("work_import_invalid_catalog")
    elif stat.S_ISDIR(path.lstat().st_mode):
        for item in _handoff_entries(path):
            yield from _handoff_sidecar(item)
    elif isolated_file(path) is None:
        raise MaintenanceError("migration_source_changed")


def _handoff_paths(root: Path) -> Iterator[Path]:
    if optional_stat(root) is None:
        return
    for folder in _handoff_entries(root):
        if not stat.S_ISDIR(folder.lstat().st_mode):
            if folder.name.lower() == "runs":
                raise MaintenanceError("work_import_invalid_catalog")
            yield from _handoff_sidecar(folder)
            continue
        # Ownership documents and completion reports share this tree with
        # formal handoffs. Only package markers require the four witnesses.
        required = False
        nested = False
        seen: set[str] = set()
        for path in _handoff_entries(folder):
            if path.name in HANDOFF_DOCUMENTS:
                seen.add(path.name)
                yield path
            else:
                if path.name.lower() == "handoff.md":
                    required = True
                if stat.S_ISDIR(path.lstat().st_mode):
                    nested = True
                yield from _handoff_sidecar(path)
        if (required or seen) and (
            nested or not valid_identifier(folder.name) or seen != HANDOFF_DOCUMENTS
        ):
            raise MaintenanceError("work_import_invalid_catalog")


def _paths(flow: Path) -> Iterator[Path]:
    yield flow / "process-forge.yaml"
    yield flow / BINDING
    local = flow / "process-forge.local.yaml"
    if isolated_file(local) is not None:
        yield local

    yield from _handoff_paths(flow / "handoffs")

    for folder in ("assignments", CAPSULES, "continuations"):
        for path in execution_ordered(flow / folder):
            if folder == "continuations" and path.name == "selections":
                yield from execution_ordered(path)
            else:
                yield path

    for folder_path in execution_ordered(flow / "runs"):
        if not stat.S_ISDIR(folder_path.lstat().st_mode):
            if not folder_path.name.endswith(".lock.guard"):
                raise MaintenanceError("work_import_unexpected_entry")
            yield folder_path
            continue
        if folder_path.name == DIRECTORY:
            # Even an empty directory switches the file owner to indexed reads.
            # Enforce both witnesses on every source and backup pass.
            if any(isolated_file(folder_path / name) is None for name in FILENAMES):
                raise MaintenanceError("work_import_incomplete_index")
        elif (
            not valid_identifier(folder_path.name)
            or isolated_file(folder_path / "run.yaml") is None
        ):
            raise MaintenanceError("work_import_incomplete_run")
        for path in execution_ordered(folder_path):
            # Worker prompts are artifacts, outside the mutable Work catalog.
            if path.name == "worker-prompts" and stat.S_ISDIR(path.lstat().st_mode):
                continue
            yield path


def database_hash(path: Path) -> str:
    """Check a single regular database without creating WAL coordination files."""
    if isolated_file(path) is None:
        raise MaintenanceError("work_import_database_missing")
    return "sha256:" + str(_snapshot(path)["sha256"])


def inventory(project: Path) -> WorkInventory:
    """Read primary files once per pass while the host excludes all writers."""
    flow = project / ".pf"
    _check_links(flow, "migration_source_symlink")
    for suffix in ("-wal", "-shm", "-journal"):
        if optional_stat(flow / (STORE + suffix)) is not None:
            raise MaintenanceError("work_import_source_not_cold")
    store_hash = database_hash(flow / STORE)
    documents: dict[str, bytes] = {}
    total = 0
    for path in _paths(flow):
        if len(documents) >= _MAX_DOCUMENTS:
            raise MaintenanceError("work_import_catalog_too_large")
        raw = isolated_bytes(path, MAX_START_BYTES)
        if raw is None:
            raise MaintenanceError("migration_source_changed")
        name = path.name.lower()
        if name.endswith(".lock") or (name.endswith(".lock.guard") and raw):
            raise MaintenanceError("work_import_source_not_cold")
        total += len(raw)
        if total > _MAX_BYTES:
            raise MaintenanceError("work_import_catalog_too_large")
        documents[path.relative_to(flow).as_posix()] = raw
    entries = sorted((name, len(raw), _digest(raw)) for name, raw in documents.items())
    return WorkInventory(_hash((store_hash, entries)), store_hash, documents)
