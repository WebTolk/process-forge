"""Inspect fixture SQL and inject missing effects without using a Core adapter.

The public command under test owns journal admission. These independent fixture
assertions read its persisted output; they neither initialize nor adopt stores.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def journal_path(project: Path, legacy: str) -> Path:
    """Resolve the current bound journal database or its legacy location."""
    flow = Path(project) / ".pf"
    binding = flow / "data/execution-storage.json"
    if binding.is_file():
        main = flow / json.loads(binding.read_bytes())["target_relative_path"]
        if main.is_file():
            with closing(sqlite3.connect(main.as_uri() + "?mode=ro", uri=True)) as sql:
                if sql.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='project_journal_domains'"
                ).fetchone():
                    return main
    return flow / legacy


def event_path(project: Path) -> Path:
    """Resolve the fixture database for project process events."""
    return journal_path(project, "runtime/events/events.sqlite3")


def events(project: Path) -> list[Any]:
    """Read event records in the fixture project."""
    path = event_path(project)
    if not path.is_file():
        return []
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as sql:
        return [
            json.loads(row[0])
            for row in sql.execute("SELECT record FROM events ORDER BY seq")
        ]


def history_records(database: Path, kind: str, stream: str | None = None) -> list[Any]:
    """Read persisted history records by kind and optional stream."""
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as sql:
        if not sql.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='history_records'"
        ).fetchone():
            return []
        # The optional filter is a literal and both input values are bound.
        rows = sql.execute(
            "SELECT stream,record FROM history_records WHERE kind=?"  # nosec B608
            + (" AND stream=?" if stream is not None else "")
            + " ORDER BY seq",
            (kind, stream) if stream is not None else (kind,),
        )
        records = []
        for actual_stream, body in rows:
            record = json.loads(body)
            if kind == "chat" and record.get("session_id") != actual_stream:
                raise AssertionError("Chat session differs from its stored stream")
            records.append(record)
        return records


def workplace_records(workplace: Path, kind: str) -> list[Any]:
    """Read shared history rows from the fixture's Workplace database."""
    return history_records(workplace / "runtime/pf-runtime-host/registry.sqlite3", kind)


def authoring_fingerprint(
    root: Path, database: Path, *, include_transactions: bool = True
) -> dict[str, str]:
    """Compare all durable rows, including WAL commits; exclude only permitted rollback evidence."""
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "authoring-transactions" in path.parts:
            continue
        if path in (Path(str(database) + "-wal"), Path(str(database) + "-shm")):
            continue
        key = path.relative_to(root).as_posix()
        if path != database:
            result[key] = hashlib.sha256(path.read_bytes()).hexdigest()
            continue
        digest = hashlib.sha256()
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as sql:
            sql.execute("BEGIN")
            for name, kind, definition in sql.execute(
                "SELECT name,type,sql FROM sqlite_schema ORDER BY name"
            ):
                digest.update(repr((name, kind, definition)).encode())
                if kind != "table":
                    continue
                predicate = ""
                if not include_transactions:
                    if name == "history_authoring_heads":
                        continue
                    if name == "history_records":
                        predicate = " WHERE kind!='authoring_transaction'"
                    elif name == "sqlite_sequence":
                        predicate = " WHERE name!='history_records'"
                # Quote introspected identifiers and append only literal filters.
                quoted = '"' + name.replace('"', '""') + '"'
                for row in sql.execute("SELECT * FROM " + quoted + predicate):  # nosec B608
                    digest.update(repr(row).encode())
        result[key] = digest.hexdigest()
    return result


def remove_event(project: Path, event_id: str) -> None:
    """Remove a fixture event and its admission marker to model an interrupted write."""
    path = event_path(project)
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
    ) as connection:
        with connection:
            assert (
                connection.execute(
                    "DELETE FROM admissions WHERE event_id=?", (event_id,)
                ).rowcount
                == 1
            )
            removed = connection.execute(
                "DELETE FROM events WHERE event_id=?", (event_id,)
            ).rowcount
            connection.execute(
                "DELETE FROM pending_dispatch WHERE event_id=?", (event_id,)
            )
            connection.execute(
                "UPDATE journal_metadata SET value=CAST(value AS INTEGER)-? WHERE key IN ('events.history_count','history_count')",
                (removed,),
            )


def raw_records(project: Path) -> list[Any]:
    """Read the fixture's persisted raw hook records."""
    path = journal_path(project, "runtime/agent-events/hooks.sqlite3")
    if not path.is_file():
        return []
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as sql:
        rows = sql.execute(
            "SELECT COALESCE(h.record, r.pending_record) FROM receipts r "
            "LEFT JOIN raw_events h ON h.raw_event_id=r.raw_event_id ORDER BY r.seq"
        )
        records = []
        for (value,) in rows:
            if value is None:
                continue
            if value.startswith("sha256:"):
                digest = value.removeprefix("sha256:")
                folder = Path(project) / ".pf/runtime/agent-events/raw-archive"
                body = (folder / digest[:2] / digest).read_bytes()
                assert hashlib.sha256(body).hexdigest() == digest
                value = body.decode("utf-8")
            records.append(json.loads(value))
        return records
