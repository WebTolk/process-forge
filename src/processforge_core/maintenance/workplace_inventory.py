"""Inventory one frozen Workplace owner and its independent cold copy."""

from __future__ import annotations

import os
import stat
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from ..agents.presence import AgentPresenceReader
from ..agents.registry import AgentWorkplaceRegistry
from ..common.ids import safe_id
from ..history.store import History
from ..runtime.execution_admission import (
    ExecutionAdmission,
    prepare_registry_owner,
    try_registry_file_lock,
)
from ..runtime.host_registry import HostRegistry, route_identity
from ..runtime.metrics import Budget
from ..runtime.observation_inputs import WorkerObservationInputService
from ..runtime_service_state import RuntimeServiceStateStore
from .contracts import MaintenanceError
from .execution_migration import _digest
from .import_checks import isolated_bytes, isolated_file, optional_stat
from .journal_scan import _check_links, _snapshot

MAX_DOCUMENTS = 10_000
MAX_BYTES = 64 * 1024**2
CURRENT = Path("runtime/current-sessions")
Archive = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Origin:
    """Keep the original store identity and routes from the checked registry."""

    store_id: str
    routes: tuple[tuple[Path, str | None], ...]


def require_offline(root: Path) -> None:
    """Reject live and uncertain service state even with external approval."""
    runtime = root / "runtime/pf-runtime"
    _check_links(runtime, "migration_source_symlink")
    if optional_stat(runtime / "runtime.lock") is not None:
        raise MaintenanceError("workplace_import_not_admitted")
    service = runtime / "service.json"
    if isolated_file(service) is None:
        return
    try:
        state = RuntimeServiceStateStore._control(service)
    except (OSError, ValueError) as error:
        raise MaintenanceError("storage_runtime_state_invalid") from error
    pid = state.get("pid")
    if state.get("status") != "stopped" or (
        pid is not None
        and (
            type(pid) is not int
            or not 0 < pid < 2**32
            or WorkerObservationInputService().process_pid_running(pid)
        )
    ):
        raise MaintenanceError("workplace_import_not_admitted")


def _guard(path: Path) -> None:
    """A permanent lock guard has no data and must never alias a document."""
    info = isolated_file(path)
    if info is not None and info.st_size:
        raise MaintenanceError("workplace_import_file_invalid")


@contextmanager
def offline_admission(*roots: Path) -> Iterator[None]:
    """Take the selected Workplace gates in stable order."""
    admission = ExecutionAdmission()
    with ExitStack() as locks:
        for root in sorted(roots):
            require_offline(root)
            runtime = root / "runtime/pf-runtime"
            _guard(runtime / ".execution-admission.lock.guard")
            # ExecutionAdmission can read and retire a stale owner on entry.
            isolated_file(runtime / ".execution-admission.lock")
            if isolated_file(HostRegistry(root).path) is None:
                raise MaintenanceError("workplace_import_source_invalid")
            locks.enter_context(admission.workplace(root))
        yield


@contextmanager
def lease_admission(root: Path) -> Iterator[None]:
    """Hold the v1 Director lock only while its original directory is open."""
    leases = AgentWorkplaceRegistry().workplace_agent_leases_dir(root)
    _guard(leases / ".registry.lock.guard")
    info = optional_stat(leases)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise MaintenanceError("workplace_import_inventory_invalid")
    with ExitStack() as locks:
        try:
            result = locks.enter_context(
                try_registry_file_lock(
                    leases / "registry", owner=prepare_registry_owner()
                )
            )
        except OSError as error:
            raise MaintenanceError("workplace_import_not_admitted") from error
        if result != "acquired":
            raise MaintenanceError("workplace_import_not_admitted")
        yield


def _documents(
    directory: Path, *, agents: bool = False, leases: bool = False, locked: bool = False
) -> Generator[Path, None, None]:
    """Allow one level of agent names only. Never silently skip an entry."""
    _check_links(directory, "migration_source_symlink")
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            if leases and entry.name == ".registry.lock.guard":
                _guard(path)
                continue
            if leases and locked and entry.name == ".registry.lock":
                continue
            if agents and entry.is_dir(follow_symlinks=False):
                if safe_id(entry.name, "agent") != entry.name:
                    raise MaintenanceError("workplace_import_inventory_invalid")
                yield from _documents(path)
                continue
            if path.suffix != (".yaml" if leases else ".json"):
                raise MaintenanceError("workplace_import_inventory_invalid")
            yield path


