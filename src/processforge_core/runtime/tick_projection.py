"""Store the Inspector projection in an already prepared project database."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ..database import SchemaDefinition
from ..database.schema import _status
from ..maintenance.execution_migration import _hash
from ..project_journals import journal_database, open_journal
from ..sqlite_storage import JournalError
from .tick_summary import TickSummary

if TYPE_CHECKING:
    from ..maintenance.storage_migration import StorageMigrationHost

_DDL = (
    "CREATE TABLE inspector_tick_series("
    "slot INTEGER PRIMARY KEY, revision INTEGER NOT NULL UNIQUE, summary TEXT NOT NULL)",
    "CREATE TABLE inspector_tick_report("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), body BLOB NOT NULL)",
)
SCHEMA = SchemaDefinition(
    "inspector_ticks",
    1,
    _DDL,
    _hash({"namespace": "inspector_ticks", "version": 1, "statements": _DDL}),
)


@contextmanager
def tick_connection(
    host: StorageMigrationHost | None, path: Path, *, project: str | None = None
) -> Iterator[sqlite3.Connection]:
    """Require the selected main database and existing journal identity."""
    binding = journal_database(host, path, "events") if host is not None else None
    if binding is None:
        raise JournalError("tick_project_database_required")
    database, store_id = binding
    identity = database.target.identity
    if project is not None and project != identity.owner_id:
        raise JournalError("tick_project_mismatch")
    with open_journal(
        database,
        writable=project is not None,
        expected=("events", store_id),
        legacy_path=path.with_suffix(".ndjson"),
    ) as connection:
        if _status(connection, identity, (SCHEMA,)).state != "ready":
            raise JournalError("tick_projection_not_ready")
        yield connection


def current_tick(connection: sqlite3.Connection) -> TickSummary | None:
    """Read the latest aggregate and its report together using the revision index."""
    row = connection.execute(
        "SELECT s.revision, s.summary, r.body FROM inspector_tick_series s "
        "LEFT JOIN inspector_tick_report r ON r.singleton=1 "
        "ORDER BY s.revision DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    revision, encoded, report = row
    if not isinstance(report, bytes):
        raise JournalError("tick_report_missing")
    data = json.loads(encoded)
    return TickSummary(
        revision,
        data["first_id"],
        data["last_id"],
        datetime.fromisoformat(data["first_at"]),
        datetime.fromisoformat(data["last_at"]),
        datetime.fromisoformat(data["last_full_at"]),
        data["count"],
        data["signature"],
        tuple((task, attempt, reason) for task, attempt, reason in data["recovery"]),
        data["report_ref"],
        report,
    )


def save_tick(
    connection: sqlite3.Connection,
    summary: TickSummary,
    previous: TickSummary | None,
    *,
    history: bool,
) -> None:
    """Update one series in the admission transaction and keep only one report."""
    # With history off only slot zero changes. Historical series use the
    # positive revision of their first admission, even across a restart.
    slot = summary.revision - summary.count + 1 if history else 0
    encoded = json.dumps(
        {
            "first_id": summary.first_id,
            "last_id": summary.last_id,
            "first_at": summary.first_at.isoformat(),
            "last_at": summary.last_at.isoformat(),
            "last_full_at": summary.last_full_at.isoformat(),
            "count": summary.count,
            "signature": summary.signature,
            "recovery": summary.recovery,
            "report_ref": summary.report_ref,
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    connection.execute(
        "INSERT INTO inspector_tick_series(slot, revision, summary) VALUES(?, ?, ?) "
        "ON CONFLICT(slot) DO UPDATE SET revision=excluded.revision, summary=excluded.summary",
        (slot, summary.revision, encoded),
    )
    if previous is None or summary.report != previous.report:
        connection.execute(
            "INSERT INTO inspector_tick_report(singleton,body) VALUES(1,?) "
            "ON CONFLICT(singleton) DO UPDATE SET body=excluded.body",
            (summary.report,),
        )
