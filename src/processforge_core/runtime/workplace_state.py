"""Transactional Runtime state inside an existing Workplace Host registry.

This internal adapter admits no callers and installs no schema. Owners use one
context per operation and let failures escape it, including projection errors.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from ..database import Database, DatabaseError, SchemaDefinition, SchemaManager
from ..database.schema import _status
from ..history.store import History
from ..maintenance.execution_migration import _hash
from ..sqlite_storage import transaction
from .execution_admission import ExecutionAdmission
from .host_registry import HostRegistry
from .state_contracts import (
    Change,
    Cursor,
    CursorExpired,
    Fact,
    ForeignSource,
    Key,
    MessageConflict,
    Receipt,
    Snapshot,
    Source,
    StaleRevision,
    State,
    UnknownDelivery,
)

_KIND = "runtime_state"
_CURRENT = (
    "SELECT h.kind,h.stream,h.position,h.item_id,h.record,c.token,c.due_at,"
    "c.seq,r.seq,r.revision "
    "FROM runtime_state_current c LEFT JOIN history_records h ON h.seq=c.seq "
    "LEFT JOIN runtime_state_revisions r ON r.stream=c.stream AND r.token=c.token "
    "AND r.revision=(SELECT v.revision FROM runtime_state_revisions v "
    "WHERE v.stream=c.stream AND v.token=c.token ORDER BY v.revision DESC LIMIT 1) "
    "WHERE c.stream=?"
)
_DDL = (
    "CREATE TABLE runtime_state_sources("
    "owner TEXT PRIMARY KEY NOT NULL, generation INTEGER NOT NULL CHECK(generation>0), "
    "position INTEGER NOT NULL DEFAULT 0 CHECK(position>=0))",
    "CREATE TABLE runtime_state_revisions("
    "stream TEXT NOT NULL, token TEXT NOT NULL, revision INTEGER NOT NULL, "
    "seq INTEGER NOT NULL REFERENCES history_records(seq), "
    "PRIMARY KEY(stream,token,revision)) WITHOUT ROWID",
    "CREATE TABLE runtime_state_current("
    "stream TEXT NOT NULL, token TEXT NOT NULL, due_at INTEGER, "
    "seq INTEGER NOT NULL REFERENCES history_records(seq), "
    "PRIMARY KEY(stream,token)) WITHOUT ROWID",
    "CREATE INDEX runtime_state_due ON runtime_state_current(stream,due_at,token) "
    "WHERE due_at IS NOT NULL",
    "CREATE TABLE runtime_state_pending("
    "stream TEXT NOT NULL, target TEXT NOT NULL, position INTEGER NOT NULL, "
    "seq INTEGER NOT NULL REFERENCES history_records(seq), "
    "PRIMARY KEY(stream,target,position)) WITHOUT ROWID",
    "CREATE UNIQUE INDEX runtime_state_pending_seq ON runtime_state_pending(seq)",
)
SCHEMA = SchemaDefinition(
    _KIND,
    1,
    _DDL,
    _hash({"namespace": _KIND, "version": 1, "statements": _DDL}),
)


def _token(key: Key) -> str:
    """Preserve tuple boundaries and ordering, including prefixes and NULs."""
    # '/' sorts before any hex digit, just as a shorter component sorts first.
    return "/".join(part.encode().hex() for part in (key.kind, *key.parts))


def _limit(limit: int) -> int:
    """Require a positive integer before handing a page size to SQLite."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("limit must be positive")
    return min(limit, 2**63 - 1)


def _fact(change: Change, position: int) -> Fact:
    """Derive the committed revision from the accepted request."""
    state = State(change.key, change.expected + 1, change.value, change.due_at)
    return Fact(Cursor(change.source, position), change, state)


