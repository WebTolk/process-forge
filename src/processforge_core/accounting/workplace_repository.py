"""Accounting queries and writes in the identity-checked workplace registry."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from ..database import SchemaManager
from ..history.store import History
from ..history.workplace import accounting_owner
from ..sqlite_storage import transaction
from .storage import (
    _COLUMNS,
    _SCHEMA,
    APPLICATION_ID,
    SCHEMA_VERSION,
    AccountingStorageError,
    SchemaVersionError,
    SQLiteAccountingRepository,
)


class WorkplaceRepository(SQLiteAccountingRepository):
    """Store accounting data in the verified database owned by a Workplace."""

    def __init__(self, owner: History, origin_id: str, *, writable: bool) -> None:
        """Bind the owner database and its declared accounting origin."""
        self.owner = owner
        self.origin_id = origin_id
        self.writable = writable
        database = owner.database()
        if database is None:
            raise AccountingStorageError("accounting_database_missing")
        self.path = database.target.path
        self.driver = SchemaManager._driver(database)
        self.busy_timeout_ms = database.timeout_ms

    @staticmethod
    def _verify(connection: sqlite3.Connection) -> None:
        for table, expected in _COLUMNS.items():
            if {
                r[1] for r in connection.execute(f"PRAGMA table_info({table})")
            } != expected:
                raise SchemaVersionError("accounting_schema_incomplete")

    @contextmanager
    def _database(
        self, *, writable: bool = False, initializing: bool = False
    ) -> Iterator[sqlite3.Connection]:
        if writable and not self.writable:
            raise PermissionError("read_only_accounting")
        with self.owner.connection(write=writable, caller_transaction=True) as con:
            if con is None or not accounting_owner(con, self.origin_id, create=False):
                raise AccountingStorageError("accounting_origin_missing")
            con.row_factory = sqlite3.Row
            yield con

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """Read accounting records from a verified workplace snapshot."""
        with self._database() as con:
            self._verify(con)
            yield con

    def backup(self, destination: Path) -> None:
        """A usage backup contains only accounting tables, at one read snapshot."""
        if not destination.is_absolute():
            raise ValueError("backup destination must be absolute")
        with destination.open("xb"):
            pass
        try:
            with (
                self.snapshot() as source,
                closing(sqlite3.connect(destination)) as dst,
                transaction(dst),
            ):
                dst.execute("PRAGMA foreign_keys=ON")
                dst.execute(f"PRAGMA application_id={APPLICATION_ID}")
                dst.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                for ddl in _SCHEMA:
                    dst.execute(ddl)
                # Use only the bundled accounting tables and bind each row.
                for table in _COLUMNS:
                    rows = source.execute(f'SELECT * FROM "{table}"')  # nosec B608
                    params = ",".join("?" for _ in rows.description)
                    dst.executemany(f'INSERT INTO "{table}" VALUES({params})', rows)  # nosec B608
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
