"""Offline, replayable import of the previous history streams."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.ids import opaque_identity_digest, safe_id
from ..maintenance.contracts import MaintenanceError, StoreTarget
from ..maintenance.project_event_publication import _publish_staged, _sync_parent
from ..maintenance.remediation import HistoryRecoveryError
from ..maintenance.storage_migration import StorageMigrationHost, _safe
from .store import History, encode


@dataclass(frozen=True)
class Source:
    """Identify a legacy history file and its destination record stream."""

    path: Path
    kind: str
    stream: str = ""


def _files(base: Path, folder: str, pattern: str) -> Iterator[Path]:
    directory = _safe(base / folder)
    if directory.exists():
        for path in sorted(directory.glob(pattern)):
            if not _safe(path).is_file():
                raise MaintenanceError("history_source_invalid")
            yield path


def sources(owner: History) -> Iterator[Source]:
    """Enumerate legacy files associated with the selected history owner."""
    base = owner.directory
    for path in _files(base, "runtime/authoring-transactions", "*/journal.yaml"):
        yield Source(path, "authoring_transaction", path.parent.name)
    if owner.scope == "workplace":
        for name, kind in (
            ("runtime/events/events.ndjson", "resource"),
            ("runtime/agent-ledger/sessions.ndjson", "ledger"),
            ("runtime/pf-runtime/logs/operator.log", "operator"),
            ("learning/exports.ndjson", "learning"),
        ):
            path = _safe(base / name)
            if path.exists():
                if not path.is_file():
                    raise MaintenanceError("history_source_invalid")
                yield Source(path, kind)
        for stream in ("stdout", "stderr"):
            path = _safe(base / f"runtime/pf-runtime/logs/runtime.{stream}.log")
            if path.exists():
                yield Source(path, "output", "runtime/" + stream)
        return
    paths = _files(base, "runtime/chat/transcripts", "*.ndjson")
    for path in sorted(
        paths,
        key=lambda p: (bool(re.fullmatch(r"session-[0-9a-f]{64}", p.stem)), p.name),
    ):
        yield Source(path, "chat")
    for path in _files(base, "runtime/telemetry", "*.ndjson"):
        yield Source(path, "telemetry", path.stem)
    for path in _files(base, "authoring/processes", "*/authoring-log.md"):
        yield Source(path, "authoring", path.parent.name)
    from ..diagnostics import log_files

    for path in reversed(log_files(base / "runtime/diagnostics")):
        if _safe(path).is_file():
            yield Source(path, "diagnostics")


def _digest(path: Path) -> str:
    with _safe(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verified_original(source: Path, originals: Path) -> str | None:
    digest = _digest(source)
    original = _safe(originals / digest)
    if not original.exists():
        return None
    if not original.is_file() or _digest(original) != digest:
        raise MaintenanceError("history_backup_invalid")
    return digest


def _retired_workplace_sources(workplace: Path) -> Iterator[tuple[str, str]]:
    bundle = _safe(workplace / "maintenance/history-v1")
    retired = _safe(bundle / "retired")
    originals = _safe(bundle / "originals")
    if not retired.is_dir():
        return
    for source in sources(History(retired, "workplace")):
        relative = source.path.relative_to(retired)
        if _safe(workplace / relative).exists():
            continue  # An occupied destination is checked when retiring its active source.
        digest = _verified_original(source.path, originals)
        if digest is None:
            raise MaintenanceError("history_backup_invalid")
        yield relative.as_posix(), digest


def has_workplace_history_backup(workplace: Path) -> bool:
    """Detect a previous import even before its first source was retired."""
    return _safe(workplace / "maintenance/history-v1").exists()


def _validate_saved_sources(
    directory: Path, registered: dict[str, str], active: set[str]
) -> None:
    """Every committed source must still have its original and active or retired bytes."""
    bundle = directory / "maintenance/history-v1"
    for path, digest in registered.items():
        if not isinstance(path, str) or not isinstance(digest, str):
            raise MaintenanceError("history_backup_invalid")
        relative = Path(path)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise MaintenanceError("history_backup_invalid")
        current = (
            directory / relative if path in active else bundle / "retired" / relative
        )
        for copy in (current, bundle / "originals" / digest):
            if not _safe(copy).is_file() or _digest(copy) != digest:
                raise MaintenanceError("history_backup_invalid")


def _backup(source: Path, directory: Path) -> tuple[Path, str, int]:
    directory = _safe(directory)
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as copy:
        staged = Path(copy.name)
    try:
        with _safe(source).open("rb") as original, staged.open("wb") as target:
            for chunk in iter(lambda: original.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        final = _safe(directory / digest.hexdigest())
        if not final.exists():
            _publish_staged(staged, final)
            staged.unlink(missing_ok=True)
            _sync_parent(final)
        if _digest(final) != digest.hexdigest():
            raise MaintenanceError("history_backup_invalid")
        return final, digest.hexdigest(), size
    finally:
        staged.unlink(missing_ok=True)


def _entry(source: Source, line: bytes) -> tuple[str, str | None, dict[str, Any]]:
    if source.kind == "authoring":
        return source.stream, None, {"text": line.decode("utf-8")}
    record = json.loads(line.decode("utf-8-sig"))
    if not isinstance(record, dict):
        raise ValueError("history object required")
    if source.kind == "chat":
        session = record.get("session_id")
        key = record.get("message_id")
        if (
            not isinstance(session, str)
            or not session
            or not isinstance(key, str)
            or not key
        ):
            raise ValueError("missing chat identity")
        if source.path.stem not in {
            safe_id(session, "session"),
            "session-" + opaque_identity_digest(session),
        }:
            raise ValueError("chat source identity mismatch")
        if not isinstance(record.get("message"), dict) or not isinstance(
            record["message"].get("content"), str
        ):
            raise ValueError("missing chat body")
        return session, key, record
    key = record.get("event_id") if source.kind == "resource" else None
    if key is not None and not isinstance(key, str):
        raise ValueError("invalid event identity")
    return source.stream, key or None, record


def _import(
    con: sqlite3.Connection, owner: History, source: Source, directory: Path
) -> tuple[str, int]:
    path = source.path.relative_to(owner.directory).as_posix()
    backup, digest, size = _backup(source.path, directory)
    existing = con.execute(
        "SELECT digest,records FROM history_sources WHERE path=?", (path,)
    ).fetchone()
    if existing is not None:
        if existing[0] != digest:
            raise MaintenanceError("history_source_changed")
        return digest, existing[1]
    count = 0
    if source.kind == "output":
        from .output import CHUNK, append_bytes, end_offset

        position = end_offset(con, source.stream)
        with backup.open("rb") as data:
            for block in iter(lambda: data.read(CHUNK), b""):
                position = append_bytes(con, source.stream, position, block)
                count += 1
        con.execute(
            "INSERT INTO history_sources VALUES(?,?,?,?)", (path, digest, size, count)
        )
        return digest, count
    if source.kind == "authoring_transaction":
        from ..authoring.journals import store_snapshot
        from ..common.yaml_io import load_yaml_document

        record = load_yaml_document(backup)
        seq = store_snapshot(con, owner, source.stream, record)
        con.execute("INSERT INTO history_source_lines VALUES(?,?,?)", (path, 1, seq))
        con.execute("INSERT INTO history_sources VALUES(?,?,?,1)", (path, digest, size))
        return digest, 1
    group: int | None = None
    with backup.open("rb") as data:
        for index, line in enumerate(data, 1):
            if not line.strip() and source.kind != "authoring":
                continue
            try:
                stream, key, record = _entry(source, line)
            except (ValueError, UnicodeError) as error:
                raise MaintenanceError("history_source_invalid") from error
            if source.kind == "diagnostics":
                from ..diagnostics import _epoch
                from .diagnostic import add, segment

                stamp = source.path.stat().st_mtime
                if group is None:
                    group = segment(con, _epoch(record["timestamp"]), stamp)
                seq = add(con, owner, group, record, len(line), stamp)
                con.execute(
                    "INSERT INTO history_source_lines VALUES(?,?,?)", (path, index, seq)
                )
                count += 1
                continue
            prior = None
            if key is not None:
                prior = con.execute(
                    "SELECT seq,record FROM history_records WHERE kind=? AND stream=? AND item_id=?",
                    (source.kind, stream, key),
                ).fetchone()
            if prior is None:
                seq = owner.insert(con, source.kind, stream, record, item_id=key)
            elif encode(record) == prior[1]:
                seq = prior[0]
            else:
                raise MaintenanceError("history_identity_conflict")
            con.execute(
                "INSERT INTO history_source_lines VALUES(?,?,?)", (path, index, seq)
            )
            count += 1
    con.execute(
        "INSERT INTO history_sources VALUES(?,?,?,?)", (path, digest, size, count)
    )
    return digest, count


def _verify_journal_backup(
    workplace: Path, backup: Path, available: dict[str, str]
) -> None:
    """Compare every original path and hash with a separate pre-import Workplace backup."""
    from ..project.metadata import declared_workplace_id
    from ..runtime.host_registry import HostRegistry
    from .registry_checkpoint import verify_journal_owner

    root = _safe(backup).resolve()
    live = workplace.resolve()
    if root.is_relative_to(live) or live.is_relative_to(root) or not root.is_dir():
        raise MaintenanceError("history_backup_invalid")
    if has_workplace_history_backup(root):
        raise MaintenanceError("history_backup_invalid")
    owner_id = declared_workplace_id(_safe(live / "workplace.yaml"))
    if (
        owner_id is None
        or declared_workplace_id(_safe(root / "workplace.yaml")) != owner_id
    ):
        raise MaintenanceError("history_backup_invalid")
    verify_journal_owner(HostRegistry(live), root)
    expected = {}
    for source in sources(History(root, "workplace")):
        relative = source.path.relative_to(root)
        paths = (live / relative, live / "maintenance/history-v1/retired" / relative)
        if any(_safe(path).is_file() and source.path.samefile(path) for path in paths):
            raise MaintenanceError("history_backup_invalid")
        expected[relative.as_posix()] = _digest(source.path)
    if expected != available:
        raise MaintenanceError("history_backup_invalid")


def _prepare_workplace_registry(
    owner: History,
    files: list[Source],
    host: StorageMigrationHost | None,
    *,
    resume: bool,
    verified_host_backup: Path | None,
    verified_journal_backup: Path | None,
) -> tuple[dict[str, str], tuple[StoreTarget, ...]]:
    from ..project.metadata import declared_workplace_id
    from ..runtime.execution_admission import ExecutionAdmission
    from ..runtime.host_registry import HostRegistry
    from . import registry_checkpoint, source_checkpoint
    from .workplace import (
        database_identities,
        legacy_database_targets,
        verify_initial_databases,
    )

    registry = HostRegistry(owner.root)
    bundle = _safe(owner.root / "maintenance/history-v1")
    receipt = _safe(bundle / "registry-checkpoint")
    with (
        ExecutionAdmission().workplace(owner.root)
        if host is not None
        else nullcontext()
    ):
        retired = dict(_retired_workplace_sources(owner.root))
        active = {
            source.path.relative_to(owner.root).as_posix(): _digest(source.path)
            for source in files
        }
        available = retired | active
        source_checkpoint.verify(bundle, available)
        initial = source_checkpoint.initial(bundle)
        originals = _safe(bundle / "originals")
        saved = set()
        if originals.is_dir():
            expected = set(available.values())
            for copy in originals.iterdir():
                if re.fullmatch(r"[a-f0-9]{64}", copy.name):
                    if (
                        not _safe(copy).is_file()
                        or copy.name not in expected
                        or _digest(copy) != copy.name
                    ):
                        raise MaintenanceError("history_backup_invalid")
                    saved.add(copy.name)
        has_ledger = any(source.kind == "ledger" for source in files)
        checkpoint = registry_checkpoint.verify(
            registry,
            receipt,
            retired,
            active_backups={
                path: digest for path, digest in active.items() if digest in saved
            },
            initial=initial,
            backups_started=bundle.exists(),
            resume=resume,
            verified_host_backup=verified_host_backup,
            journal_backup_supplied=verified_journal_backup is not None,
        )
        registered = checkpoint.registered
        _validate_saved_sources(owner.root, registered, set(active))
        planned = (
            checkpoint.inventory
            if checkpoint.inventory is not None
            else initial.records
            if initial
            else None
        )
        if initial is not None and not initial.records.items() <= available.items():
            raise MaintenanceError("history_backup_invalid")
        if planned is not None:
            if not planned.items() <= available.items() or (
                planned != available
                and (
                    resume
                    or planned != registered
                    or not planned.keys() <= retired.keys()
                )
            ):
                raise MaintenanceError("history_backup_invalid")
        completed_legacy = (
            checkpoint.ready
            and bool(registered)
            and not active
            and registered == retired
            and saved == set(registered.values())
        )
        needs_inventory = (
            planned is None
            and not completed_legacy
            and (resume or checkpoint.started or bundle.exists())
        )
        inputs = {}
        if checkpoint.host_backup:
            inputs["verified_host_backup"] = checkpoint.host_backup
        if verified_journal_backup is not None:
            try:
                _verify_journal_backup(owner.root, verified_journal_backup, available)
                inputs["verified_journal_backup"] = "verified"
            except (MaintenanceError, OSError, ValueError):
                inputs["verified_journal_backup"] = "invalid"
        elif needs_inventory:
            inputs["verified_journal_backup"] = "required"
        if any(state != "verified" for state in inputs.values()):
            raise HistoryRecoveryError(inputs)
        identities = database_identities(owner)
        if initial is not None and initial.databases is not None:
            verify_initial_databases(
                owner, initial.databases, identities, ready=checkpoint.ready
            )
        if host is None:
            return available, ()
        # SQLite backups need the same Host binding even with no file journals.
        databases = legacy_database_targets(owner, host)
        if identities.keys() != {target.kind for target in databases}:
            raise MaintenanceError("history_source_changed")
        if has_ledger:
            missing_selector = not registry._safe(registry.selector).exists()
            if missing_selector:
                context = host.context
                if context.workplace_root != registry.workplace:
                    raise MaintenanceError("storage_enrollment_conflict")
                if declared_workplace_id(_safe(owner.root / "workplace.yaml")) is None:
                    raise MaintenanceError("owner_identity_required")
                if host.service.safety(context).state != "proven":
                    raise MaintenanceError("storage_offline_confirmation_required")
            registry.ensure(legacy_ledger_migration=missing_selector)
        elif files or databases:
            registry.ensure()
        if (
            files
            or databases
            or checkpoint.started
            or initial is not None
            or verified_journal_backup is not None
        ):
            if initial is None:
                source_checkpoint.publish_initial(
                    bundle,
                    available,
                    registry_checkpoint.binding_token(registry),
                    identities,
                )
            if not checkpoint.bound:
                registry_checkpoint.bind(registry, receipt)
            source_checkpoint.pin(registry, available, checkpoint.inventory)
        return available, databases


def migrate(
    owner: History,
    *,
    apply: bool,
    host: StorageMigrationHost | None = None,
    resume: bool = False,
    verified_host_backup: Path | None = None,
    verified_journal_backup: Path | None = None,
) -> dict[str, Any]:
    """Migrate verified legacy records into their bound history database."""
    files = list(sources(owner))
    expected: dict[str, str] | None = None
    databases: tuple[StoreTarget, ...] = ()
    if owner.scope == "workplace":
        if apply and host is None:
            raise MaintenanceError("storage_host_required")
        expected, databases = _prepare_workplace_registry(
            owner,
            files,
            host if apply else None,
            resume=resume,
            verified_host_backup=verified_host_backup,
            verified_journal_backup=verified_journal_backup,
        )

    report: dict[str, Any] = {
        "scope": owner.scope,
        "files": len(files),
        "status": "ready",
        "records": 0,
    }
    with owner.connection(write=apply, migrate=True) as con:
        if con is None:
            return {**report, "status": "migration_required"}
        registered = dict(con.execute("SELECT path,digest FROM history_sources"))
        if owner.scope == "workplace":
            from .workplace import database_identities, verify_imports

            imported = verify_imports(
                con, owner, host.service.driver if host else owner.driver, repair=apply
            )
            if not apply and database_identities(owner).keys() - imported:
                report["status"] = "migration_required"
        if apply:
            con.execute(
                "UPDATE history_control SET state='importing' WHERE singleton=1"
            )
        elif (
            con.execute(
                "SELECT state FROM history_control WHERE singleton=1"
            ).fetchone()[0]
            != "ready"
        ):
            report["status"] = "resume_required"
        if apply and owner.scope == "workplace":
            from .workplace import import_databases

            report["native_records"] = import_databases(con, owner, host, databases)
        if apply and owner.scope == "project":
            from .output import import_worker_outputs

            report["worker_streams"] = import_worker_outputs(con, owner)
        signatures = {}
        for source in files:
            path = source.path.relative_to(owner.directory).as_posix()
            if apply:
                digest, count = _import(
                    con,
                    owner,
                    source,
                    owner.directory / "maintenance/history-v1/originals",
                )
                signatures[path] = digest
                report["records"] += count
            elif path not in registered:
                report["status"] = "migration_required"
            elif _digest(source.path) != registered[path]:
                raise MaintenanceError("history_source_changed")
        if apply and (
            (expected is not None and registered | signatures != expected)
            or [item.path for item in sources(owner)] != [item.path for item in files]
            or any(
                _digest(owner.directory / path) != digest
                for path, digest in signatures.items()
            )
        ):
            raise MaintenanceError("history_source_changed")
        if not apply:
            report["records"] = con.execute(
                "SELECT coalesce(sum(records),0) FROM history_sources"
            ).fetchone()[0]
    if apply:
        # Keep the byte-identical originals outside the active journal paths.
        # Each rename can be resumed independently after the SQL transaction.
        retired = _safe(owner.directory / "maintenance/history-v1/retired")
        for source in files:
            relative = source.path.relative_to(owner.directory)
            old = _safe(source.path)
            target = _safe(retired / relative)
            digest = signatures[relative.as_posix()]
            if (
                _digest(old) != digest
                or _digest(
                    owner.directory / "maintenance/history-v1/originals" / digest
                )
                != digest
            ):
                raise MaintenanceError("history_source_changed")
            if target.exists():
                raise MaintenanceError("history_retirement_conflict")
            target.parent.mkdir(parents=True, exist_ok=True)
            old.rename(target)
            _sync_parent(target)
            _sync_parent(old)
    if apply and owner.scope == "workplace" and host is not None:
        from .workplace import freeze_imports

        freeze_imports(owner, host)
    if apply:
        with owner.write_connection(migrate=True) as con:
            registered = dict(con.execute("SELECT path,digest FROM history_sources"))
            if expected is not None and registered != expected:
                raise MaintenanceError("history_backup_invalid")
            _validate_saved_sources(owner.directory, registered, set())
            con.execute("UPDATE history_control SET state='ready' WHERE singleton=1")
            report["records"] = con.execute(
                "SELECT coalesce(sum(records),0) FROM history_sources"
            ).fetchone()[0]
    return report
