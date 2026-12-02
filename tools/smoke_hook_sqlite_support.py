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
    return journal_path(project, "runtime/events/events.sqlite3")


def events(project: Path) -> list[Any]:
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


def remove_event(project: Path, event_id: str) -> None:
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
