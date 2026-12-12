"""Explicit offline consolidation of enrolled project journals into project_main."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from itertools import zip_longest
from typing import Any, Literal
from uuid import uuid4

from ..database import Database, SchemaManager
from ..database.schema import _status
from ..project_journals import (
    PROJECT_JOURNALS,
    archive_payload,
    bound_database,
    creation_journal_id,
    expected_journal_id,
    journal_import_blocker,
    read_payload,
    require_domains,
    require_execution,
)
from ..raw_hook_journal import RawHookJournal
from ..sqlite_storage import legacy_events_pending, quote_identifier, transaction
from .backup import SQLiteBackupService
from .contracts import MaintenanceError, StorageMigrationContext, StoreTarget
from .execution_migration import _hash, _read
from .project_event_publication import publish_immutable_bytes
from .remediation import StorageTargetError
from .storage_migration import (
    StorageMigrationHost,
    _connection,
    _descriptor,
    _legacy_facts,
    _publish_pin,
    _safe,
    _slot,
    _uuid,
    storage_owner_root,
    validate_storage_context,
)

_TABLES = {
    "events": ("admissions", "events", "verification_state", "pending_dispatch"),
    "raw": ("receipts", "raw_events", "quarantine", "legacy_locations"),
}
_SEQUENCES = {"events": ("admissions",), "raw": ("receipts", "quarantine")}
_ARCHIVED_COLUMN = {"raw_events": 1, "quarantine": 5}


def _state(
    db: Database,
    context: StorageMigrationContext,
    targets: dict[str, StoreTarget],
) -> str:
    with SchemaManager._driver(db)._admin(db.target, mode="ro", timeout_ms=1000) as con:
        require_execution(con, db)
        status = _status(con, db.target.identity, (PROJECT_JOURNALS,))
        if status.state == "migration_required":
            if any(row[0] == PROJECT_JOURNALS.namespace for row in status.versions):
                raise MaintenanceError("project_journal_schema_unsupported")
            return "migration_required"
        if status.state != "ready":
            raise MaintenanceError("project_journal_schema_unsupported")
        if (
            con.execute("SELECT 1 FROM project_journal_domains LIMIT 1").fetchone()
            is None
        ):
            return "importing"
        require_domains(
            con,
            {
                kind: expected_journal_id(context, target)
                for kind, target in targets.items()
            },
        )
        return (
            journal_import_blocker(con, targets["events"].target.with_suffix(".ndjson"))
            or "ready"
        )


def _source_id(host: StorageMigrationHost, target: StoreTarget) -> str | None:
    context = host.context
    flow = storage_owner_root(context, target)
    slot = _slot(flow, target)
    expected = creation_journal_id(context, target)
    if slot is not None and slot["state"] != "ready":
        raise StorageTargetError("storage_resume_required", target)
    if target.target.exists():
        if slot is None:
            raise MaintenanceError("storage_migration_required")
        store_id = _uuid(slot["store_id"])
        if expected is not None and store_id != expected:
            raise MaintenanceError("storage_identity_conflict")
        return store_id
    if slot is not None:
        raise MaintenanceError("storage_identity_conflict")
    if target.kind == "events":
        legacy = target.target.with_suffix(".ndjson")
        if legacy.exists() and legacy.stat().st_size:
            raise MaintenanceError("journal_migration_required")
    else:
        RawHookJournal.require_legacy_migration(
            target.target,
            project_root=context.project_root,
            workplace_root=context.workplace_root or flow,
        )
    return expected


def _pending_legacy_events(host: StorageMigrationHost, target: StoreTarget) -> bool:
    """Check the old journal owner before committing to this consolidation."""
    events = target.target
    legacy = events.with_suffix(".ndjson")
    if not events.exists():
        return legacy_events_pending(legacy)
    with _connection(events, host.service.driver) as source:
        pending = legacy_events_pending(legacy, source)
    if pending:
        _source_id(host, target)
    return pending


def _plan(host, database, targets, directory, backup):
    """Select immutable verified backups before publishing a resumable plan."""
    if _pending_legacy_events(host, targets["events"]):
        raise MaintenanceError("journal_migration_required")
    attempt = uuid4().hex
    evidence = _safe(directory / attempt)
    evidence.mkdir()
    main_backup = backup.create(database.target.path, evidence / "main")
    sources = {}
    for kind, target in targets.items():
        store_id = _source_id(host, target)
        source = target.target
        digest = None
        signature = None
        if source.exists():
            result = backup.create(source, evidence / kind)
            digest = result["sha256"]
            with _connection(
                evidence / kind / "database.sqlite3", host.service.driver
            ) as db:
                facts = _legacy_facts(
                    db, target, _descriptor(), parity=False, deadline=None
                )
                if facts["store_id"] != store_id:
                    raise MaintenanceError("storage_identity_conflict")
            info = _safe(source).stat()
            signature = [info.st_dev, info.st_ino]
        sources[kind] = {
            "store_id": store_id or uuid4().hex,
            "path": target.target_relative_path,
            "backup_sha256": digest,
            "file_identity": signature,
        }
    plan = {
        "version": 1,
        "directory": attempt,
        "main": database.target.identity.store_id,
        "project": database.target.identity.owner_id,
        "main_backup": main_backup["sha256"],
        "namespace": PROJECT_JOURNALS.checksum,
        "sources": sources,
    }
    publish_immutable_bytes(
        directory / "plan.json", json.dumps(plan, sort_keys=True).encode()
    )
    return plan


def _verify_plan(plan, database, targets, directory, backup):
    if (
        plan.get("version") != 1
        or plan.get("main") != database.target.identity.store_id
        or plan.get("project") != database.target.identity.owner_id
        or plan.get("namespace") != PROJECT_JOURNALS.checksum
        or set(plan["sources"]) != set(targets)
    ):
        raise MaintenanceError("project_journal_plan_conflict")
    evidence = _safe(directory / _uuid(plan["directory"]))
    if backup.verify(evidence / "main")["sha256"] != plan["main_backup"]:
        raise MaintenanceError("project_journal_backup_changed")
    for kind, target in targets.items():
        entry = plan["sources"][kind]
        _uuid(entry["store_id"])
        if entry["path"] != target.target_relative_path:
            raise MaintenanceError("project_journal_plan_conflict")
        if (
            entry["backup_sha256"] is not None
            and backup.verify(evidence / kind)["sha256"] != entry["backup_sha256"]
        ):
            raise MaintenanceError("project_journal_backup_changed")
    return evidence


def _freeze(host, target, entry, evidence, stamp):
    """Fence old binaries using their published migration_state contract."""
    if entry["backup_sha256"] is None:
        context = host.context
        root = storage_owner_root(context, target)
        with host.service._admitted_gate(context, root, None):
            if target.target.exists():
                raise MaintenanceError("storage_source_changed")
            slot = _slot(root, target)
            if slot is None:
                if _source_id(host, target) not in (entry["store_id"], None):
                    raise MaintenanceError("storage_identity_conflict")
                # A published old writer must also refuse to initialize an empty alias.
                _publish_pin(root, target, entry["store_id"], stamp, "ready")
            elif (slot["store_id"], slot["plan_checksum"], slot["state"]) != (
                entry["store_id"],
                stamp,
                "ready",
            ):
                raise MaintenanceError("storage_identity_conflict")
        return
    if _source_id(host, target) != entry["store_id"]:
        raise MaintenanceError("storage_identity_conflict")
    info = _safe(target.target).stat()
    if [info.st_dev, info.st_ino] != entry["file_identity"]:
        raise MaintenanceError("storage_source_changed")
    with (
        _connection(target.target, host.service.driver, writable=True) as src,
        _connection(
            evidence / target.kind / "database.sqlite3", host.service.driver
        ) as saved,
    ):
        before = src.execute("PRAGMA data_version").fetchone()
        current = dict(src.execute("SELECT key,value FROM journal_metadata"))
        frozen = current.get("migration_state") == "consolidated"
        if frozen and current.get("project_database_plan") != stamp:
            raise MaintenanceError("project_journal_plan_conflict")
        if not frozen:
            facts = _legacy_facts(
                src, target, _descriptor(), parity=False, deadline=None
            )
            if facts["store_id"] != entry["store_id"]:
                raise MaintenanceError("storage_identity_conflict")
        expected_meta = dict(saved.execute("SELECT key,value FROM journal_metadata"))
        if frozen:
            expected_meta.update(
                migration_state="consolidated", project_database_plan=stamp
            )
        if current != expected_meta:
            raise MaintenanceError("storage_source_changed")
        for table in (
            *_TABLES[target.kind],
            "sqlite_schema",
            "sqlite_sequence",
            "pf_store_meta",
        ):
            with (
                closing(_records(src, table)) as live,
                closing(_records(saved, table)) as original,
            ):
                if any(a != b for a, b in zip_longest(live, original)):
                    raise MaintenanceError("storage_source_changed")
        with transaction(src):
            if src.execute("PRAGMA data_version").fetchone() != before:
                raise MaintenanceError("storage_source_changed")
            if not frozen:
                src.execute(
                    "INSERT INTO journal_metadata VALUES('project_database_plan',?)",
                    (stamp,),
                )
                src.execute(
                    "UPDATE journal_metadata SET value='consolidated' WHERE key='migration_state'"
                )


def _records(con, table, after=None):
    quoted_table = quote_identifier(table)
    columns = [row[1] for row in con.execute(f"PRAGMA table_info({quoted_table})")]
    if not columns:
        raise MaintenanceError("project_journal_schema_unsupported")
    # The identifier is quoted. A resume cursor is bound separately.
    select = f"SELECT rowid,* FROM {quoted_table}"  # nosec B608
    return con.execute(
        select + (" WHERE rowid>?" if after is not None else "") + " ORDER BY rowid",
        (after,) if after is not None else (),
    )


def _payload(row, table, source, *, exporting):
    index = _ARCHIVED_COLUMN.get(table)
    if index is None or row[index + 1] is None:
        return tuple(row)
    data = list(row)
    data[index + 1] = (archive_payload if exporting else read_payload)(
        source, data[index + 1]
    )
    return tuple(data)


def _copy_table(src, dst, kind, table, source, stamp):
    label = kind + "." + table
    checkpoint = dst.execute(
        "SELECT plan_hash,last_rowid FROM project_journal_imports WHERE table_name=?",
        (label,),
    ).fetchone()
    if checkpoint is not None and checkpoint[0] != stamp:
        raise MaintenanceError("project_journal_plan_conflict")
    quoted_table = quote_identifier(table)
    columns = [row[1] for row in src.execute(f"PRAGMA table_info({quoted_table})")]
    names = ",".join(quote_identifier(name) for name in ["rowid", *columns])
    params = ",".join("?" for _ in range(len(columns) + 1))
    with closing(_records(src, table, checkpoint[1] if checkpoint else None)) as rows:
        while batch := rows.fetchmany(128):
            payloads = [_payload(row, table, source, exporting=True) for row in batch]
            with transaction(dst):
                # The statement uses quoted identifiers and binds every column value.
                dst.executemany(
                    f"INSERT INTO {quoted_table} ({names}) VALUES ({params})",  # nosec B608
                    payloads,
                )
                dst.execute(
                    "INSERT INTO project_journal_imports VALUES(?,?,?) ON CONFLICT(table_name) DO UPDATE SET last_rowid=excluded.last_rowid",
                    (stamp, label, batch[-1][0]),
                )
    digest = hashlib.sha256()
    count = 0
    with (
        closing(_records(src, table)) as original,
        closing(_records(dst, table)) as imported,
    ):
        for before, after in zip_longest(original, imported):
            if (
                before is None
                or after is None
                or before != _payload(after, table, source, exporting=False)
            ):
                raise MaintenanceError("project_journal_parity_failed")
            raw = json.dumps(before, ensure_ascii=False, separators=(",", ":")).encode()
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
            count += 1
    return {"count": count, "sha256": digest.hexdigest()}


def _finish_metadata(src, dst, kind):
    items = (
        list(src.execute("SELECT key,value FROM journal_metadata"))
        if src is not None
        else [
            ("migration_state", "ready"),
            ("history_count", "0"),
        ]
    )
    dst.executemany(
        "INSERT INTO journal_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(kind + "." + k, v) for k, v in items],
    )
    if src is not None:
        for name in _SEQUENCES[kind]:
            floor = src.execute(
                "SELECT seq FROM sqlite_sequence WHERE name=?", (name,)
            ).fetchone()
            dst.execute("DELETE FROM sqlite_sequence WHERE name=?", (name,))
            if floor is not None:
                dst.execute(
                    "INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",
                    (name, floor[0]),
                )
    current = dict(
        dst.execute(
            "SELECT key,value FROM journal_metadata WHERE key LIKE ?", (kind + ".%",)
        )
    )
    if current != {kind + "." + key: value for key, value in items}:
        raise MaintenanceError("project_journal_parity_failed")


def consolidate(
    host: StorageMigrationHost, operation: Literal["inspect", "apply", "resume"]
) -> dict[str, Any]:
    """Consolidate verified project data into its bound native database."""
    context = host.context
    chosen = [t for t in validate_storage_context(context) if t.scope == "project"]
    main = next((t for t in chosen if t.kind == "main"), None)
    if main is None:
        raise MaintenanceError("storage_project_required")
    db = bound_database(host, context, main)
    if db is None:
        raise MaintenanceError("execution_storage_not_ready")
    flow = storage_owner_root(context, main)
    directory = _safe(flow / "maintenance/project-database-v1")
    plan_path = _safe(directory / "plan.json")
    targets: dict[str, StoreTarget] = {t.kind: t for t in chosen if t.kind in _TABLES}
    if set(targets) != set(_TABLES):
        raise MaintenanceError("storage_target_invalid")
    legacy_events = targets["events"].target.with_suffix(".ndjson")
    state = _state(db, context, targets)
    if (
        operation == "inspect"
        and state == "migration_required"
        and not plan_path.exists()
        and _pending_legacy_events(host, targets["events"])
    ):
        state = "journal_migration_required"
    report = {
        "operation": "project-database-" + operation,
        "target_relative_path": main.target_relative_path,
        "state": state,
        "status": "ok",
        "blocked": False,
    }
    if operation == "inspect" or state == "ready":
        return report
    if state not in {"migration_required", "importing"}:
        raise MaintenanceError(state)
    if operation == "resume" and not plan_path.exists():
        raise MaintenanceError("project_journal_plan_missing")

    def qualify():
        if host.service.safety(context).state != "proven":
            raise MaintenanceError("storage_offline_confirmation_required")

    with host.service._admitted_gate(context, flow, None):
        qualify()
    directory.mkdir(parents=True, exist_ok=True)
    backup = SQLiteBackupService(timeout=3600, driver=host.service.driver)
    with host.service.registry_lock(
        directory / "migration", timeout_seconds=30, stale_after_seconds=0
    ):
        state = _state(db, context, targets)
        if state == "ready":
            return {**report, "state": "ready"}
        if state not in {"migration_required", "importing"}:
            raise MaintenanceError(state)
        if not plan_path.exists() and state == "importing":
            raise MaintenanceError("project_journal_plan_missing")
        plan = (
            _read(plan_path)
            if plan_path.exists()
            else _plan(host, db, targets, directory, backup)
        )
        evidence = _verify_plan(plan, db, targets, directory, backup)
        expected = {
            kind: expected_journal_id(context, target)
            for kind, target in targets.items()
        }
        if any(
            plan["sources"][kind]["store_id"] != store_id
            for kind, store_id in expected.items()
        ):
            raise MaintenanceError("storage_identity_conflict")
        stamp = _hash(plan)
        with host.service._admitted_gate(context, flow, None):
            qualify()
        for kind, target in targets.items():
            _freeze(host, target, plan["sources"][kind], evidence, stamp)
        manager = SchemaManager()
        manager.apply(db, (PROJECT_JOURNALS,))
        checks = {}
        with manager._driver(db)._admin(db.target, mode="rw", timeout_ms=10000) as dst:
            if _status(dst, db.target.identity, (PROJECT_JOURNALS,)).state != "ready":
                raise MaintenanceError("project_journal_schema_unsupported")
            with transaction(dst):
                dst.execute(
                    "INSERT INTO project_journal_imports VALUES(?, 'plan', 0) ON CONFLICT(table_name) DO NOTHING",
                    (stamp,),
                )
                if dst.execute(
                    "SELECT plan_hash FROM project_journal_imports WHERE table_name='plan'"
                ).fetchone() != (stamp,):
                    raise MaintenanceError("project_journal_plan_conflict")
            for kind, target in targets.items():
                entry = plan["sources"][kind]
                if entry["backup_sha256"] is None:
                    with transaction(dst):
                        _finish_metadata(None, dst, kind)
                    continue
                with _connection(
                    evidence / kind / "database.sqlite3", host.service.driver
                ) as src:
                    for table in _TABLES[kind]:
                        checks[table] = _copy_table(
                            src, dst, kind, table, target.target, stamp
                        )
                    with transaction(dst):
                        _finish_metadata(src, dst, kind)
            if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise MaintenanceError("storage_integrity_failed")
            with host.service._admitted_gate(context, flow, None):
                qualify()
                live_context = host.context
                if live_context != context:
                    raise MaintenanceError("storage_enrollment_conflict")
                current = bound_database(host, live_context, main)
                if current is None or current.target != db.target:
                    raise MaintenanceError("storage_identity_conflict")
                publish_immutable_bytes(
                    directory / "verified.json",
                    json.dumps(checks, sort_keys=True).encode(),
                )
                with transaction(dst):
                    for kind, entry in plan["sources"].items():
                        dst.execute(
                            "INSERT INTO project_journal_domains VALUES(?,?)",
                            (kind, entry["store_id"]),
                        )
                    require_domains(dst, expected)
                blocker = journal_import_blocker(dst, legacy_events)
                if blocker:
                    raise MaintenanceError(blocker)
        return {**report, "state": "ready", "verified_tables": checks}