@dataclass(frozen=True, slots=True)
class WorkplaceState:
    """Expose the current snapshot and SQL connection for one owner's operation."""

    connection: sqlite3.Connection
    source: Source
    _stream: str

    @classmethod
    def bind(cls, connection: sqlite3.Connection, source: Source) -> WorkplaceState:
        """Check the owner's generation inside a validated Workplace transaction."""
        stream = json.dumps(
            (source.owner, source.database_uuid, source.generation),
            separators=(",", ":"),
        )
        store = cls(connection, source, stream)
        store._cursor()
        return store

    def _cursor(self) -> Cursor:
        """Validate the live binding and read its inclusive stream boundary."""
        row = self.connection.execute(
            "SELECT position FROM runtime_state_sources WHERE owner=? AND generation=?",
            (self.source.owner, self.source.generation),
        ).fetchone()
        if row is None:
            raise ForeignSource()
        return Cursor(self.source, row[0])

    def _decode(self, position: int, message_id: str, raw: str) -> Fact:
        """Recover the original admitted request from a single history record."""
        try:
            record = json.loads(raw)
            if (
                type(position) is not int
                or position < 1
                or not isinstance(record, dict)
                or not isinstance(record.get("parts"), list)
            ):
                raise DatabaseError("database_corrupt")
            change = Change(
                self.source,
                Key(record["kind"], tuple(record["parts"])),
                record["expected"],
                message_id,
                record["value"],
                record["due_at"],
                record["target"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise DatabaseError("database_corrupt") from error
        return _fact(change, position)

    def _message(self, message_id: str) -> tuple[int, Fact] | None:
        """Return the physical row ID and the fact at its stream position."""
        row = self.connection.execute(
            "SELECT seq,position,record FROM history_records "
            "WHERE kind=? AND stream=? AND item_id=?",
            (_KIND, self._stream, message_id),
        ).fetchone()
        if row is None:
            return None
        return row[0], self._decode(row[1], message_id, row[2])

    def prior(self, message_id: str) -> Fact | None:
        """Look up an accepted message independently of delivery and current state."""
        entry = self._message(message_id)
        return entry[1] if entry else None

    def previous(self, state: State) -> State | None:
        """Fetch the immediate predecessor of a current or historical revision."""
        if state.revision == 1:
            return None
        row = self.connection.execute(
            "SELECT h.kind,h.stream,h.position,h.item_id,h.record "
            "FROM runtime_state_revisions r JOIN history_records h ON h.seq=r.seq "
            "WHERE r.stream=? AND r.token=? AND r.revision=?",
            (self._stream, _token(state.key), state.revision - 1),
        ).fetchone()
        if row is None or row[:2] != (_KIND, self._stream):
            raise DatabaseError("database_corrupt")
        prior = self._decode(row[2], row[3], row[4]).state
        if prior.key != state.key or prior.revision != state.revision - 1:
            raise DatabaseError("database_corrupt")
        return prior

    def _states(self, rows: sqlite3.Cursor) -> Iterator[State]:
        """Check each current pointer against the last accepted revision of its key."""
        for row in rows:
            kind, stream, pos, message, record, token, due, seq, latest, revision = row
            if kind != _KIND or stream != self._stream or seq != latest:
                raise DatabaseError("database_corrupt")
            state = self._decode(pos, message, record).state
            if (
                token != _token(state.key)
                or due != state.due_at
                or state.revision != revision
            ):
                raise DatabaseError("database_corrupt")
            yield state

    def read(self, key: Key) -> State | None:
        """Return the single latest fact's state for an exact key."""
        identity = (self._stream, _token(key))
        rows = self.connection.execute(_CURRENT + " AND c.token=?", identity)
        state = next(self._states(rows), None)
        if state is None:
            present = self.connection.execute(
                "SELECT 1 FROM runtime_state_revisions WHERE stream=? AND token=? LIMIT 1",
                identity,
            ).fetchone()
            if present:
                raise DatabaseError("database_corrupt")
        return state

    def matches_initial_rows(self, size: int) -> bool:
        """Check full stream coverage during an explicit snapshot import only."""
        counts = self.connection.execute(
            "SELECT (SELECT count(*) FROM history_records WHERE kind=? AND stream=?),"
            "(SELECT count(*) FROM runtime_state_revisions WHERE stream=?),"
            "(SELECT count(*) FROM runtime_state_current WHERE stream=?),"
            "(SELECT count(*) FROM runtime_state_pending WHERE stream=?)",
            (_KIND, self._stream, self._stream, self._stream, self._stream),
        ).fetchone()
        return counts == (size,) * 4

    def snapshot(self) -> Snapshot:
        """Read the inclusive boundary and current states in one transaction."""
        cursor = self._cursor()
        rows = self.connection.execute(_CURRENT + " ORDER BY c.token", (self._stream,))
        states = tuple(self._states(rows))
        # One accepted fact advances one key and the stream by exactly one.
        if sum(state.revision for state in states) != cursor.position:
            raise DatabaseError("database_corrupt")
        return Snapshot(cursor, states)

    def bounded_current(self, limit: int) -> tuple[tuple[State, ...], bool]:
        """Read at most one extra current key, preferring still-open records."""
        size = min(_limit(limit), 2**63 - 2)
        position = self._cursor().position
        # Walk the partial due index first. If that range fits, the remaining
        # scan by token skips at most 'size' keys with a deadline.
        rows = self.connection.execute(
            _CURRENT
            + " AND c.due_at IS NOT NULL ORDER BY c.due_at DESC,c.token DESC LIMIT ?",
            (self._stream, size + 1),
        )
        states = list(self._states(rows))
        if len(states) <= size:
            rows = self.connection.execute(
                _CURRENT + " AND c.due_at IS NULL ORDER BY c.token LIMIT ?",
                (self._stream, size + 1 - len(states)),
            )
            states.extend(self._states(rows))
        complete = len(states) <= size
        revisions = sum(state.revision for state in states)
        if revisions > position or (complete and revisions != position):
            raise DatabaseError("database_corrupt")
        return tuple(states[:size]), complete

    def changes(self, after: Cursor, limit: int) -> tuple[Fact, ...]:
        """Read a contiguous page or force the caller to take a new snapshot."""
        size = _limit(limit)
        end = self._cursor().position
        if after.source != self.source or not 0 <= after.position <= end:
            raise CursorExpired()
        if (
            after.position
            and not self.connection.execute(
                "SELECT 1 FROM history_records WHERE kind=? AND stream=? AND position=?",
                (_KIND, self._stream, after.position),
            ).fetchone()
        ):
            raise CursorExpired()
        rows = self.connection.execute(
            "SELECT position,item_id,record FROM history_records "
            "WHERE kind=? AND stream=? AND position>? ORDER BY position LIMIT ?",
            (_KIND, self._stream, after.position, size),
        )
        page = tuple(self._decode(p, mid, data) for p, mid, data in rows)
        if len(page) != min(size, end - after.position) or any(
            fact.cursor.position != pos
            for pos, fact in enumerate(page, after.position + 1)
        ):
            raise CursorExpired()
        return page

    def due(self, now: int, limit: int) -> tuple[State, ...]:
        """Select current deadlines only, without claiming their keys."""
        if type(now) is not int:
            raise ValueError("expected integer seconds")
        rows = self.connection.execute(
            _CURRENT + " AND c.due_at<=? ORDER BY c.due_at,c.token LIMIT ?",
            (self._stream, now, _limit(limit)),
        )
        return tuple(self._states(rows))

    def apply(self, change: Change) -> Fact:
        """Atomically append the accepted fact and index its state and delivery."""
        if change.source != self.source:
            raise ForeignSource()
        previous = self.prior(change.message_id)
        if previous is not None:
            if previous.change != change:
                raise MessageConflict()
            return previous
        current = self.read(change.key)
        actual = current.revision if current is not None else 0
        if change.expected != actual:
            raise StaleRevision(change.key, change.expected, actual)

        position = self._cursor().position + 1
        if History.next_position(self.connection, _KIND, self._stream) != position:
            raise DatabaseError("database_corrupt")
        seq = History.insert(
            self.connection,
            _KIND,
            self._stream,
            {
                "kind": change.key.kind,
                "parts": change.key.parts,
                "expected": change.expected,
                "value": change.value,
                "due_at": change.due_at,
                "target": change.target,
            },
            item_id=change.message_id,
            position=position,
        )
        token = _token(change.key)
        self.connection.execute(
            "INSERT INTO runtime_state_revisions(stream,token,revision,seq) "
            "VALUES(?,?,?,?)",
            (self._stream, token, change.expected + 1, seq),
        )
        self.connection.execute(
            "INSERT INTO runtime_state_current(stream,token,due_at,seq) VALUES(?,?,?,?) "
            "ON CONFLICT(stream,token) DO UPDATE SET due_at=excluded.due_at,seq=excluded.seq",
            (self._stream, token, change.due_at, seq),
        )
        self.connection.execute(
            "INSERT INTO runtime_state_pending(stream,target,position,seq) VALUES(?,?,?,?)",
            (self._stream, change.target, position, seq),
        )
        self.connection.execute(
            "UPDATE runtime_state_sources SET position=? WHERE owner=? AND generation=?",
            (position, self.source.owner, self.source.generation),
        )
        return _fact(change, position)

    def pending(self, target: str, limit: int) -> tuple[Fact, ...]:
        """Read a target's remaining obligations in acceptance order."""
        rows = self.connection.execute(
            "SELECT h.kind,h.stream,h.position,h.item_id,h.record,p.position "
            "FROM runtime_state_pending p LEFT JOIN history_records h ON h.seq=p.seq "
            "WHERE p.stream=? AND p.target=? ORDER BY p.position LIMIT ?",
            (self._stream, target, _limit(limit)),
        )
        page = []
        for kind, stream, position, message, record, expected in rows:
            if kind != _KIND or stream != self._stream or position != expected:
                raise DatabaseError("database_corrupt")
            fact = self._decode(position, message, record)
            if fact.change.target != target:
                raise DatabaseError("database_corrupt")
            page.append(fact)
        return tuple(page)

    def acknowledge(self, receipt: Receipt) -> bool:
        """Drop only the addressed intent, retaining the fact for exact retries."""
        if receipt.source != self.source:
            raise ForeignSource()
        entry = self._message(receipt.message_id)
        if entry is None or entry[1].change.target != receipt.target:
            raise UnknownDelivery()
        seq, fact = entry
        address = (self._stream, receipt.target, fact.cursor.position)
        row = self.connection.execute(
            "SELECT seq FROM runtime_state_pending "
            "WHERE stream=? AND target=? AND position=?",
            address,
        ).fetchone()
        if row is None:
            # A displaced intent is still outstanding, even at a different address.
            elsewhere = self.connection.execute(
                "SELECT 1 FROM runtime_state_pending WHERE seq=?", (seq,)
            ).fetchone()
            if elsewhere is not None:
                raise DatabaseError("database_corrupt")
            return False
        if row[0] != seq:
            raise DatabaseError("database_corrupt")
        result = self.connection.execute(
            "DELETE FROM runtime_state_pending "
            "WHERE stream=? AND target=? AND position=? AND seq=?",
            (*address, seq),
        )
        return result.rowcount == 1


@contextmanager
def workplace_connection(
    database: Database,
    source: Source,
    *,
    write: bool = False,
    workplace: Path | None = None,
    deadline: float | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open one Host transaction after checking its binding and existing history."""
    identity = database.target.identity
    root = Path(identity.owner_id)
    if (
        identity.scope != "workplace"
        or not root.is_absolute()
        or (workplace is not None and root != workplace.absolute())
        or identity.store_id != UUID(source.database_uuid).hex
        or database.target.path != HostRegistry(root).path
    ):
        raise ForeignSource()

    # Match the Host writer's gate order. Resolve the selector and witness again
    # after admission. The read-only history check never initializes a namespace.
    with ExecutionAdmission().workplace(root) if write else nullcontext():
        history = History(root, "workplace")
        selected = history.database()
        if selected is None or selected.target != database.target:
            raise ForeignSource()
        with SchemaManager._driver(database)._admin(
            database.target,
            mode="rw" if write else "ro",
            timeout_ms=database.timeout_ms,
            deadline=deadline,
        ) as con:
            if not write:
                con.execute("BEGIN")
            with transaction(con) if write else nullcontext():
                if not history._prepare(con, database, write=False, migrate=False):
                    raise DatabaseError("database_schema_unsupported")
                yield con


@contextmanager
def workplace_state(
    database: Database,
    source: Source,
    *,
    write: bool = False,
    schemas: tuple[SchemaDefinition, ...] = (),
    workplace: Path | None = None,
    deadline: float | None = None,
) -> Iterator[WorkplaceState]:
    """Bind one operation to an already published and explicitly prepared store."""
    with workplace_connection(
        database, source, write=write, workplace=workplace, deadline=deadline
    ) as con:
        status = _status(con, database.target.identity, (SCHEMA, *schemas))
        if status.state != "ready":
            raise DatabaseError("database_schema_unsupported")
        yield WorkplaceState.bind(con, source)
