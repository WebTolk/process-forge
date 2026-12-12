"""Workplace-owned native hook and accounting namespaces."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from ..accounting.storage import _COLUMNS
from ..accounting.storage import _SCHEMA as ACCOUNTING_DDL
from ..database import SchemaDefinition
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..maintenance.storage_migration import _safe
from ..raw_hook_journal import SCHEMA as RAW_DDL
from ..sqlite_storage import quote_identifier

if TYPE_CHECKING:
    from ..maintenance.contracts import StoreTarget
    from ..maintenance.storage_migration import StorageMigrationHost
    from .store import History

_DDL = (
    "CREATE TABLE workplace_journal_domains(kind TEXT PRIMARY KEY,store_id TEXT NOT NULL,owner_id TEXT NOT NULL,"
    "backup TEXT, digest TEXT, source_identity TEXT)",
    "CREATE TABLE journal_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
    *RAW_DDL,
    *ACCOUNTING_DDL,
)
NATIVE_SCHEMA = SchemaDefinition(
    "workplace_journals",
    1,
    _DDL,
    _hash({"namespace": "workplace_journals", "version": 1, "statements": _DDL}),
)
LEGACY = {
    "raw": "runtime/agent-events/hooks.sqlite3",
    "accounting": "data/accounting/accounting.sqlite3",
}


def has_native_sources(owner: History) -> bool:
    """Check whether the workplace has native history sources to import."""
    if owner.scope != "workplace":
        return False
    from ..maintenance.storage_migration import _pins

    return any(_safe(owner.root / path).exists() for path in LEGACY.values()) or any(
        slot["target_relative_path"] in LEGACY.values()
        for slot in _pins(owner.root)["slots"]
    )


def initialize_raw(con: sqlite3.Connection, history: History) -> None:
    """Initialize workplace raw event storage with its declared identity."""
    from ..project.metadata import declared_workplace_id

    owner_id = declared_workplace_id(_safe(history.root / "workplace.yaml"))
    if owner_id:
        con.execute(
            "INSERT OR IGNORE INTO workplace_journal_domains(kind,store_id,owner_id) VALUES('raw',?,?)",
            (uuid4().hex, owner_id),
        )
    con.executemany(
        "INSERT OR IGNORE INTO journal_metadata VALUES(?,?)",
        (("raw.history_count", "0"), ("raw.migration_state", "ready")),
    )


def accounting_owner(con: sqlite3.Connection, origin: str, *, create: bool) -> bool:
    """Read the bound accounting owner from workplace storage."""
    row = con.execute(
        "SELECT owner_id FROM workplace_journal_domains WHERE kind='accounting'"
    ).fetchone()
    if row is None:
        if not create:
            return False
        con.execute(
            "INSERT INTO workplace_journal_domains(kind,store_id,owner_id) VALUES('accounting',?,?)",
            (uuid4().hex, origin),
        )
    elif row[0] != origin:
        raise MaintenanceError("accounting_origin_conflict")
    return True


def native_inventory(context):
    """Inventory the native workplace databases used during migration."""
    from .store import History

    if context.workplace_root is None:
        return []
    with History(context.workplace_root, "workplace").connection() as con:
        if con is None:
            return []
        rows = {
            kind: (store_id, owner)
            for kind, store_id, owner in con.execute(
                "SELECT kind,store_id,owner_id FROM workplace_journal_domains"
            )
        }
    result = []
    for target in context.targets:
        if target.scope != "workplace" or target.kind not in rows:
            continue
        store_id, owner = rows[target.kind]
        if owner != target.owner_id:
            raise MaintenanceError("storage_identity_conflict")
        result.append(
            {
                "kind": target.kind,
                "scope": "workplace",
                "state": "ready",
                "store_id": store_id,
                "target_relative_path": "runtime/pf-runtime-host/registry.sqlite3",
            }
        )
    return result


def legacy_database_targets(
    history: History, host: StorageMigrationHost
) -> tuple[StoreTarget, ...]:
    """Select existing, enrolled databases before preparing the Host or copying data."""
    from ..maintenance.storage_migration import _slot

    targets: dict[str, StoreTarget] = {
        t.kind: t
        for t in host.context.targets
        if t.scope == "workplace" and t.kind in LEGACY
    }
    selected = []
    for kind, relative in LEGACY.items():
        path = _safe(history.root / relative)
        target = targets.get(kind)
        if not path.exists():
            if target is not None and _slot(history.root, target) is not None:
                raise MaintenanceError("history_source_missing")
            continue
        if target is None or target.target != path:
            raise MaintenanceError("storage_enrollment_conflict")
        if not path.is_file():
            raise MaintenanceError("backup_unsafe_path")
        selected.append(target)
    return tuple(selected)


def _pending_backups(
    con: sqlite3.Connection, history: History, targets: tuple[StoreTarget, ...]
) -> list[tuple[StoreTarget, Path, tuple[int, int]]]:
    """Bind the physical sources before copying any of them, outside SQL rollback."""
    from ..maintenance.project_event_publication import (
        PublicationConflict,
        publish_immutable_bytes,
    )
    from .registry_checkpoint import _token
    from .source_checkpoint import database_inventory

    root = _safe(history.root / "maintenance/history-v1")
    selected = {target.kind for target in targets}
    receipts = {kind: _safe(root / f"sqlite-{kind}-source") for kind in LEGACY}
    known = {kind for kind, receipt in receipts.items() if receipt.exists()}
    imported = dict(
        con.execute(
            "SELECT kind,owner_id FROM workplace_journal_domains WHERE backup IS NOT NULL"
        )
    )
    if not (known | imported.keys()) <= selected:
        raise MaintenanceError("history_source_missing")
    pending = []
    # Validate any previous batch before publishing receipts for additional inputs.
    for target in sorted(targets, key=lambda item: item.kind not in known):
        kind = target.kind
        if kind in imported:
            if imported[kind] != target.owner_id:
                raise MaintenanceError("storage_identity_conflict")
            continue
        token = _token(con)
        if token is None or database_inventory(con) is None:
            raise MaintenanceError("history_backup_invalid")
        info = _safe(target.target).stat()
        identity = (info.st_dev, info.st_ino)
        binding = _hash([token, sorted(selected), kind, target.owner_id, identity])
        try:
            publish_immutable_bytes(receipts[kind], binding.encode("ascii"))
        except PublicationConflict as error:
            raise MaintenanceError("history_source_changed") from error
        # A retry can locate the one copy even if the import transaction rolled back.
        pending.append((target, _safe(root / "sql" / binding[-32:]), identity))
    return pending


def import_databases(
    con, history, host, expected_targets: tuple[StoreTarget, ...] | None = None
) -> int:
    """Import records from selected native workplace databases."""
    from itertools import zip_longest

    from ..maintenance.backup import SQLiteBackupService
    from ..maintenance.project_database import (
        _TABLES,
        _finish_metadata,
        _payload,
        _records,
    )
    from ..maintenance.storage_migration import (
        _connection,
        _descriptor,
        _legacy_facts,
        _slot,
    )

    targets = legacy_database_targets(history, host)
    if expected_targets is not None and targets != expected_targets:
        raise MaintenanceError("history_source_changed")
    backup = SQLiteBackupService(timeout=3600, driver=host.service.driver)
    total = 0
    for target, evidence, identity in _pending_backups(con, history, targets):
        kind = target.kind
        path = _safe(target.target)
        evidence.parent.mkdir(parents=True, exist_ok=True)
        existing = evidence.exists()
        proof = backup.verify(evidence) if existing else backup.create(path, evidence)
        slot = _slot(history.root, target)
        with _connection(evidence / "database.sqlite3", host.service.driver) as src:
            facts = _legacy_facts(
                src, target, _descriptor(), parity=False, deadline=None
            )
            source_id = facts["store_id"]
            if slot is not None and (
                slot["state"] != "ready" or slot["store_id"] != source_id
            ):
                raise MaintenanceError("storage_identity_conflict")
            if existing:
                with _connection(path, host.service.driver) as original:
                    original.execute("BEGIN")
                    _verify_original(original, src, allow_frozen=False)
            for table in _TABLES["raw"] if kind == "raw" else tuple(_COLUMNS):
                quoted_table = quote_identifier(table)
                columns = [
                    row[1] for row in src.execute(f"PRAGMA table_info({quoted_table})")
                ]
                # Preserve rowids, foreign keys, cursor floors and immutable revisions.
                names = ",".join(
                    ["rowid", *(quote_identifier(name) for name in columns)]
                )
                # Schema identifiers are quoted and every value is bound below.
                sql = (
                    f"INSERT INTO {quoted_table} ({names}) VALUES ("  # nosec B608
                    + ",".join("?" for _ in range(len(columns) + 1))
                    + ")"
                )
                for record in _records(src, table):
                    row = (
                        _payload(record, table, path, exporting=True)
                        if kind == "raw"
                        else record
                    )
                    con.execute(sql, row)
                    total += 1
                for expected, actual in zip_longest(
                    _records(src, table), _records(con, table)
                ):
                    if actual is None or expected != (
                        _payload(actual, table, path, exporting=False)
                        if kind == "raw"
                        else actual
                    ):
                        raise MaintenanceError("history_import_parity_failed")
            if kind == "raw":
                _finish_metadata(src, con, "raw")
        info = path.stat()
        if (info.st_dev, info.st_ino) != identity:
            raise MaintenanceError("history_source_changed")
        con.execute(
            "INSERT OR REPLACE INTO workplace_journal_domains VALUES(?,?,?,?,?,?)",
            (
                kind,
                source_id or uuid4().hex,
                target.owner_id,
                evidence.name,
                proof["sha256"],
                json.dumps(identity),
            ),
        )
    return total


def _verify_original(
    original: sqlite3.Connection, reference: sqlite3.Connection, *, allow_frozen: bool
) -> None:
    """Compare the live database with its snapshot before import or retirement."""
    from itertools import zip_longest

    from ..maintenance.project_database import _records

    versions = (1, 2) if allow_frozen else (1,)
    if original.execute("PRAGMA user_version").fetchone()[0] not in versions:
        raise MaintenanceError("history_source_changed")
    if (
        original.execute("PRAGMA application_id").fetchone()
        != reference.execute("PRAGMA application_id").fetchone()
    ):
        raise MaintenanceError("history_source_changed")
    tables = "SELECT name,sql FROM sqlite_schema WHERE type='table' ORDER BY name"
    expected = reference.execute(tables).fetchall()
    if original.execute(tables).fetchall() != expected:
        raise MaintenanceError("history_source_changed")
    for table, _ in expected:
        if not table.replace("_", "").isalnum() or any(
            a != b
            for a, b in zip_longest(
                _records(original, table), _records(reference, table)
            )
        ):
            raise MaintenanceError("history_source_changed")


def freeze_imports(history, host) -> None:
    """Released writers check user_version before accepting more records."""
    from ..maintenance.backup import SQLiteBackupService
    from ..maintenance.storage_migration import _connection
    from ..sqlite_storage import transaction

    backup = SQLiteBackupService(timeout=3600, driver=host.service.driver)
    with history.connection(migrate=True) as con:
        if con is None:
            return
        imports = con.execute(
            "SELECT kind,backup,digest,source_identity FROM workplace_journal_domains WHERE backup IS NOT NULL"
        ).fetchall()
    for kind, directory, digest, signature in imports:
        from uuid import UUID

        if UUID(directory).hex != directory or len(digest) != 64:
            raise MaintenanceError("history_backup_invalid")
        bundle = _safe(history.root / "maintenance/history-v1/sql" / directory)
        if backup.verify(bundle)["sha256"] != digest:
            raise MaintenanceError("history_backup_invalid")
        path = _safe(history.root / LEGACY[kind])
        info = path.stat()
        if json.loads(signature) != [info.st_dev, info.st_ino]:
            raise MaintenanceError("history_source_changed")
        with (
            _connection(bundle / "database.sqlite3", host.service.driver) as reference,
            _connection(path, host.service.driver, writable=True) as original,
            transaction(original),
        ):
            _verify_original(original, reference, allow_frozen=True)
            original.execute("PRAGMA user_version=2")
