"""Durable rechecks for an admitted scheduler in a prepared Workplace registry.

Only coordination lives here. Domain facts and delivery receipts stay with their
owners. Process a returned batch outside the transaction and recheck authority
at the protected operation.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import time_ns
from uuid import uuid4

from processforge_core.database import Database, DatabaseError, SchemaDefinition
from processforge_core.maintenance.execution_migration import _hash
from processforge_core.runtime.state_contracts import ForeignSource, Key, Source
from processforge_core.runtime.workplace_state import WorkplaceState, workplace_state

DUE_OWNER = "scheduler.due_queue"
MAX_BATCH = 1000
_MAX_INT = 2**63 - 1
_DDL = (
    """CREATE TABLE runtime_rechecks (
        id INTEGER PRIMARY KEY,
        database_uuid TEXT NOT NULL,
        generation INTEGER NOT NULL,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        parts TEXT NOT NULL,
        ready_at INTEGER NOT NULL CHECK(typeof(ready_at) = 'integer'),
        revision INTEGER,
        nonce TEXT,
        pending_at INTEGER,
        UNIQUE (database_uuid, generation, project_id, kind, parts),
        CHECK ((revision IS NULL AND nonce IS NULL AND pending_at IS NULL)
            OR (typeof(revision) = 'integer' AND revision > 0 AND nonce IS NOT NULL)),
        CHECK (pending_at IS NULL OR typeof(pending_at) = 'integer')
    )""",
    """CREATE INDEX runtime_recheck_wake
        ON runtime_rechecks (database_uuid, generation, ready_at)""",
    """CREATE INDEX runtime_recheck_project
        ON runtime_rechecks (database_uuid, generation, project_id, ready_at)""",
    """CREATE TABLE runtime_recheck_cursor (
        database_uuid TEXT NOT NULL,
        generation INTEGER NOT NULL,
        last_project TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(typeof(revision) = 'integer' AND revision > 0),
        PRIMARY KEY (database_uuid, generation)
    ) WITHOUT ROWID""",
)
DUE_SCHEMA = SchemaDefinition(
    "runtime_due_queue",
    1,
    _DDL,
    _hash({"namespace": "runtime_due_queue", "version": 1, "statements": _DDL}),
)
_SCHEMAS = (DUE_SCHEMA,)

# ready_at is the free deadline or the exclusive end of the current reservation.
# The row ID breaks ties in insertion order. It never identifies a reservation.
_WAKE = """
    SELECT ready_at FROM runtime_rechecks
    WHERE database_uuid = ? AND generation = ?
    ORDER BY ready_at LIMIT 1
"""
_PICK = """
    SELECT id, kind, parts FROM runtime_rechecks
    WHERE database_uuid = ? AND generation = ? AND project_id = ? AND ready_at <= ?
    ORDER BY ready_at, id LIMIT 1
"""
_ENQUEUE = """
    INSERT INTO runtime_rechecks (database_uuid, generation, project_id, kind,
                                  parts, ready_at)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT (database_uuid, generation, project_id, kind, parts) DO UPDATE SET
        ready_at = CASE WHEN revision IS NULL THEN excluded.ready_at ELSE ready_at END,
        pending_at = CASE WHEN revision IS NOT NULL THEN excluded.ready_at END
    WHERE (revision IS NULL AND excluded.ready_at < ready_at)
       OR (revision IS NOT NULL AND
           (pending_at IS NULL OR excluded.ready_at < pending_at))
"""


def _utc_now() -> int:
    """Return whole UTC epoch seconds."""
    return time_ns() // 1_000_000_000


def _second(value: int) -> int:
    """Require an exact, signed SQLite integer."""
    if type(value) is not int or not -(_MAX_INT + 1) <= value <= _MAX_INT:
        raise ValueError("expected an integer UTC second in the SQL range")
    return value


def _positive(value: int) -> int:
    """Reject bool, zero, negative and overflowing counters."""
    if type(value) is not int or not 1 <= value <= _MAX_INT:
        raise ValueError("expected a positive SQL integer")
    return value


def _project(project_id: str) -> str:
    """Keep the caller's exact project identity."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("expected a project ID")
    return project_id


def _object(key: Key) -> tuple[str, str]:
    """Encode the ordered object components without joining opaque strings."""
    if not isinstance(key, Key):
        raise ValueError("expected a recheck key")
    return key.kind, json.dumps(key.parts, ensure_ascii=False, separators=(",", ":"))


def _key(kind: str, parts: str) -> Key:
    """Refuse a malformed or noncanonical stored identity before issuing it."""
    try:
        key = Key(kind, tuple(json.loads(parts)))
    except (TypeError, ValueError) as error:
        raise DatabaseError("database_corrupt") from error
    if _object(key) != (kind, parts):
        raise DatabaseError("database_corrupt")
    return key


@dataclass(frozen=True, slots=True)
class Reservation:
    """Match one issuance, even across a lost response and a recreated key."""

    source: Source
    project_id: str
    key: Key
    revision: int
    expires_at: int
    nonce: str


