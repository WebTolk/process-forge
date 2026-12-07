"""Explicit, noncreating selection of project execution storage.

Binding is routing evidence only. SQL owns readiness and execution facts. A
bound but unavailable store must never fall back to a status-file projection.
"""

from __future__ import annotations

import json
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from ..configuration import ConfigurationProvider
from ..configuration.database import DatabaseConfig
from ..database import (
    Database,
    DatabaseError,
    DatabaseFactory,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaManager,
    SqlStatement,
)
from ..database.contracts import SqlSession
from ..project.configuration_inputs import ProjectConfigurationReader
from ..project.metadata import ProjectMetadataReader
from .model import ExecutionError, ExecutionRecord
from .schema import EXECUTION_SCHEMA
from .sqlite_repository import SQLiteExecutionRepository

if TYPE_CHECKING:
    from ..work.start_store import StartStore


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _contained(root: Path, relative: str) -> Path:
    """Reject traversal, aliases and reparse points before any target open."""
    posix, windows = PurePosixPath(relative), PureWindowsPath(relative)
    if (
        not relative
        or "\x00" in relative
        or "\\" in relative
        or posix.is_absolute()
        or windows.drive
        or any(part in {".", ".."} for part in relative.split("/"))
    ):
        raise ExecutionError("execution_storage_not_ready")
    target = root.joinpath(*posix.parts)
    for path in (target, *target.parents):
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise ExecutionError("execution_storage_not_ready")
        if path == root:
            break
    else:
        raise ExecutionError("execution_storage_not_ready")
    return target


@dataclass(frozen=True)
class ExecutionStorage:
    """Operation-local route; construction alone performs no I/O."""

    authority: str
    repository: SQLiteExecutionRepository | None = None


class _WorkAllocationDatabase(Database):
    """Keep publication and attempt allocation in the same writer as the pinned execution adapter."""

    def __init__(
        self, store: StartStore, run_id: str, task_id: str, generation: int
    ) -> None:
        database = store.database
        super().__init__(
            database.driver, database.target, timeout_ms=database.timeout_ms
        )
        self._store = store
        self._run_id = run_id
        self._task_id = task_id
        self._generation = generation

    @contextmanager
    def transaction(self, *, deadline: float | None = None) -> Iterator[SqlSession]:
        from ..work.history_catalog import WorkHistoryCatalog
        from ..work.start_intent import StartIntentError

        store = self._store
        reason = ""
        allocation_error: Exception | None = None
        with (
            ExitStack() as locks,
            store.database.transaction(deadline=deadline) as session,
        ):
            storage = SQLiteExecutionRepository(store.database, store.project_id)
            state = storage._writable(session, self._generation)
            if state["active_coverage"] == "complete":
                try:
                    catalog = WorkHistoryCatalog(store.database, store.flow)
                    reason = catalog.observe_execution_sources(
                        session, locks, self._run_id, self._task_id
                    )
                    if not reason:
                        store.admit_allocation(session, self._run_id, self._task_id)
                except (ExecutionError, StartIntentError) as error:
                    reason = error.code
            if not reason:
                try:
                    with session.savepoint():
                        yield session
                except Exception as error:
                    allocation_error = error
        # A refused attempt can roll back its own writes while retiring another owner.
        if allocation_error is not None:
            raise allocation_error
        if reason:
            raise ExecutionError(reason)


class _ProjectExecutionRepository(SQLiteExecutionRepository):
    """Check project write reservations when an attempt first becomes current."""

    def __init__(
        self, database: Database, project_id: str, project: Path, flow: Path
    ) -> None:
        super().__init__(database, project_id)
        self._project = project
        self._flow = flow

    def allocate_attempt(
        self, run_id: str, task_id: str, payload_json: str, *, generation: int
    ) -> ExecutionRecord:
        from ..work.start_store import StartStore

        store = StartStore(self.database, self._project, self._flow, self.project_id)
        database = _WorkAllocationDatabase(store, run_id, task_id, generation)
        return SQLiteExecutionRepository(database, self.project_id).allocate_attempt(
            run_id, task_id, payload_json, generation=generation
        )

    def _save(self, session: SqlSession, record: ExecutionRecord) -> ExecutionRecord:
        if record.phase == "starting":
            from ..work.start_store import StartStore

            key = record.key
            current = session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM execution_current WHERE project_id=? AND run_id=? AND task_id=? AND attempt=?",
                    (key.project_id, key.run_id, key.task_id, key.attempt),
                )
            )
            if current is None:
                StartStore(
                    self.database, self._project, self._flow, self.project_id
                ).admit_execution(session, key.run_id, key.task_id)
        return super()._save(session, record)