def isolated_registry_files(root: Path, *, rollback: bool = False) -> tuple[Path, ...]:
    """Require a private cold registry and binding before SQLite opens it."""
    host = HostRegistry(root)
    files = (host.selector, host.witness, host.path)
    if any(isolated_file(path) is None for path in files):
        raise MaintenanceError("workplace_import_source_invalid")
    for suffix in ("-wal", "-shm", "-journal"):
        if optional_stat(Path(str(host.path) + suffix)) is not None:
            raise MaintenanceError("workplace_import_sidecar")
    if rollback:
        # Even a read-only WAL connection can create -wal and -shm. SQLite
        # file format 1.3.3 reserves header bytes 18 and 19 for these versions.
        try:
            with host.path.open("rb") as stream:
                if stream.read(20)[18:20] != b"\x01\x01":
                    raise MaintenanceError("workplace_import_source_invalid")
        except OSError as error:
            raise MaintenanceError("migration_source_unavailable") from error
    return files


def cold_registry(root: Path, *, rollback: bool = False) -> Archive:
    """Preserve the complete Host, including old routes, receipts and history."""
    return tuple(
        (path.relative_to(root).as_posix(), "sha256:" + _snapshot(path)["sha256"])
        for path in isolated_registry_files(root, rollback=rollback)
    )


def published_origin(root: Path, destination_id: str | None = None) -> Origin:
    """Validate the source with its owners without resolving cached project paths."""
    history = History(root, "workplace")
    try:
        database = history.database()
        if (
            database is None
            or not database.target.identity.store_id
            or (
                destination_id is not None
                and database.target.identity.store_id == UUID(destination_id).hex
            )
        ):
            raise MaintenanceError("workplace_import_source_invalid")
        state = HostRegistry(root).published_snapshot(budget=Budget(), sessions=True)
        if state is None or state["session_count"] != len(state["sessions"]):
            raise MaintenanceError("workplace_import_source_invalid")
        with history.connection() as connection:
            if connection is None:
                raise MaintenanceError("workplace_import_source_invalid")
        return Origin(
            database.target.identity.store_id,
            tuple(route_identity(item) for item in state["projects"]),
        )
    except MaintenanceError:
        raise
    except (ValueError, TypeError) as error:
        raise MaintenanceError("workplace_import_source_invalid") from error


def owner_directory(root: Path, *, presence: bool) -> Path:
    """Use the original writer's name even when reading an archived copy."""
    if presence:
        return AgentPresenceReader(root).directory
    return AgentWorkplaceRegistry().workplace_agent_leases_dir(root)


def _owner_paths(
    root: Path, directory: Path, presence: bool, locked: bool
) -> Generator[Path, None, None]:
    yield from _documents(
        directory, agents=presence, leases=not presence, locked=locked
    )
    if presence and optional_stat(root / CURRENT) is not None:
        yield from _documents(root / CURRENT)


def owner_inventory(
    root: Path,
    *,
    presence: bool,
    locked: bool = False,
    retired: Path | None = None,
    documents: dict[str, bytes] | None = None,
) -> Archive:
    """Pin every owner document under its original Workplace-relative name."""
    original = owner_directory(root, presence=presence)
    directory = retired or original
    total = 0
    checksums: list[tuple[str, str]] = []
    try:
        with closing(_owner_paths(root, directory, presence, locked)) as paths:
            for path in paths:
                if len(checksums) >= MAX_DOCUMENTS:
                    raise MaintenanceError("workplace_import_inventory_invalid")
                raw = isolated_bytes(path, 65536)
                if raw is None:
                    raise MaintenanceError("migration_source_changed")
                total += len(raw)
                if total > MAX_BYTES:
                    raise MaintenanceError("workplace_import_file_invalid")
                if retired is not None and path.is_relative_to(retired):
                    path = original / path.relative_to(retired)
                name = path.relative_to(root).as_posix()
                checksums.append((name, _digest(raw)))
                if documents is not None:
                    documents[name] = raw
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error
    return tuple(sorted(checksums))