@dataclass(frozen=True, slots=True)
class DueQueue:
    """Coordinate rechecks of one scheduler source without starting any work."""

    database: Database
    source: Source
    clock: Callable[[], int] = _utc_now

    def __post_init__(self) -> None:
        """Check the logical owner without opening the registry."""
        if self.source.owner != DUE_OWNER:
            raise ForeignSource()
        _positive(self.source.generation)

    @property
    def _binding(self) -> tuple[str, int]:
        """Scope all indexes to this physical store and binding generation."""
        return self.source.database_uuid, self.source.generation

    def enqueue(self, project_id: str, key: Key, *, due_at: int | None = None) -> None:
        """Keep the earliest request, separately from any outstanding reservation."""
        identity = (*self._binding, _project(project_id), *_object(key))
        with workplace_state(
            self.database, self.source, write=True, schemas=_SCHEMAS
        ) as tx:
            due = _second(self.clock() if due_at is None else due_at)
            tx.connection.execute(_ENQUEUE, (*identity, due))

    def next_due(self) -> int | None:
        """Read the earliest possible wake-up, including recovery after a crash."""
        with workplace_state(self.database, self.source, schemas=_SCHEMAS) as tx:
            return self._next_due(tx)

    def _next_due(self, tx: WorkplaceState) -> int | None:
        """Use the same indexed minimum in a snapshot and under the writer gate."""
        row = tx.connection.execute(_WAKE, self._binding).fetchone()
        return None if row is None else _second(row[0])

    def reserve(
        self, budgets: Mapping[str, int], *, limit: int, ttl: int
    ) -> tuple[Reservation, ...]:
        """Take one turn per admitted project per round, up to its batch budget.

        Omitted and zero-budget projects are excluded. Resume after the last
        successful turn even if the previous batch contained just one key.
        Limit each write transaction to MAX_BATCH reservations.
        """
        if _positive(limit) > MAX_BATCH:
            raise ValueError("reservation batch too large")
        _positive(ttl)
        remaining = dict(budgets)
        for project, budget in remaining.items():
            _project(project)
            if type(budget) is not int or not 0 <= budget <= _MAX_INT:
                raise ValueError("invalid project budget")
        projects = sorted(p for p, budget in remaining.items() if budget)
        turns = deque(projects)
        batch: list[Reservation] = []
        with workplace_state(
            self.database, self.source, write=True, schemas=_SCHEMAS
        ) as tx:
            con = tx.connection
            now = _second(self.clock())
            expires_at = _second(now + ttl)
            first = self._next_due(tx)
            if not turns or first is None or first > now:
                return ()
            cursor = con.execute(
                "SELECT last_project, revision FROM runtime_recheck_cursor "
                "WHERE database_uuid = ? AND generation = ?",
                self._binding,
            ).fetchone()
            last, revision = cursor if cursor is not None else ("", 0)
            turns.rotate(-bisect_right(projects, last))
            while turns and len(batch) < limit:
                project = turns.popleft()
                row = con.execute(_PICK, (*self._binding, project, now)).fetchone()
                if row is None:
                    continue
                row_id, kind, parts = row
                revision = _positive(revision + 1)
                ticket = Reservation(
                    self.source,
                    project,
                    _key(kind, parts),
                    revision,
                    expires_at,
                    uuid4().hex,
                )
                # A recovery covers changes already due. A later change still
                # needs its own turn, even if the old worker never responded.
                con.execute(
                    "UPDATE runtime_rechecks SET ready_at = ?, revision = ?, "
                    "nonce = ?, "
                    "pending_at = CASE WHEN pending_at > ? THEN pending_at END "
                    "WHERE id = ?",
                    (expires_at, revision, ticket.nonce, now, row_id),
                )
                batch.append(ticket)
                remaining[project] -= 1
                if remaining[project]:
                    turns.append(project)

            if batch:
                con.execute(
                    "INSERT INTO runtime_recheck_cursor "
                    "(database_uuid, generation, last_project, revision) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (database_uuid, generation) "
                    "DO UPDATE SET last_project = excluded.last_project, "
                    "revision = excluded.revision",
                    (*self._binding, batch[-1].project_id, revision),
                )
        return tuple(batch)

    def acknowledge(self, ticket: Reservation) -> bool:
        """Consume this live reservation only, preserving any later request."""
        return self._finish(ticket)

    def retry(self, ticket: Reservation, *, due_at: int) -> bool:
        """Defer this attempt unless a newer signal already set its own deadline."""
        return self._finish(ticket, retry_at=_second(due_at))

    def release(self, ticket: Reservation) -> bool:
        """Yield this turn for immediate recovery unless superseded by a signal."""
        return self._finish(ticket, release=True)

    def _finish(
        self,
        ticket: Reservation,
        *,
        retry_at: int | None = None,
        release: bool = False,
    ) -> bool:
        """Return whether the exact, unexpired reservation was consumed."""
        if ticket.source != self.source:
            raise ForeignSource()
        if not isinstance(ticket.nonce, str) or not ticket.nonce:
            raise ValueError("invalid reservation nonce")
        identity = (
            *self._binding,
            _project(ticket.project_id),
            *_object(ticket.key),
            _positive(ticket.revision),
            ticket.nonce,
            _second(ticket.expires_at),
        )
        with workplace_state(
            self.database, self.source, write=True, schemas=_SCHEMAS
        ) as tx:
            con = tx.connection
            now = _second(self.clock())
            row = con.execute(
                "SELECT id, pending_at FROM runtime_rechecks "
                "WHERE database_uuid = ? AND generation = ? AND project_id = ? "
                "AND kind = ? AND parts = ? AND revision = ? AND nonce = ? "
                "AND ready_at = ? AND ready_at > ?",
                (*identity, now),
            ).fetchone()
            if row is None:
                return False
            row_id, due = row
            if due is None:
                due = now if release else retry_at
            if due is None:
                con.execute("DELETE FROM runtime_rechecks WHERE id = ?", (row_id,))
            else:
                con.execute(
                    "UPDATE runtime_rechecks SET ready_at = ?, revision = NULL, "
                    "nonce = NULL, pending_at = NULL WHERE id = ?",
                    (due, row_id),
                )
            return True
