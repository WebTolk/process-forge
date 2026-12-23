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
from .journal_scan import _check_links, _snapshot, _stat_signature

MAX_DOCUMENTS = 10_000
MAX_BYTES = 64 * 1024**2
CURRENT = Path("runtime/current-sessions")
Archive = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Origin:
    """Keep the original store identity and routes from the checked registry."""

    store_id: str
    routes: tuple[tuple[Path, str | None], ...]


def _absent_or_stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error


def _isolated_file(path: Path) -> os.stat_result | None:
    """Check an optional file without following redirects or accepting aliases."""
    _check_links(path, "migration_source_symlink")
    info = _absent_or_stat(path)
    if info is not None and (
        not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
    ):
        raise MaintenanceError("workplace_import_file_invalid")
    return info


def isolated_bytes(path: Path, limit: int) -> bytes | None:
    """Read one optional bounded file with a single identity check on each side."""
    before = _isolated_file(path)
    if before is None:
        return None
    if before.st_size > limit:
        raise MaintenanceError("execution_source_too_large")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            opened.st_nlink != 1
            or _stat_signature(opened)[:4] != _stat_signature(before)[:4]
        ):
            raise MaintenanceError("migration_source_changed")
        raw = stream.read(limit + 1)
    after = _isolated_file(path)
    if (
        after is None
        or _stat_signature(after) != _stat_signature(before)
        or len(raw) != before.st_size
    ):
        raise MaintenanceError("migration_source_changed")
    return raw


def require_offline(root: Path) -> None:
    """Reject live and uncertain service state even with external approval."""
    runtime = root / "runtime/pf-runtime"
    _check_links(runtime, "migration_source_symlink")
    if _absent_or_stat(runtime / "runtime.lock") is not None:
        raise MaintenanceError("workplace_import_not_admitted")
    service = runtime / "service.json"
    if _isolated_file(service) is None:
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
    info = _isolated_file(path)
    if info is not None and info.st_size:
        raise MaintenanceError("workplace_import_file_invalid")


@contextmanager
def offline_admission(
    source: Path, destination: Path, *, presence: bool
) -> Iterator[None]:
    """Take both gates in stable order, then the v1 Director writer lock."""
    admission = ExecutionAdmission()
    with ExitStack() as locks:
        for root in sorted((source, destination)):
            require_offline(root)
            runtime = root / "runtime/pf-runtime"
            _guard(runtime / ".execution-admission.lock.guard")
            # ExecutionAdmission can read and retire a stale owner on entry.
            _isolated_file(runtime / ".execution-admission.lock")
            if _isolated_file(HostRegistry(root).path) is None:
                raise MaintenanceError("workplace_import_source_invalid")
            locks.enter_context(admission.workplace(root))
        if not presence:
            leases = AgentWorkplaceRegistry().workplace_agent_leases_dir(source)
            _guard(leases / ".registry.lock.guard")
            info = _absent_or_stat(leases)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise MaintenanceError("workplace_import_inventory_invalid")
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


def isolated_registry_files(root: Path) -> tuple[Path, ...]:
    """Require a private cold registry and binding before SQLite opens it."""
    host = HostRegistry(root)
    files = (host.selector, host.witness, host.path)
    if any(_isolated_file(path) is None for path in files):
        raise MaintenanceError("workplace_import_source_invalid")
    for suffix in ("-wal", "-shm", "-journal"):
        if _absent_or_stat(Path(str(host.path) + suffix)) is not None:
            raise MaintenanceError("workplace_import_sidecar")
    return files


def _cold_registry(root: Path) -> Archive:
    """Preserve the complete Host, including old routes, receipts and history."""
    return tuple(
        (path.relative_to(root).as_posix(), "sha256:" + _snapshot(path)["sha256"])
        for path in isolated_registry_files(root)
    )


def _published(root: Path, destination_id: str) -> Origin:
    """Validate the source with its owners without resolving cached project paths."""
    history = History(root, "workplace")
    try:
        database = history.database()
        if (
            database is None
            or not database.target.identity.store_id
            or database.target.identity.store_id == UUID(destination_id).hex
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


def _owner_paths(
    root: Path, presence: bool, original: bool
) -> Generator[Path, None, None]:
    if presence:
        yield from _documents(AgentPresenceReader(root).directory, agents=True)
        if _absent_or_stat(root / CURRENT) is not None:
            yield from _documents(root / CURRENT)
    else:
        directory = AgentWorkplaceRegistry().workplace_agent_leases_dir(root)
        yield from _documents(directory, leases=True, locked=original)


def inventory(
    root: Path,
    *,
    presence: bool,
    destination_id: str | None,
    documents: dict[str, bytes] | None = None,
) -> tuple[Archive, Origin | None]:
    """Pin every source file. Only the original is opened as a bound registry."""
    original = destination_id is not None
    total = 0
    checksums: list[tuple[str, str]] = []
    try:
        registry = _cold_registry(root)
        origin = (
            _published(root, destination_id) if destination_id is not None else None
        )
        with closing(_owner_paths(root, presence, original)) as paths:
            for path in paths:
                if len(checksums) >= MAX_DOCUMENTS:
                    raise MaintenanceError("workplace_import_inventory_invalid")
                raw = isolated_bytes(path, 65536)
                if raw is None:
                    raise MaintenanceError("migration_source_changed")
                total += len(raw)
                if total > MAX_BYTES:
                    raise MaintenanceError("workplace_import_file_invalid")
                name = path.relative_to(root).as_posix()
                checksums.append((name, _digest(raw)))
                if documents is not None:
                    documents[name] = raw
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error
    if not checksums:
        raise MaintenanceError("workplace_import_empty")
    return registry + tuple(sorted(checksums)), origin
