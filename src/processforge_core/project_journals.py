"""Event and native-admission namespaces in an identity-bound project database."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .database import (
    Database,
    SchemaDefinition,
    SchemaManager,
)
from .database.schema import _status
from .database.sqlite import _APPLICATION_ID
from .maintenance.contracts import (
    MaintenanceError,
    StorageMigrationContext,
    StoreTarget,
)
from .maintenance.diagnostics import maintenance_origin
from .maintenance.execution_migration import _hash, _read
from .maintenance.project_event_publication import _sync_parent, publish_immutable_bytes
from .maintenance.storage_migration import _safe, _uuid
from .process_event_journal import SCHEMA as EVENT_SCHEMA
from .raw_hook_journal import SCHEMA as HOOK_SCHEMA
from .sqlite_storage import legacy_events_pending

if TYPE_CHECKING:
    from .maintenance.storage_migration import StorageMigrationHost

_DOMAINS = ("events", "raw")
_DDL = (
    "CREATE TABLE project_journal_domains(kind TEXT PRIMARY KEY, store_id TEXT NOT NULL UNIQUE)",
    "CREATE TABLE journal_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE project_journal_imports(plan_hash TEXT NOT NULL,table_name TEXT PRIMARY KEY,last_rowid INTEGER NOT NULL)",
    *EVENT_SCHEMA,
    *HOOK_SCHEMA,
)
PROJECT_JOURNALS = SchemaDefinition(
    "project_journals",
    1,
    _DDL,
    _hash({"namespace": "project_journals", "version": 1, "statements": _DDL}),
)


def is_project_database(connection: sqlite3.Connection) -> bool:
    """Check whether a native SQLite connection is a project database."""
    return connection.execute("PRAGMA application_id").fetchone()[0] == _APPLICATION_ID


def metadata_key(connection: sqlite3.Connection, domain: str, key: str) -> str:
    """Scope a metadata key to its domain in a unified project database."""
    return f"{domain}.{key}" if is_project_database(connection) else key


def _project_root(context: StorageMigrationContext) -> Path:
    project = context.project_root
    if project is None:
        raise MaintenanceError("storage_project_required")
    return project


def bound_database(
    host: StorageMigrationHost, context: StorageMigrationContext, main: StoreTarget
) -> Database | None:
    """Resolve the authoritative database bound to the project context."""
    from .executions.composition import _fresh_initialization
    from .project.metadata import ProjectMetadataReader

    if main.scope != "project":
        raise MaintenanceError("storage_project_required")
    project = _project_root(context)
    flow = ProjectMetadataReader(project).flow_root()
    path = _safe(flow / "data/execution-storage.json")
    if not path.exists():
        if main.target.exists():
            raise MaintenanceError("execution_storage_not_ready")
        return None
    with maintenance_origin("project"):
        binding = _read(path)
    marker = _fresh_initialization(flow)
    if marker is not None and (
        marker["state"] != "ready" or marker["binding"] != binding
    ):
        raise MaintenanceError("execution_storage_not_ready")
    if binding.get("schema_version") != 1 or host.service.execution_factory is None:
        raise MaintenanceError("execution_binding_conflict")
    return host.service.execution_factory(context, main).database


def unified_layout(project: Path) -> bool:
    """A fresh receipt or a published migration selects the new write authority."""
    from .maintenance.fresh_project import _receipt
    from .project.metadata import ProjectMetadataReader

    receipt = _receipt(project)
    if receipt is not None and receipt["schema_version"] == 2:
        return True
    directory = (
        ProjectMetadataReader(project).flow_root() / "maintenance/project-database-v1"
    )
    return (
        _safe(directory / "plan.json").is_file()
        or _safe(directory / "verified.json").is_file()
    )


def journal_database(
    host: StorageMigrationHost,
    path: Path,
    kind: str,
    *,
    context: StorageMigrationContext | None = None,
) -> tuple[Database, str] | None:
    """Select the database owning the requested project journal."""
    context = context if context is not None else host.context
    selected = next((t for t in context.targets if t.target == path), None)
    if selected is None or selected.scope != "project" or selected.kind != kind:
        return None
    main = next((t for t in context.targets if t.kind == "main"), None)
    if main is None:
        return None
    if not unified_layout(_project_root(context)):
        return None
    expected = expected_journal_id(context, selected)
    database = bound_database(host, context, main)
    if database is None:
        raise MaintenanceError("execution_storage_not_ready")
    return database, expected


def creation_journal_id(
    context: StorageMigrationContext, target: StoreTarget
) -> str | None:
    """Return the existing creation receipt's identity for this journal."""
    from .maintenance.fresh_project import _domain, _receipt

    receipt = _receipt(_project_root(context))
    if receipt is None:
        return None
    if receipt["state"] != "ready":
        raise MaintenanceError("execution_storage_not_ready")
    # A binding mismatch leaves ownership unresolved. Only the matching
    # receipt's own domain can prove a local target conflict.
    if receipt["project_id"] != target.owner_id or receipt["workplace"] != str(
        context.workplace_root or ""
    ):
        raise MaintenanceError("storage_fresh_target_conflict")
    return _domain(receipt, target)["store_id"]


