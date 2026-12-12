"""Workplace-owned native hook and accounting namespaces."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from ..accounting.storage import _COLUMNS
from ..accounting.storage import _SCHEMA as ACCOUNTING_DDL
from ..database import DatabaseFactory, SchemaDefinition
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..maintenance.storage_migration import _safe
from ..raw_hook_journal import SCHEMA as RAW_DDL
from ..sqlite_storage import quote_identifier

if TYPE_CHECKING:
    from ..database import SQLiteDriver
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


def _identity_digest(identity: tuple[int, int]) -> str:
    # Source inventories use bare hex digests, unlike versioned schema hashes.
    return _hash(list(identity)).removeprefix("sha256:")


def database_identities(history: History) -> dict[str, str]:
    """Bind the physical SQL inputs before publishing the first file receipt."""
    identities = {}
    for kind, relative in LEGACY.items():
        path = _safe(history.root / relative)
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if not path.is_file():
            raise MaintenanceError("backup_unsafe_path")
        identities[kind] = _identity_digest((info.st_dev, info.st_ino))
    return identities


def verify_initial_databases(
    history: History,
    declared: dict[str, str],
    identities: dict[str, str],
    *,
    ready: bool,
) -> None:
    """Keep the original SQL inputs and recognize a later committed batch."""
    if not declared.keys() <= identities.keys():
        raise MaintenanceError("history_source_missing")
    if not declared.items() <= identities.items():
        raise MaintenanceError("history_source_changed")
    added = identities.keys() - declared.keys()
    if ready or not added:
        return
    # The immutable receipt describes the first batch. A separate import may
    # have committed more domains before its legacy writers were retired.
    with history.connection(migrate=True) as con:
        if con is not None:
            added.difference_update(
                kind
                for (kind,) in con.execute(
                    "SELECT kind FROM workplace_journal_domains WHERE backup IS NOT NULL"
                )
            )
    if added:
        raise MaintenanceError("history_source_changed")


def _pending_backups(
    con: sqlite3.Connection, history: History, targets: tuple[StoreTarget, ...]
) -> list[tuple[StoreTarget, Path, tuple[int, int]]]:
    """Bind the physical sources before copying any of them, outside SQL rollback."""
    from ..maintenance.project_event_publication import (
        PublicationConflict,
        publish_immutable_bytes,
    )
    from .registry_checkpoint import _token
    from .source_checkpoint import database_inventory, initial

    root = _safe(history.root / "maintenance/history-v1")
    selected = {target.kind for target in targets}
    first = initial(root)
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
        if (
            first is not None
            and first.databases is not None
            and kind in first.databases
            and first.databases[kind] != _identity_digest(identity)
        ):
            raise MaintenanceError("history_source_changed")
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
) -> bool:
    """Verify the original against its snapshot and report if already frozen."""
    from itertools import zip_longest

    from ..maintenance.project_database import _records

    versions = (1, 2) if allow_frozen else (1,)
    version = original.execute("PRAGMA user_version").fetchone()[0]
    if version not in versions:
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
    return bool(version == 2)


def _verify_archives(
    con: sqlite3.Connection,
    reference: sqlite3.Connection,
    path: Path,
    *,
    repair: bool,
) -> None:
    """Check only the immutable raw records imported from this snapshot."""
    from ..project_journals import archive_payload, read_payload

    for source, lookup in (
        (
            "SELECT raw_event_id,record FROM raw_events",
            "SELECT record FROM raw_events WHERE raw_event_id=?",
        ),
        (
            "SELECT seq,record FROM quarantine WHERE record IS NOT NULL",
            "SELECT record FROM quarantine WHERE seq=?",
        ),
    ):
        for key, body in reference.execute(source):
            expected = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
            if con.execute(lookup, (key,)).fetchone() != (expected,):
                raise MaintenanceError("history_import_parity_failed")
            try:
                read_payload(path, expected)
            except MaintenanceError as error:
                if not repair or error.code != "raw_archive_unavailable":
                    raise
                archive_payload(path, body)
                read_payload(path, expected)


def verify_imports(
    con: sqlite3.Connection,
    history: History,
    driver: SQLiteDriver | None,
    *,
    repair: bool = False,
    freeze: bool = False,
) -> set[str]:
    """Validate persisted sources before changing readiness or retiring writers."""
    from ..maintenance.backup import SQLiteBackupService
    from ..maintenance.storage_migration import _connection
    from ..sqlite_storage import transaction

    imports = con.execute(
        "SELECT kind,backup,digest,source_identity FROM workplace_journal_domains WHERE backup IS NOT NULL"
    ).fetchall()
    if not imports:
        return set()
    driver = driver or DatabaseFactory.resolve_driver()
    backup = SQLiteBackupService(timeout=3600, driver=driver)
    for kind, directory, digest, signature in imports:
        if (
            kind not in LEGACY
            or not isinstance(directory, str)
            or not re.fullmatch(r"[a-f0-9]{32}", directory)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise MaintenanceError("history_backup_invalid")
        bundle = _safe(history.root / "maintenance/history-v1/sql" / directory)
        if backup.verify(bundle)["sha256"] != digest:
            raise MaintenanceError("history_backup_invalid")
        path = _safe(history.root / LEGACY[kind])
        try:
            info = path.stat()
        except FileNotFoundError as error:
            raise MaintenanceError("history_source_missing") from error
        if signature != json.dumps((info.st_dev, info.st_ino)):
            raise MaintenanceError("history_source_changed")
        with (
            _connection(bundle / "database.sqlite3", driver) as reference,
            _connection(path, driver, writable=freeze) as original,
            transaction(original) if freeze else nullcontext(),
        ):
            if not freeze:
                original.execute("BEGIN")
            frozen = _verify_original(original, reference, allow_frozen=True)
            if kind == "raw":
                _verify_archives(con, reference, path, repair=repair)
            if freeze and not frozen:
                original.execute("PRAGMA user_version=2")
    return {row[0] for row in imports}


def freeze_imports(history: History, host: StorageMigrationHost) -> None:
    """Released writers check user_version before accepting more records."""
    with history.connection(migrate=True) as con:
        if con is not None:
            verify_imports(con, history, host.service.driver, freeze=True)