def restore_collected_manual(
    repository: SQLiteExecutionRepository, expected: ExecutionRecord
) -> ExecutionRecord:
    """Restore a legacy projection after its original completion proof was verified."""
    from .projection import canonical_json, compatibility_payload

    with repository.database.transaction() as session:
        repository._writable(session, expected.generation)
        record = repository._cas(
            session, expected.key, expected.revision, expected.generation
        )
        payload = compatibility_payload(record.payload_json, record.key)
        if (
            record.phase != "prepared"
            or record.launch_token is not None
            or record.process is not None
            or record.collection != "failed"
            or payload["status"] != "failed"
        ):
            raise ExecutionError("execution_activity_unknown")
        payload.update(status="manual_required", failure_reason=None)
        return repository._save(
            session,
            replace(
                record,
                collection="collected",
                revision=record.revision + 1,
                payload_json=canonical_json(payload),
            ),
        )


def _execution_profile(config: DatabaseConfig | None) -> tuple[str, str, int]:
    """Select the exact immutable alias shared by reads, migration and init."""
    profile_id, relative, timeout = "project_main", "data/pf.sqlite3", 100
    if config is not None:
        profile_id = config.defaults.get("project_main", profile_id)
        profile = config.profiles.get(profile_id)
        if profile is not None:
            if profile.scope != "project":
                raise DatabaseError("database_profile_invalid")
            relative, timeout = profile.path, profile.timeout_ms
        elif config.profiles or config.defaults:
            raise DatabaseError("database_profile_invalid")
    return profile_id, relative, timeout


def _fresh_initialization(flow: Path) -> dict[str, object] | None:
    """Read a bounded durable initializer fence, without creating anything."""
    marker = _contained(flow, "maintenance/execution-initialization.json")
    try:
        with marker.open("rb") as stream:
            raw = stream.read(65537)
    except FileNotFoundError:
        return None
    try:
        document = json.loads(raw, object_pairs_hook=_pairs)
        if (
            len(raw) > 65536
            or not isinstance(document, dict)
            or set(document) != {"schema_version", "state", "binding"}
            or type(document["schema_version"]) is not int
            or document["schema_version"] != 1
            or document["state"] not in {"pending", "ready"}
            or not isinstance(document["binding"], dict)
        ):
            raise ValueError("invalid initializer")
        return document
    except (ValueError, TypeError):
        raise ExecutionError("execution_storage_not_ready") from None


