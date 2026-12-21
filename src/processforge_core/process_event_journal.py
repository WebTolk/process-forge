"""Indexed project events, optional history, and required verification state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .database import SQLiteDriver

if TYPE_CHECKING:
    from .maintenance.storage_migration import StorageMigrationHost
from .sqlite_storage import JournalError, database, metadata, set_metadata, transaction

APPLICATION_ID = 0x50464556
_LEGACY_ADMISSION_TIME = "legacy_admission_time."
SCHEMA = (
    "CREATE TABLE admissions(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, payload_hash TEXT NOT NULL)",
    "CREATE TABLE events(seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL, "
    "assignment_id TEXT NOT NULL, subject TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL, "
    "time TEXT NOT NULL, record TEXT NOT NULL)",
    "CREATE INDEX events_assignment_type ON events(assignment_id, event_type, seq)",
    "CREATE INDEX events_subject_type ON events(subject, event_type, seq)",
    "CREATE INDEX events_session ON events(session_id, seq)",
    "CREATE INDEX events_run ON events(run_id, seq)",
    "CREATE INDEX events_type ON events(event_type, seq)",
    "CREATE TABLE verification_state(assignment_id TEXT NOT NULL, event_type TEXT NOT NULL, "
    "subject TEXT NOT NULL, seq INTEGER NOT NULL, record TEXT NOT NULL, PRIMARY KEY(assignment_id, event_type))",
    "CREATE INDEX verification_subject_type ON verification_state(subject, event_type, seq)",
    "CREATE TABLE pending_dispatch(event_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, record TEXT NOT NULL)",
    "CREATE INDEX pending_dispatch_sequence ON pending_dispatch(seq)",
)


def _identifier(event: dict[str, Any]) -> str:
    return str(event.get("event_id") or event.get("id") or "")


def _legacy_event_time(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return ""


def _advance_verification_revision(
    connection: sqlite3.Connection, sequence: int = 0
) -> None:
    current = int(metadata(connection, "verification_revision", domain="events") or 0)
    set_metadata(
        connection,
        "verification_revision",
        str(max(sequence, current + 1)),
        domain="events",
    )


def _save_legacy_event_time(
    connection: sqlite3.Connection, sequence: int, normalized_time: str
) -> None:
    set_metadata(
        connection,
        f"{_LEGACY_ADMISSION_TIME}{sequence}",
        normalized_time,
        domain="events",
    )


def _pending_record(encoded: str) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    record = json.loads(encoded)
    if isinstance(record, dict):
        # Historical event-only rows have no selection until their first retry.
        return record, None
    if (
        isinstance(record, list)
        and len(record) == 2
        and isinstance(record[0], dict)
        and isinstance(record[1], list)
        and record[1]
        and all(isinstance(target, dict) for target in record[1])
    ):
        return record[0], record[1]
    raise JournalError("journal_dispatch_record_invalid")


def _encode_dispatch(event: dict[str, Any], targets: list[dict[str, Any]]) -> str:
    return json.dumps(
        [event, targets], ensure_ascii=False, sort_keys=True, allow_nan=False
    )


@dataclass(frozen=True)
class DispatchBoundary:
    """Bound a delivery warning to the journal and the last failed admission."""

    store_id: str | None = None
    through: int | None = None


def _dispatch_store(connection: sqlite3.Connection, path: Path) -> str:
    """Read the identity on the same connection used for pending delivery."""
    from .project_journals import is_project_database

    if is_project_database(connection):
        row = connection.execute(
            "SELECT store_id FROM project_journal_domains WHERE kind='events'"
        ).fetchone()
    elif connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name='pf_store_meta'"
    ).fetchone():
        row = connection.execute(
            "SELECT store_id FROM pf_store_meta WHERE singleton=1"
        ).fetchone()
    else:
        # Standalone journals from before store identities have no domain UUID.
        info = path.stat()
        if not info.st_ino:
            raise JournalError("journal_dispatch_identity_unknown")
        return f"file:{info.st_dev}:{info.st_ino}"
    if row is None or not isinstance(row[0], str) or not row[0]:
        raise JournalError("journal_dispatch_identity_unknown")
    return row[0]


class ProcessEventJournal:
    """Commit each admission before the caller dispatches project effects.

    With history disabled only minimal IDs and latest verification facts are
    retained, so retries and Work readiness remain independent of logging.
    """

    def __init__(
        self,
        *,
        driver: SQLiteDriver | None = None,
        storage_host: StorageMigrationHost | None = None,
    ) -> None:
        """Bind the journal to the selected SQLite driver and storage host."""
        self.driver = driver
        self.storage_host = storage_host

    @staticmethod
    def connection(
        path: Path,
        *,
        writable: bool = False,
        migrating: bool = False,
        driver: SQLiteDriver | None = None,
        storage_host: StorageMigrationHost | None = None,
    ):
        """Open the project journal using the requested native access mode."""
        return database(
            path,
            application_id=APPLICATION_ID,
            schema=SCHEMA,
            writable=writable,
            migrating=migrating,
            legacy_path=path.with_suffix(".ndjson"),
            driver=driver,
            storage_host=storage_host,
        )

    def append(
        self,
        path: Path,
        event: dict[str, Any],
        *,
        event_id_value: Callable[[dict[str, Any]], str] = _identifier,
        record: bool = True,
        queue_dispatch: bool = False,
    ) -> bool:
        """Append one event and report whether it was newly recorded."""
        return bool(
            self.append_many(
                path,
                (event,),
                event_id_value=event_id_value,
                record=record,
                queue_dispatch=queue_dispatch,
            )
        )

    def append_many(
        self,
        path: Path,
        events: Iterable[dict[str, Any]],
        *,
        event_id_value: Callable[[dict[str, Any]], str] = _identifier,
        record: bool = True,
        migrating: bool = False,
        queue_dispatch: bool = False,
    ) -> int:
        """Append a batch and its pending dispatch effects in one transaction."""
        with self.connection(
            path,
            writable=True,
            migrating=migrating,
            driver=self.driver,
            storage_host=self.storage_host,
        ) as connection:
            with transaction(connection):
                return sum(
                    self._append(
                        connection,
                        event,
                        event_id_value,
                        record,
                        migrating,
                        queue_dispatch,
                    )
                    for event in events
                )

    def append_for_dispatch(
        self,
        path: Path,
        event: dict[str, Any],
        *,
        event_id_value: Callable[[dict[str, Any]], str],
        record: bool,
        queue_dispatch: bool,
        dispatch_targets: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Admit the event and read its pending delivery in the same transaction."""
        with self.connection(
            path, writable=True, driver=self.driver, storage_host=self.storage_host
        ) as connection:
            with transaction(connection):
                inserted = self._append(
                    connection,
                    event,
                    event_id_value,
                    record,
                    queue_dispatch=queue_dispatch,
                    dispatch_targets=dispatch_targets,
                )
                pending = self._pending_for_event(connection, event_id_value(event))
        return inserted, pending

    @staticmethod
    def _pending_for_event(connection, event_id: str) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT record FROM pending_dispatch WHERE event_id = ?", (event_id,)
        )
        return [_pending_record(row[0])[0] for row in rows]

    def bind_dispatch_targets(
        self, path: Path, event_id: str, select: Callable[[], list[dict[str, Any]]]
    ) -> list[dict[str, Any]] | None:
        """Read the original selection, or atomically bind a legacy pending event."""
        with self.connection(
            path, writable=True, driver=self.driver, storage_host=self.storage_host
        ) as connection:
            with transaction(connection):
                row = connection.execute(
                    "SELECT record FROM pending_dispatch WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if row is None:
                    return None
                event, targets = _pending_record(row[0])
                if targets is None:
                    targets = select()
                    if not targets:
                        raise JournalError("journal_legacy_dispatch_targets_unknown")
                    connection.execute(
                        "UPDATE pending_dispatch SET record = ? WHERE event_id = ?",
                        (_encode_dispatch(event, targets), event_id),
                    )
                return targets

    @staticmethod
    def _append(
        connection,
        event,
        event_id_value,
        record,
        migrating=False,
        queue_dispatch=False,
        dispatch_targets=None,
    ) -> bool:
        from .project_journals import metadata_key

        event_id = event_id_value(event)
        if not isinstance(event_id, str) or not event_id:
            raise JournalError("journal_event_id_required")
        encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, allow_nan=False)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        cursor = connection.execute(
            "INSERT INTO admissions(event_id, payload_hash) VALUES (?, ?) ON CONFLICT(event_id) DO NOTHING",
            (event_id, digest),
        )
        admitted = bool(cursor.rowcount)
        if admitted:
            sequence = cursor.lastrowid
        elif migrating:
            sequence, previous_digest = connection.execute(
                "SELECT seq, payload_hash FROM admissions WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if previous_digest != digest:
                raise JournalError("journal_migration_event_id_conflict")
            if (
                not record
                or connection.execute(
                    "SELECT 1 FROM events WHERE seq = ? AND event_id = ?",
                    (sequence, event_id),
                ).fetchone()
            ):
                return False
        else:
            return False
        assignment = (
            event.get("assignment") if isinstance(event.get("assignment"), dict) else {}
        )
        session = event.get("session") if isinstance(event.get("session"), dict) else {}
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        event_type = str(event.get("event_type") or "")
        assignment_id = str(
            assignment.get("id")
            or data.get("task_id")
            or data.get("assignment_id")
            or ""
        )
        subject = str(event.get("subject") or "")
        if record:
            connection.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sequence,
                    event_id,
                    event_type,
                    assignment_id,
                    subject,
                    str(session.get("id") or ""),
                    str(data.get("run_id") or ""),
                    str(event.get("time") or ""),
                    encoded,
                ),
            )
            connection.execute(
                "UPDATE journal_metadata SET value = CAST(value AS INTEGER) + 1 WHERE key = ?",
                (metadata_key(connection, "events", "history_count"),),
            )
        if not admitted:
            # A restored body belongs to the original admission and its effects.
            return True
        legacy_time = ""
        if migrating:
            legacy_time = _legacy_event_time(event.get("time"))
            _save_legacy_event_time(connection, sequence, legacy_time)
        if "verification_fingerprint" in data:
            updated = connection.execute(
                "INSERT INTO verification_state VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(assignment_id, event_type) DO UPDATE SET subject = excluded.subject, "
                "seq = excluded.seq, record = excluded.record "
                "WHERE NOT ? OR (SELECT value FROM journal_metadata "
                "WHERE key = ? || verification_state.seq) <= ?",
                (
                    assignment_id or subject,
                    event_type,
                    subject,
                    sequence,
                    encoded,
                    migrating,
                    metadata_key(connection, "events", _LEGACY_ADMISSION_TIME),
                    legacy_time,
                ),
            )
            if updated.rowcount:
                _advance_verification_revision(connection, sequence)
        if queue_dispatch:
            pending = (
                encoded
                if dispatch_targets is None
                else _encode_dispatch(event, dispatch_targets)
            )
            connection.execute(
                "INSERT INTO pending_dispatch VALUES (?, ?, ?)",
                (event_id, sequence, pending),
            )
        return True

    @staticmethod
    def _restore_legacy_admission_times(
        connection: sqlite3.Connection, spans: list[tuple[int, int]]
    ) -> None:
        """Recover provenance for rows counted by completed older imports."""
        for before, after in spans:
            for sequence, event_time in connection.execute(
                "SELECT seq, time FROM events ORDER BY seq LIMIT ? OFFSET ?",
                (after - before, before),
            ):
                _save_legacy_event_time(
                    connection, sequence, _legacy_event_time(event_time)
                )
        if spans:
            _advance_verification_revision(connection)

    @staticmethod
    def _restore_unrecorded_verification(
        connection: sqlite3.Connection, snapshot: sqlite3.Connection
    ) -> None:
        """Recover live verification facts overwritten by an older import."""
        from .project_journals import metadata_key

        prefix = metadata_key(connection, "events", _LEGACY_ADMISSION_TIME)
        changed = False
        for saved in snapshot.execute(
            "SELECT v.assignment_id, v.event_type, v.subject, v.seq, v.record, "
            "a.event_id, a.payload_hash FROM verification_state AS v "
            "LEFT JOIN admissions AS a ON a.seq = v.seq "
            "WHERE NOT EXISTS (SELECT 1 FROM events WHERE events.seq = v.seq)"
        ):
            assignment_id, event_type, subject, seq, record, event_id, digest = saved
            admitted = connection.execute(
                "SELECT event_id, payload_hash FROM admissions WHERE seq = ? "
                "AND NOT EXISTS (SELECT 1 FROM journal_metadata WHERE key = ?)",
                (seq, prefix + str(seq)),
            ).fetchone()
            if (
                admitted is None
                or tuple(admitted) != (event_id, digest)
                or hashlib.sha256(record.encode("utf-8")).hexdigest() != digest
            ):
                raise JournalError("journal_migration_record_mismatch")
            restored = connection.execute(
                "INSERT INTO verification_state VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(assignment_id, event_type) DO UPDATE SET "
                "subject = excluded.subject, seq = excluded.seq, record = excluded.record "
                "WHERE verification_state.seq < excluded.seq "
                "OR EXISTS (SELECT 1 FROM journal_metadata "
                "WHERE key = ? || verification_state.seq)",
                (assignment_id, event_type, subject, seq, record, prefix),
            )
            if restored.rowcount:
                changed = True
        if changed:
            _advance_verification_revision(connection)

    def pending_dispatch(
        self, path: Path, *, event_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Read a bounded batch of pending event dispatches."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("journal_limit_invalid")
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                if event_id is not None:
                    return self._pending_for_event(connection, event_id)
                rows = connection.execute(
                    "SELECT record FROM pending_dispatch ORDER BY seq LIMIT ?", (limit,)
                )
                return [_pending_record(row[0])[0] for row in rows]
        except FileNotFoundError:
            return []

    def dispatch_boundary(
        self,
        path: Path,
        previous: DispatchBoundary | None,
        *,
        last_failed: str | None,
    ) -> DispatchBoundary | None:
        """Confirm outstanding delivery through the last failed admission.

        A page visits increasing sequence numbers, but may wrap between ticks.
        Acknowledgement removes the pending row, never the admission. A new
        failure therefore extends an earlier boundary without losing it.
        """
        if previous is None and last_failed is None:
            return None
        with self.connection(
            path, driver=self.driver, storage_host=self.storage_host
        ) as connection:
            store = _dispatch_store(connection, path)
            if previous is not None and previous.store_id not in (None, store):
                raise JournalError("journal_dispatch_identity_changed")
            through = 0
            if previous is not None:
                if previous.through is None:
                    # An earlier failure prevented reading the boundary. Take
                    # one conservative, finite upper bound when access returns.
                    through = connection.execute(
                        "SELECT COALESCE(MAX(seq),0) FROM pending_dispatch"
                    ).fetchone()[0]
                else:
                    through = previous.through
            if last_failed is not None:
                row = connection.execute(
                    "SELECT seq FROM admissions WHERE event_id=?", (last_failed,)
                ).fetchone()
                if row is None:
                    raise JournalError("journal_dispatch_admission_unknown")
                through = max(through, row[0])
            pending = connection.execute(
                "SELECT 1 FROM pending_dispatch WHERE seq <= ? LIMIT 1", (through,)
            ).fetchone()
            return DispatchBoundary(store, through) if pending is not None else None

    def complete_dispatch(self, path: Path, event_id: str) -> None:
        """Record the disposition of a selected pending dispatch."""
        with self.connection(
            path, writable=True, driver=self.driver, storage_host=self.storage_host
        ) as connection:
            with transaction(connection):
                connection.execute(
                    "DELETE FROM pending_dispatch WHERE event_id = ?", (event_id,)
                )

    def next_dispatch_batch(self, path: Path, *, limit: int = 100) -> list[str]:
        """Select a bounded retry page without changing admission or acknowledging it."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("journal_limit_invalid")
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                first = connection.execute(
                    "SELECT event_id FROM pending_dispatch ORDER BY seq LIMIT ?",
                    (limit + 1,),
                ).fetchall()
        except FileNotFoundError:
            return []
        if len(first) <= limit:
            return [row[0] for row in first]

        # Reserve a page only when the queue spans multiple ticks. A fixed upper
        # bound lets older failed rows get another turn even as new events arrive.
        page = (
            "SELECT seq, event_id FROM pending_dispatch WHERE seq > ? AND seq <= ? "
            "ORDER BY seq LIMIT ?"
        )
        with self.connection(
            path, writable=True, driver=self.driver, storage_host=self.storage_host
        ) as connection:
            with transaction(connection):
                after = int(
                    metadata(connection, "dispatch_retry_after", domain="events") or 0
                )
                through = int(
                    metadata(connection, "dispatch_retry_through", domain="events") or 0
                )
                rows = connection.execute(page, (after, through, limit)).fetchall()
                if not rows:
                    through = connection.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM pending_dispatch"
                    ).fetchone()[0]
                    rows = connection.execute(page, (0, through, limit)).fetchall()
                if rows:
                    set_metadata(
                        connection,
                        "dispatch_retry_after",
                        str(rows[-1][0]),
                        domain="events",
                    )
                    set_metadata(
                        connection,
                        "dispatch_retry_through",
                        str(through),
                        domain="events",
                    )
        return [row[1] for row in rows]

    def contains(self, path: Path, event_id: str, *, event_id_value=None) -> bool:
        """Check whether an event with the selected identifier exists."""
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                return (
                    connection.execute(
                        "SELECT 1 FROM admissions WHERE event_id = ?", (event_id,)
                    ).fetchone()
                    is not None
                )
        except FileNotFoundError:
            return False

    def get(self, path: Path, event_id: str) -> dict[str, Any] | None:
        """Read the event with the supplied identifier."""
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                row = connection.execute(
                    "SELECT record FROM events WHERE event_id = ?", (event_id,)
                ).fetchone()
                return json.loads(row[0]) if row else None
        except FileNotFoundError:
            return None

    def latest(self, path: Path) -> dict[str, Any] | None:
        """Read the latest matching event from the project journal."""
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                row = connection.execute(
                    "SELECT record FROM events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                return json.loads(row[0]) if row else None
        except FileNotFoundError:
            return None

    def count(self, path: Path) -> int:
        """Count persisted events for the requested selection."""
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                return int(metadata(connection, "history_count", domain="events") or 0)
        except FileNotFoundError:
            return 0

    def verification_revision(self, path: Path) -> int:
        """Read the journal revision that anchors event verification."""
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                return int(
                    metadata(connection, "verification_revision", domain="events") or 0
                )
        except FileNotFoundError:
            return 0

    def latest_assignment_event(
        self, path: Path, assignment_id: str, event_types: set[str]
    ) -> dict[str, Any] | None:
        """Prefer the latest native admission and fall back to imported history."""
        from .project_journals import metadata_key

        if not event_types:
            return None
        placeholders = ",".join("?" for _ in event_types)
        values = (assignment_id, *sorted(event_types))
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                prefix = metadata_key(connection, "events", _LEGACY_ADMISSION_TIME)
                # Current results follow admission order even when the clock moves.
                # Imported records can supply a result for a project with no current fact.
                for legacy in (False, True):
                    source = "IS NOT NULL" if legacy else "IS NULL"
                    order = (
                        "origin.value DESC, journal.seq DESC"
                        if legacy
                        else "journal.seq DESC"
                    )
                    candidates = []
                    # Interpolated identifiers and ordering are fixed by the schema.
                    # Assignment, event types and metadata prefix are bound.
                    for table in ("events", "verification_state"):
                        for column in ("assignment_id", "subject"):
                            row = connection.execute(
                                f"SELECT origin.value, journal.seq, journal.record FROM {table} AS journal "  # nosec B608
                                "LEFT JOIN journal_metadata AS origin ON origin.key = ? || journal.seq "
                                f"WHERE journal.{column} = ? AND journal.event_type IN ({placeholders}) "
                                f"AND origin.key {source} ORDER BY {order} LIMIT 1",
                                (prefix, *values),
                            ).fetchone()
                            if row is not None:
                                candidates.append(row)
                    if candidates:
                        latest = max(candidates, key=lambda row: (row[0] or "", row[1]))
                        return json.loads(latest[2])
                return None
        except FileNotFoundError:
            return None

    def page(
        self,
        path: Path,
        *,
        after: int = 0,
        limit: int = 100,
        session_id: str | None = None,
        run_id: str | None = None,
        event_type: str | None = None,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Read a cursor-based page of project journal records."""
        if (
            type(after) is not int
            or after < 0
            or type(limit) is not int
            or not 1 <= limit <= 1000
        ):
            raise ValueError("journal_cursor_or_limit_invalid")
        clauses = ["seq > ?"]
        values: list[int | str] = [after]
        for column, value in (
            ("session_id", session_id),
            ("run_id", run_id),
            ("event_type", event_type),
        ):
            if value is not None:
                clauses.append(column + " = ?")
                values.append(value)
        try:
            with self.connection(
                path, driver=self.driver, storage_host=self.storage_host
            ) as connection:
                # Each filter clause uses a fixed journal column and a binding.
                rows = connection.execute(
                    "SELECT seq, record FROM events WHERE "  # nosec B608
                    + " AND ".join(clauses)
                    + " ORDER BY seq LIMIT ?",
                    (*values, limit),
                ).fetchall()
                return [(row[0], json.loads(row[1])) for row in rows]
        except FileNotFoundError:
            return []

    def records(self, path: Path) -> Iterator[tuple[int, Any, str | None]]:
        """Explicit export/doctor iterator, with connections closed per page."""
        after = 0
        while True:
            try:
                with self.connection(
                    path, driver=self.driver, storage_host=self.storage_host
                ) as connection:
                    rows = connection.execute(
                        "SELECT seq, record FROM events WHERE seq > ? ORDER BY seq LIMIT 1000",
                        (after,),
                    ).fetchall()
            except FileNotFoundError:
                return
            if not rows:
                return
            for sequence, encoded in rows:
                try:
                    event = json.loads(encoded)
                except (TypeError, ValueError) as exc:
                    yield sequence, None, str(exc)
                else:
                    yield sequence, event, None
            after = rows[-1][0]

    def finish_migration(self, path: Path) -> None:
        """Finalize migration of the journal's legacy records."""
        with self.connection(
            path,
            writable=True,
            migrating=True,
            driver=self.driver,
            storage_host=self.storage_host,
        ) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise JournalError("journal_integrity_check_failed")
            with transaction(connection):
                set_metadata(connection, "legacy_imported", "1", domain="events")
                set_metadata(connection, "migration_state", "ready", domain="events")
