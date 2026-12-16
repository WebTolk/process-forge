"""Revisioned update notifications in the Workplace Host registry."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any

from ..database import DatabaseError, SchemaDefinition, SchemaManager
from ..database.schema import _status
from ..executions.model import ExecutionError
from ..runtime.execution_admission import ExecutionAdmission
from ..runtime.host_registry import _SCHEMA as _HOST_SCHEMA
from ..runtime.host_registry import HostRegistry
from .contracts import MaintenanceError

_NAMESPACE = "update_notifications"
_VERSION = 1
_TABLES = {
    "update_notifications_meta": (
        "CREATE TABLE update_notifications_meta("
        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
        "revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0), "
        "metadata TEXT, notification_count INTEGER NOT NULL, source_digest TEXT)"
    ),
    "update_notifications_rows": (
        "CREATE TABLE update_notifications_rows("
        "id TEXT NOT NULL PRIMARY KEY, position INTEGER NOT NULL, record TEXT NOT NULL)"
    ),
}
_DDL = tuple(_TABLES.values())
_SCHEMA = SchemaDefinition(
    _NAMESPACE,
    _VERSION,
    _DDL,
    "sha256:"
    + hashlib.sha256(
        json.dumps(
            {"namespace": _NAMESPACE, "version": _VERSION, "statements": _DDL},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest(),
)
_DIGEST = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
_Rows = dict[str, tuple[int, str]]


class NotificationStoreError(RuntimeError):
    """Report a safe storage failure with any available native error numbers."""

    def __init__(
        self,
        code: str,
        reason: str,
        *,
        errno: int | None = None,
        winerror: int | None = None,
    ) -> None:
        """Keep diagnostic fields separate from the underlying exception."""
        self.code = code
        self.reason = reason
        self.errno = errno
        self.winerror = winerror
        super().__init__(f"{code}: {reason}")


@dataclass(frozen=True)
class NotificationSnapshot:
    """A document and CAS revision bound to one Workplace registry identity."""

    revision: int
    document: dict[str, Any] | None
    source_digest: str | None
    store_id: str | None


class NotificationStore:
    """Store ordered update notifications under the existing Workplace admission."""

    def __init__(self, workplace: Path) -> None:
        """Bind the store to a Workplace without accessing storage."""
        self._workplace = workplace

    def read(self) -> NotificationSnapshot:
        """Read a consistent snapshot without creating or migrating storage."""
        with _storage_errors():
            registry = HostRegistry(self._workplace)
            store_id = _selected_store_id(registry)
            if store_id is None:
                return NotificationSnapshot(0, None, None, None)
            with registry._open(store_id) as con:
                snapshot, _ = _read_snapshot(registry, con, store_id)
                return snapshot

    def save(
        self,
        expected: NotificationSnapshot,
        document: dict[str, Any] | None,
        *,
        source_digest: str | None = None,
    ) -> bool:
        """Commit against the expected identity and revision.

        Return False on a revision conflict. An unbound snapshot has revision zero.
        A SHA-256 source digest is accepted with the first document only. A clear
        leaves the revision and any recorded digest in place.
        """
        if expected.store_id is None and expected.revision != 0:
            raise NotificationStoreError(
                "notification_store_identity_mismatch", "unbound_snapshot"
            )
        metadata, rows = _encode_document(document)
        if source_digest is not None and (
            document is None or not _valid_digest(source_digest)
        ):
            raise NotificationStoreError(
                "notification_store_invalid_document", "invalid_migration_source"
            )
        with _storage_errors():
            registry = HostRegistry(self._workplace)
            with ExecutionAdmission().workplace(registry.workplace):
                store_id = _selected_store_id(registry)
                if expected.store_id is not None and expected.store_id != store_id:
                    raise NotificationStoreError(
                        "notification_store_identity_mismatch",
                        "registry_binding_changed",
                    )
                if store_id is None:
                    store_id = registry.ensure()
                with registry._open(store_id, write=True) as con:
                    current, saved_rows = _read_snapshot(registry, con, store_id)
                    if current.revision != expected.revision:
                        return False
                    if source_digest is not None and current.revision != 0:
                        raise NotificationStoreError(
                            "notification_store_migration_conflict",
                            "store_already_written",
                        )
                    if current.revision == 0:
                        SchemaManager._register(con, (_SCHEMA,))
                    _replace_rows(con, saved_rows, rows)
                    con.execute(
                        "INSERT INTO update_notifications_meta (singleton, revision, "
                        "metadata, notification_count, source_digest) "
                        "VALUES (1, 1, ?, ?, ?) ON CONFLICT(singleton) DO UPDATE SET "
                        "revision=revision+1, metadata=excluded.metadata, "
                        "notification_count=excluded.notification_count",
                        (metadata, len(rows), source_digest),
                    ).close()
        return True


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except ExecutionError as error:
        raise NotificationStoreError(
            "notification_store_admission_failed",
            getattr(error, "admission_reason", error.code),
            errno=getattr(error, "admission_errno", None),
            winerror=getattr(error, "admission_winerror", None),
        ) from error
    except (DatabaseError, OSError, ValueError, RecursionError) as error:
        cause = error.__cause__
        failure = cause if isinstance(cause, (DatabaseError, OSError)) else error
        if isinstance(failure, (DatabaseError, MaintenanceError)):
            reason = failure.code
        elif isinstance(failure, PermissionError):
            reason = "permission_denied"
        elif isinstance(failure, FileNotFoundError):
            reason = "registry_missing"
        elif isinstance(failure, OSError):
            reason = "registry_io_failed"
        else:
            reason = "invalid_host_registry"
        native: BaseException | None = failure
        if isinstance(failure, DatabaseError):
            native = failure.__cause__ or failure.__context__
        raise NotificationStoreError(
            "notification_store_unavailable",
            reason,
            errno=getattr(native, "errno", None),
            winerror=getattr(native, "winerror", None),
        ) from error


def _selected_store_id(registry: HostRegistry) -> str | None:
    store_id = registry._marker()
    if store_id is not None:
        # SQLite can create sidecars even on a read-only open of a WAL database.
        with registry._safe(registry.path).open("rb") as stream:
            header = stream.read(20)
        if header.startswith(b"SQLite format 3\x00") and header[18:20] != b"\x01\x01":
            raise NotificationStoreError(
                "notification_store_unavailable", "unsupported_host_journal_mode"
            )
        return store_id
    if any(
        registry._safe(path).exists()
        for path in (registry.selector, registry.witness, registry.path)
    ):
        raise NotificationStoreError(
            "notification_store_unavailable", "unbound_host_registry"
        )
    # Match HostRegistry.ensure even when the entire Host directory is gone.
    from ..history.migration import has_workplace_history_backup

    if has_workplace_history_backup(registry.workplace):
        raise MaintenanceError("history_workplace_registry_missing")
    registry.require_fresh()
    return None


def _schema_ready(
    registry: HostRegistry, con: sqlite3.Connection, store_id: str
) -> bool:
    if con.execute("PRAGMA journal_mode").fetchone() != ("delete",):
        raise NotificationStoreError(
            "notification_store_unavailable", "unsupported_host_journal_mode"
        )
    target = registry._database(registry.path, store_id).target
    status = _status(con, target.identity, (_HOST_SCHEMA, _SCHEMA))
    host_version = (_HOST_SCHEMA.namespace, _HOST_SCHEMA.version, _HOST_SCHEMA.checksum)
    if host_version not in status.versions:
        raise NotificationStoreError(
            "notification_store_unavailable", "unsupported_host_schema"
        )
    host_ddl = {
        row[0]
        for row in con.execute(
            "SELECT sql FROM main.sqlite_schema "
            "WHERE tbl_name GLOB 'host_*' AND sql IS NOT NULL"
        )
    }
    if not host_ddl.issuperset(_HOST_SCHEMA.statements):
        raise NotificationStoreError(
            "notification_store_unsupported_schema", "incomplete_host_schema"
        )
    publication = con.execute(
        "SELECT singleton, published FROM host_control LIMIT 2"
    ).fetchall()
    if publication != [(1, 1)]:
        raise NotificationStoreError(
            "notification_store_unavailable", "unpublished_host_registry"
        )
    tables = dict(
        con.execute(
            "SELECT name, sql FROM main.sqlite_schema "
            "WHERE name COLLATE NOCASE IN (?, ?) "
            "OR (tbl_name COLLATE NOCASE IN (?, ?) AND sql IS NOT NULL)",
            (*_TABLES, *_TABLES),
        )
    )
    if status.state == "ready" and tables == _TABLES:
        return True
    if (
        status.state == "migration_required"
        and not tables
        and not any(
            namespace.casefold() == _NAMESPACE for namespace, _, _ in status.versions
        )
    ):
        return False
    raise NotificationStoreError(
        "notification_store_unsupported_schema", "unexpected_namespace_or_tables"
    )


def _read_snapshot(
    registry: HostRegistry, con: sqlite3.Connection, store_id: str
) -> tuple[NotificationSnapshot, _Rows]:
    if not _schema_ready(registry, con, store_id):
        return NotificationSnapshot(0, None, None, store_id), {}
    entries = con.execute(
        "SELECT singleton, revision, metadata, notification_count, source_digest "
        "FROM update_notifications_meta"
    ).fetchmany(2)
    if len(entries) != 1:
        raise NotificationStoreError(
            "notification_store_corrupt", "missing_or_extra_metadata"
        )
    singleton, revision, metadata, count, source_digest = entries[0]
    if (
        singleton != 1
        or type(revision) is not int
        or revision < 1
        or type(count) is not int
        or count < 0
        or (source_digest is not None and not _valid_digest(source_digest))
        or (metadata is None and count != 0)
    ):
        raise NotificationStoreError("notification_store_corrupt", "invalid_metadata")
    document = _decode_object(metadata) if metadata is not None else None
    if document is not None and "notifications" in document:
        raise NotificationStoreError("notification_store_corrupt", "invalid_metadata")

    rows: _Rows = {}
    notifications: list[dict[str, Any]] = []
    for notification_id, position, record in con.execute(
        "SELECT id, position, record FROM update_notifications_rows ORDER BY position"
    ):
        item = _decode_object(record)
        if (
            not isinstance(notification_id, str)
            or not notification_id
            or notification_id in rows
            or item.get("id") != notification_id
            or type(position) is not int
            or position != len(rows)
        ):
            raise NotificationStoreError(
                "notification_store_corrupt", "invalid_notification_row"
            )
        rows[notification_id] = (position, record)
        notifications.append(item)
    if len(rows) != count:
        raise NotificationStoreError(
            "notification_store_corrupt", "notification_count_mismatch"
        )
    if document is not None:
        document["notifications"] = notifications
    return NotificationSnapshot(revision, document, source_digest, store_id), rows


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return value


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("nonfinite JSON value")
    return number


def _decode_object(text: object) -> dict[str, Any]:
    if isinstance(text, str):
        try:
            value = json.loads(
                text,
                object_pairs_hook=_unique_pairs,
                parse_float=_finite_float,
                parse_constant=_finite_float,
            )
        except (ValueError, RecursionError) as error:
            raise NotificationStoreError(
                "notification_store_corrupt", "invalid_json"
            ) from error
        if isinstance(value, dict):
            return value
    raise NotificationStoreError("notification_store_corrupt", "invalid_json_object")


def _json_text(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _encode_document(document: dict[str, Any] | None) -> tuple[str | None, _Rows]:
    if document is None:
        return None, {}
    items = document.get("notifications") if isinstance(document, dict) else None
    if not isinstance(items, list):
        raise NotificationStoreError(
            "notification_store_invalid_document", "missing_notifications"
        )
    rows: _Rows = {}
    try:
        for position, item in enumerate(items):
            notification_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(notification_id, str) or not notification_id:
                raise NotificationStoreError(
                    "notification_store_invalid_document", "invalid_notification_id"
                )
            if notification_id in rows:
                raise NotificationStoreError(
                    "notification_store_invalid_document", "duplicate_notification_id"
                )
            notification_id.encode("utf-8")
            rows[notification_id] = (position, _json_text(item))
        metadata = _json_text(
            {key: value for key, value in document.items() if key != "notifications"}
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise NotificationStoreError(
            "notification_store_invalid_document", "invalid_json"
        ) from error
    return metadata, rows


def _replace_rows(con: sqlite3.Connection, saved: _Rows, desired: _Rows) -> None:
    con.executemany(
        "DELETE FROM update_notifications_rows WHERE id=?",
        ((notification_id,) for notification_id in saved.keys() - desired.keys()),
    ).close()
    con.executemany(
        "INSERT INTO update_notifications_rows (id, position, record) VALUES (?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "position=excluded.position, record=excluded.record",
        (
            (notification_id, position, record)
            for notification_id, (position, record) in desired.items()
            if saved.get(notification_id) != (position, record)
        ),
    ).close()