def select_execution_storage(
    project_root: Path,
    workplace_root: Path | None = None,
    *,
    configuration: ConfigurationProvider | None = None,
    deadline: float | None = None,
) -> ExecutionStorage:
    """Read exact binding/profile/envelope; create no files, DDL or services.

    No binding and no execution namespace selects compatibility mode. An
    unbound execution namespace, corrupt store or changed profile refuses.
    The returned repository validates SQL readiness on each operation.
    """
    metadata = ProjectMetadataReader(project_root)
    flow = metadata.flow_root()
    provider = configuration or ProjectConfigurationReader().configuration_provider(
        project_root, workplace_root
    )
    config = provider.current()
    database_config = config.database
    profile_id, relative, timeout = _execution_profile(database_config)
    target = _contained(flow, relative)
    binding_path = _contained(flow, "data/execution-storage.json")
    initializer = _fresh_initialization(flow)
    if initializer is not None and initializer["state"] == "pending":
        raise ExecutionError("execution_storage_not_ready")
    try:
        with binding_path.open("rb") as stream:
            raw = stream.read(65537)
    except FileNotFoundError:
        binding = None
    else:
        try:
            if len(raw) > 65536:
                raise ValueError("oversize binding")
            binding = json.loads(raw, object_pairs_hook=_pairs)
            if (
                not isinstance(binding, dict)
                or set(binding)
                != {
                    "schema_version",
                    "project_id",
                    "store_id",
                    "profile_id",
                    "target_relative_path",
                }
                or type(binding["schema_version"]) is not int
                or binding["schema_version"] != 1
                or binding["profile_id"] != profile_id
                or binding["target_relative_path"] != relative
            ):
                raise ValueError("invalid binding")
        except (ValueError, TypeError):
            raise ExecutionError("execution_storage_not_ready") from None
    if initializer is not None and initializer["binding"] != binding:
        raise ExecutionError("execution_storage_not_ready")
    if binding is None and not target.exists():
        return ExecutionStorage("legacy")
    manifest = metadata.manifest()
    project = manifest.get("project")
    project_id = project.get("id") if isinstance(project, dict) else None
    if not isinstance(project_id, str) or not project_id.strip():
        raise ExecutionError("project_identity_required")
    if binding is not None and binding["project_id"] != project_id:
        raise ExecutionError("execution_identity_conflict")
    identity = DatabaseIdentity(
        None if binding is None else binding["store_id"], "project", project_id
    )
    database = Database(
        DatabaseFactory.resolve_driver(database_config),
        DatabaseTarget(target, identity),
        timeout_ms=timeout,
    )
    if binding is None:
        status = SchemaManager().inspect(database, ())
        if status.state != "ready" or any(
            item[0] == "execution" for item in status.versions
        ):
            raise ExecutionError("execution_storage_not_ready")
        return ExecutionStorage("legacy")

    repository = _ProjectExecutionRepository(database, project_id, project_root, flow)
    # A deadline-bounded guard calls current directly: it validates namespace,
    # singleton and current rows in one SQL snapshot, without redundant inspect.
    if deadline is None:
        if SchemaManager().inspect(database, (EXECUTION_SCHEMA,)).state != "ready":
            raise ExecutionError("execution_storage_not_ready")
        if not repository.readiness().ready:
            raise ExecutionError("execution_storage_not_ready")
    return ExecutionStorage("sql", repository)


def _initialize_fresh_execution_storage(
    project_root: Path,
    workplace_root: Path | None,
    *,
    configuration: ConfigurationProvider,
) -> None:
    """Initialize only inside the acknowledged new-flow admission boundary.

    The host establishes physical fresh-root creation before calling.
    This function is never a read-path fallback and does not launch workers.
    Binding precedes DDL, so interruption leaves an exact blocked route.
    """
    from uuid import uuid4

    from ..database import SqlStatement
    from ..maintenance.execution_migration import EXECUTION_MIGRATION_SCHEMA, _atomic
    from ..maintenance.journal_scan import _exclusive_bytes
    from ..runtime.execution_admission import ExecutionAdmission

    if not ExecutionAdmission.held(project_root, workplace_root):
        raise ExecutionError("execution_storage_not_ready")
    metadata = ProjectMetadataReader(project_root)
    flow = metadata.flow_root()
    owner = metadata.manifest().get("project")
    project_id = owner.get("id") if isinstance(owner, dict) else None
    if not isinstance(project_id, str) or not project_id.strip():
        raise ExecutionError("project_identity_required")
    profile_id, relative, _timeout = _execution_profile(
        configuration.current().database
    )
    target = _contained(flow, relative)
    binding_path = _contained(flow, "data/execution-storage.json")
    if binding_path.exists() or target.exists():
        raise ExecutionError("execution_storage_not_ready")
    attempts = _contained(flow, "runtime/agent-runs")
    if attempts.exists() and next(attempts.iterdir(), None) is not None:
        raise ExecutionError("execution_activity_unknown")
    identity = DatabaseIdentity(uuid4().hex, "project", project_id)
    database = DatabaseFactory.from_profile(
        configuration.current().database, profile_id, DatabaseTarget(target, identity)
    )
    binding = {
        "schema_version": 1,
        "project_id": project_id,
        "store_id": identity.store_id,
        "profile_id": profile_id,
        "target_relative_path": relative,
    }
    binding_path.parent.mkdir(parents=True, exist_ok=True)
    marker = _contained(flow, "maintenance/execution-initialization.json")
    marker.parent.mkdir(parents=True, exist_ok=True)
    _exclusive_bytes(
        marker,
        (
            json.dumps(
                {"schema_version": 1, "state": "pending", "binding": binding},
                sort_keys=True,
            )
            + "\n"
        ).encode(),
    )
    _exclusive_bytes(
        binding_path, (json.dumps(binding, sort_keys=True) + "\n").encode()
    )
    SchemaManager().initialize(database, (EXECUTION_SCHEMA, EXECUTION_MIGRATION_SCHEMA))
    with database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_state(singleton,project_id,generation,authority,readiness,"
                "active_coverage,revision,next_history_seq,migration_id,plan_checksum) "
                "VALUES(1,?,1,'sql','ready','complete',0,1,NULL,NULL)",
                (project_id,),
            )
        )
    _atomic(marker, {"schema_version": 1, "state": "ready", "binding": binding})