def expected_journal_id(context: StorageMigrationContext, target: StoreTarget) -> str:
    """Resolve the identity from the creation receipt or consolidation plan."""
    from .project.metadata import ProjectMetadataReader

    created = creation_journal_id(context, target)
    if created is not None:
        return created
    flow = ProjectMetadataReader(_project_root(context)).flow_root()
    with maintenance_origin("project"):
        plan = _read(_safe(flow / "maintenance/project-database-v1/plan.json"))
    if (
        plan.get("project") != target.owner_id
        or plan.get("namespace") != PROJECT_JOURNALS.checksum
    ):
        raise MaintenanceError("project_journal_plan_conflict")
    with maintenance_origin("project"):
        return _uuid(plan["sources"][target.kind]["store_id"])


def inventory(
    host: StorageMigrationHost,
    context: StorageMigrationContext,
    main: StoreTarget,
    journals: list[StoreTarget],
) -> list[dict[str, Any]]:
    """Expose unified domains to the existing maintenance commands after cutover."""
    from .project.metadata import ProjectMetadataReader

    project = _project_root(context)
    if not unified_layout(project):
        return []
    flow = ProjectMetadataReader(project).flow_root()
    if (
        not (flow / "data/execution-storage.json").is_file()
        or not main.target.is_file()
    ):
        return []
    db = bound_database(host, context, main)
    if db is None:
        return []
    with SchemaManager._driver(db)._admin(
        db.target, mode="ro", timeout_ms=db.timeout_ms
    ) as con:
        status = _status(con, db.target.identity, (PROJECT_JOURNALS,))
        if not any(row[0] == PROJECT_JOURNALS.namespace for row in status.versions):
            return []
        if status.state != "ready":
            raise MaintenanceError("project_journal_schema_unsupported")
        require_execution(con, db)
        ids = require_domains(
            con,
            {target.kind: expected_journal_id(context, target) for target in journals},
        )
        legacy = next(
            (
                target.target.with_suffix(".ndjson")
                for target in journals
                if target.kind == "events"
            ),
            None,
        )
        blocker = journal_import_blocker(con, legacy)
        if blocker:
            raise MaintenanceError(blocker)
    return [
        {
            "kind": target.kind,
            "scope": "project",
            "target_relative_path": main.target_relative_path,
            "state": "ready",
            "store_id": ids[target.kind],
        }
        for target in journals
    ]


def require_execution(connection: sqlite3.Connection, database: Database) -> None:
    """Check that the execution storage domain is initialized."""
    from .executions.schema import EXECUTION_SCHEMA

    identity = database.target.identity
    if (
        _status(connection, identity, (EXECUTION_SCHEMA,)).state != "ready"
        or not connection.execute(
            "SELECT 1 FROM execution_state WHERE singleton=1 AND project_id=? "
            "AND authority='sql' AND readiness='ready' AND active_coverage='complete'",
            (identity.owner_id,),
        ).fetchone()
    ):
        raise MaintenanceError("execution_storage_not_ready")


