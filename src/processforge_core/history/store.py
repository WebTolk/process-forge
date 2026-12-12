"""Identity-bound storage for ordered project and workplace history."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ..configuration import ConfigurationProvider
    from ..database import SQLiteDriver

from ..common.ids import opaque_identity_digest
from ..database import Database, SchemaDefinition, SchemaManager
from ..database.schema import _status
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..runtime.execution_admission import ExecutionAdmission
from ..sqlite_storage import transaction

Scope = Literal["project", "workplace"]

_DDL = (
    "CREATE TABLE history_control(singleton INTEGER PRIMARY KEY CHECK(singleton=1), state TEXT NOT NULL CHECK(state IN ('importing','ready')))",
    "CREATE TABLE history_records(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
    "stream TEXT NOT NULL, position INTEGER NOT NULL, item_id TEXT, role TEXT, turn TEXT, content_hash TEXT, "
    "record TEXT NOT NULL, UNIQUE(kind,stream,position))",
    "CREATE UNIQUE INDEX history_identity ON history_records(kind,stream,item_id) WHERE item_id IS NOT NULL",
    "CREATE INDEX history_roles ON history_records(kind,stream,role,position)",
    "CREATE INDEX history_turns ON history_records(kind,stream,role,content_hash,turn)",
    "CREATE TABLE history_authoring_heads(tx TEXT PRIMARY KEY, state TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES history_records(seq))",
    "CREATE TABLE history_diagnostic_segments(id INTEGER PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL, bytes INTEGER NOT NULL)",
    "CREATE TABLE history_output(stream TEXT NOT NULL, offset INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(stream,offset))",
    "CREATE TABLE history_output_files(path TEXT PRIMARY KEY, digest TEXT NOT NULL, bytes INTEGER NOT NULL)",
    "CREATE TABLE history_sources(path TEXT PRIMARY KEY, digest TEXT NOT NULL, bytes INTEGER NOT NULL, records INTEGER NOT NULL)",
    "CREATE TABLE history_source_lines(path TEXT NOT NULL, line INTEGER NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(path,line))",
    "CREATE INDEX history_source_entry ON history_source_lines(seq)",
)
SCHEMA = SchemaDefinition(
    "scoped_history",
    1,
    _DDL,
    _hash({"namespace": "scoped_history", "version": 1, "statements": _DDL}),
)


def encode(record: dict[str, Any]) -> str:
    """Serialize history payloads to stable JSON."""
    return json.dumps(
        record,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


@dataclass(frozen=True)
class History:
    """Resolve and transact with the history store for a project or workplace."""

    root: Path
    scope: Scope
    workplace: Path | None = None
    configuration: ConfigurationProvider | None = None
    driver: SQLiteDriver | None = None

    @property
    def directory(self) -> Path:
        """Locate history storage relative to the selected scope."""
        return self.root / ".pf" if self.scope == "project" else self.root

    def database(self, *, write: bool = False) -> Database | None:
        """Resolve the database owning this project or workplace history."""
        if self.scope == "workplace":
            from ..runtime.host_registry import HostRegistry

            registry = HostRegistry(self.root)
            identity = registry._marker()
            if identity is None:
                if not write:
                    if registry.witness.exists() or registry.path.exists():
                        raise MaintenanceError("history_workplace_registry_incomplete")
                    return None
                with ExecutionAdmission().workplace(self.root):
                    identity = registry.ensure()
            for suffix in ("-wal", "-shm", "-journal"):
                registry._safe(Path(str(registry.path) + suffix))
            selected = registry._database(registry.path, identity)
            if self.driver is not None:
                return Database(
                    self.driver, selected.target, timeout_ms=selected.timeout_ms
                )
            return selected

        from ..executions.composition import select_execution_storage

        route = select_execution_storage(
            self.root, self.workplace, configuration=self.configuration
        )
        if route.repository is None:
            if write:
                raise MaintenanceError("storage_migration_required")
            return None
        return route.repository.database

    def _prepare(
        self, con: sqlite3.Connection, db: Database, *, write: bool, migrate: bool
    ) -> bool:
        schemas: tuple[SchemaDefinition, ...] = (SCHEMA,)
        if self.scope == "workplace":
            from ..runtime.host_registry import _SCHEMA as host_schema
            from .workplace import NATIVE_SCHEMA

            if _status(con, db.target.identity, (host_schema,)).state != "ready":
                raise MaintenanceError("history_workplace_registry_incomplete")
            published = con.execute(
                "SELECT published FROM host_control WHERE singleton=1"
            ).fetchone()
            if published is None or published[0] != 1:
                raise MaintenanceError("history_workplace_registry_incomplete")
            schemas += (NATIVE_SCHEMA,)
        status = _status(con, db.target.identity, schemas)
        if status.state == "ready":
            row = con.execute(
                "SELECT state FROM history_control WHERE singleton=1"
            ).fetchone()
            if row is None or (row[0] != "ready" and not migrate):
                raise MaintenanceError("history_migration_incomplete")
            return True
        if status.state != "migration_required":
            raise MaintenanceError("history_schema_unsupported")
        known = {name: (version, digest) for name, version, digest in status.versions}
        if any(
            definition.namespace in known
            and known[definition.namespace] != (definition.version, definition.checksum)
            for definition in schemas
        ):
            raise MaintenanceError("history_schema_unsupported")
        if not write:
            return False
        from .migration import sources
        from .workplace import has_native_sources

        if not migrate and (
            next(sources(self), None) is not None or has_native_sources(self)
        ):
            raise MaintenanceError("history_migration_required")
        SchemaManager._register(
            con,
            tuple(
                definition
                for definition in schemas
                if definition.namespace not in known
            ),
        )
        con.execute(
            "INSERT OR IGNORE INTO history_control VALUES(1,?)",
            ("importing" if migrate else "ready",),
        )
        if self.scope == "workplace":
            from .workplace import initialize_raw

            initialize_raw(con, self)
        return True

    @contextmanager
    def connection(
        self,
        *,
        write: bool = False,
        migrate: bool = False,
        diagnostic: bool = False,
        caller_transaction: bool = False,
    ) -> Iterator[sqlite3.Connection | None]:
        """Open ready history or raise if a requested write cannot proceed."""
        admission = ExecutionAdmission()
        gate = (
            admission.project(self.root)
            if self.scope == "project"
            else admission.workplace(self.root)
        )
        with gate if write and not diagnostic else nullcontext():
            db = self.database(write=write)
            if db is None:
                yield None
                return
            mode: Literal["rw", "ro"] = "rw" if write else "ro"
            with SchemaManager._driver(db)._admin(
                db.target,
                mode=mode,
                timeout_ms=min(100, db.timeout_ms) if diagnostic else db.timeout_ms,
            ) as con:
                if not write:
                    con.execute("BEGIN")
                with transaction(con) if write else nullcontext():
                    ready = self._prepare(con, db, write=write, migrate=migrate)
                    if not (write and caller_transaction):
                        yield con if ready else None
                        return
                yield con

    @contextmanager
    def write_connection(
        self, *, migrate: bool = False, diagnostic: bool = False
    ) -> Iterator[sqlite3.Connection]:
        """Open a transactional history writer with a required database."""
        with self.connection(write=True, migrate=migrate, diagnostic=diagnostic) as con:
            if con is None:
                raise AssertionError("A history write requires an available store")
            yield con

    def append(
        self,
        kind: str,
        stream: str,
        record: dict[str, Any],
        *,
        item_id: str | None = None,
        diagnostic: bool = False,
    ) -> dict[str, Any]:
        """Append a history record using the configured write admission."""
        with self.write_connection(diagnostic=diagnostic) as con:
            if item_id is not None:
                existing = self.find(con, kind, stream, item_id)
                if existing is not None:
                    return existing[1]
            self.insert(con, kind, stream, record, item_id=item_id)
            return record

    @staticmethod
    def find(
        con: sqlite3.Connection, kind: str, stream: str, item_id: str
    ) -> tuple[int, dict[str, Any]] | None:
        """Read a record by its history kind, stream, and key."""
        row = con.execute(
            "SELECT position,record FROM history_records WHERE kind=? AND stream=? AND item_id=?",
            (kind, stream, item_id),
        ).fetchone()
        return (row[0], json.loads(row[1])) if row is not None else None

    @staticmethod
    def next_position(con: sqlite3.Connection, kind: str, stream: str) -> int:
        """Allocate the next ordinal position within a history stream."""
        row = con.execute(
            "SELECT position FROM history_records WHERE kind=? AND stream=? ORDER BY position DESC LIMIT 1",
            (kind, stream),
        ).fetchone()
        return row[0] + 1 if row else 1

    @classmethod
    def insert(
        cls,
        con: sqlite3.Connection,
        kind: str,
        stream: str,
        record: dict[str, Any],
        *,
        item_id: str | None = None,
        position: int | None = None,
    ) -> int:
        """Insert a normalized history record at the selected position."""
        message = record.get("message") if kind == "chat" else None
        role = message.get("role") if isinstance(message, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        digest = opaque_identity_digest(content) if isinstance(content, str) else None
        row = con.execute(
            "INSERT INTO history_records(kind,stream,position,item_id,role,turn,content_hash,record) VALUES(?,?,?,?,?,?,?,?)",
            (
                kind,
                stream,
                position
                if position is not None
                else cls.next_position(con, kind, stream),
                item_id,
                role,
                record.get("turn_id") if kind == "chat" else None,
                digest,
                encode(record),
            ),
        )
        sequence = row.lastrowid
        if sequence is None:
            raise AssertionError("The history insert did not return its sequence")
        return sequence

    def entries(self, kind: str, stream: str = "") -> Iterator[dict[str, Any]]:
        """Iterate the recorded entries of the selected history kind."""
        with self.connection() as con:
            if con is not None:
                for row in con.execute(
                    "SELECT record FROM history_records WHERE kind=? AND stream=? ORDER BY position",
                    (kind, stream),
                ):
                    yield json.loads(row[0])