def _repair_fresh_execution_storage(
    project_root: Path,
    workplace_root: Path | None,
    *,
    configuration: ConfigurationProvider,
    _verify: Callable[[], None] | None = None,
) -> bool:
    """Repair only the exact durable fresh initializer, never reclassify a root."""
    from ..database import SqlStatement
    from ..maintenance.execution_migration import (
        EXECUTION_MIGRATION_SCHEMA,
        _atomic,
        _read,
    )
    from ..runtime.execution_admission import ExecutionAdmission

    flow = ProjectMetadataReader(project_root).flow_root()
    marker = _contained(flow, "maintenance/execution-initialization.json")
    if not marker.exists():
        return False
    with ExecutionAdmission().maintenance(project_root, workplace_root):
        if _verify is not None:
            _verify()
        document = _read(marker)
        if (
            set(document) != {"schema_version", "state", "binding"}
            or document["schema_version"] != 1
            or document["state"] not in {"pending", "ready"}
        ):
            raise ExecutionError("execution_storage_not_ready")
        binding = document["binding"]
        profile_id, relative, _timeout = _execution_profile(
            configuration.current().database
        )
        owner = ProjectMetadataReader(project_root).manifest().get("project")
        project_id = owner.get("id") if isinstance(owner, dict) else None
        if (
            not isinstance(binding, dict)
            or set(binding)
            != {
                "schema_version",
                "project_id",
                "store_id",
                "profile_id",
                "target_relative_path",
            }
            or (
                binding.get("schema_version"),
                binding.get("project_id"),
                binding.get("profile_id"),
                binding.get("target_relative_path"),
            )
            != (1, project_id, profile_id, relative)
        ):
            raise ExecutionError("execution_storage_not_ready")
        path = _contained(flow, "data/execution-storage.json")
        if not path.exists():
            from ..maintenance.journal_scan import _exclusive_bytes

            _exclusive_bytes(
                path, (json.dumps(binding, sort_keys=True) + "\n").encode()
            )
        if _read(path) != binding:
            raise ExecutionError("execution_storage_not_ready")
        database = DatabaseFactory.from_profile(
            configuration.current().database,
            profile_id,
            DatabaseTarget(
                _contained(flow, relative),
                DatabaseIdentity(binding["store_id"], "project", binding["project_id"]),
            ),
        )
        schemas = (EXECUTION_SCHEMA, EXECUTION_MIGRATION_SCHEMA)
        status = SchemaManager().inspect(database, schemas)
        if status.state == "missing":
            SchemaManager().initialize(database, schemas)
        elif status.state != "ready":
            raise ExecutionError("execution_storage_not_ready")
        repository = SQLiteExecutionRepository(database, binding["project_id"])
        with database.transaction() as session:
            state = session.fetch_one(
                SqlStatement(
                    "SELECT authority,readiness,active_coverage,generation FROM execution_state WHERE singleton=1"
                )
            )
            if state is None:
                if (
                    session.fetch_one(
                        SqlStatement("SELECT 1 FROM execution_attempts LIMIT 1")
                    )
                    is not None
                ):
                    raise ExecutionError("execution_activity_unknown")
                session.execute(
                    SqlStatement(
                        "INSERT INTO execution_state VALUES(1,?,1,'sql','ready','complete',0,1,NULL,NULL)",
                        (binding["project_id"],),
                    )
                )
            elif (state["authority"], state["readiness"], state["active_coverage"]) != (
                "sql",
                "ready",
                "complete",
            ):
                raise ExecutionError("execution_storage_not_ready")
        if not repository.readiness().ready:
            raise ExecutionError("execution_storage_not_ready")
        if _verify is not None:
            _verify()
        _atomic(marker, {"schema_version": 1, "state": "ready", "binding": binding})
        return True