@maintenance_origin("project")
def require_domains(
    connection: sqlite3.Connection, expected: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Require the requested journal domains in a unified database."""
    rows = connection.execute(
        "SELECT kind,store_id FROM project_journal_domains ORDER BY kind"
    ).fetchall()
    if tuple(row[0] for row in rows) != _DOMAINS:
        raise MaintenanceError("project_journal_migration_required")
    ids = {kind: _uuid(store_id) for kind, store_id in rows}
    if expected is not None and any(
        ids.get(kind) != store_id for kind, store_id in expected.items()
    ):
        raise MaintenanceError("storage_identity_conflict")
    return ids


def journal_import_blocker(
    connection: sqlite3.Connection,
    legacy_path: Path | None,
) -> str | None:
    """Return the outstanding file-import obligation for this unified journal."""
    if (
        connection.execute(
            "SELECT count(*) FROM journal_metadata WHERE key IN "
            "('events.migration_state','raw.migration_state') AND value='ready'"
        ).fetchone()[0]
        != 2
    ):
        return "journal_migration_incomplete"
    if legacy_path is not None and legacy_events_pending(legacy_path, connection):
        return "journal_migration_required"
    return None


@contextmanager
def open_journal(
    database: Database,
    *,
    writable: bool,
    expected: tuple[str, str] | Mapping[str, str] | None = None,
    migrating: bool = False,
    legacy_path: Path | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open the selected journal with its bound native storage access."""
    mode: Literal["ro", "rw"] = "rw" if writable else "ro"
    driver = SchemaManager._driver(database)
    with driver._admin(database.target, mode=mode, timeout_ms=10000) as db:
        require_execution(db, database)
        state = _status(db, database.target.identity, (PROJECT_JOURNALS,))
        if state.state != "ready":
            raise MaintenanceError("project_journal_migration_required")
        if isinstance(expected, tuple):
            expected = {expected[0]: expected[1]}
        require_domains(db, expected)
        if not migrating:
            blocker = journal_import_blocker(db, legacy_path)
            if blocker:
                raise MaintenanceError(blocker)
        db.row_factory = sqlite3.Row
        yield db


def initialize_fresh_domains(
    host: StorageMigrationHost, ids: dict[str, str], *, create: bool
) -> None:
    """Initialize the journal domains of a newly bound database."""
    context = host.context
    main = next(t for t in context.targets if t.kind == "main")
    db = bound_database(host, context, main)
    if db is None or sorted(ids) != list(_DOMAINS):
        raise MaintenanceError("execution_storage_not_ready")
    manager = SchemaManager()
    with manager._driver(db)._admin(
        db.target, mode="rw" if create else "ro", timeout_ms=10000
    ) as con:
        con.execute("BEGIN IMMEDIATE" if create else "BEGIN")
        state = _status(con, db.target.identity, (PROJECT_JOURNALS,))
        if create and state.state == "migration_required":
            if any(row[0] == PROJECT_JOURNALS.namespace for row in state.versions):
                raise MaintenanceError("project_journal_schema_unsupported")
            manager._register(con, (PROJECT_JOURNALS,))
            for kind, store_id in ids.items():
                con.execute(
                    "INSERT INTO project_journal_domains VALUES(?,?)",
                    (kind, _uuid(store_id)),
                )
                con.executemany(
                    "INSERT INTO journal_metadata VALUES(?,?)",
                    [
                        (f"{kind}.history_count", "0"),
                        (f"{kind}.migration_state", "ready"),
                    ],
                )
        elif state.state != "ready":
            raise MaintenanceError("project_journal_migration_required")
        require_domains(con, ids)
        con.commit()


def archive_payload(journal: Path, record: str) -> str:
    """Publish immutable UTF-8 before committing the optional archive reference."""
    data = record.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    directory = _safe(journal.parent / "raw-archive" / digest[:2])
    directory.mkdir(parents=True, exist_ok=True)
    for parent in (directory, directory.parent, directory.parent.parent):
        _sync_parent(parent)
    path = _safe(directory / digest)
    publish_immutable_bytes(path, data)
    return "sha256:" + digest


def read_payload(journal: Path, value: str) -> str:
    """Read a stored journal payload and verify its content reference."""
    if not value.startswith("sha256:"):
        return value
    digest = value.removeprefix("sha256:")
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise MaintenanceError("raw_archive_reference_invalid")
    path = _safe(journal.parent / "raw-archive" / digest[:2] / digest)
    try:
        data = path.read_bytes()
    except FileNotFoundError as error:
        raise MaintenanceError("raw_archive_unavailable") from error
    if hashlib.sha256(data).hexdigest() != digest:
        raise MaintenanceError("raw_archive_content_changed")
    return data.decode("utf-8")
