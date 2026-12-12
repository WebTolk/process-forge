"""Order explicit legacy journal imports, backups and recovery evidence.

JournalMaintenanceService composes the existing journal owners with narrow
backup and scanner ports. It performs no transport or task lifecycle work.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections import deque
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .storage_migration import StorageMigrationHost
from uuid import uuid4

from processforge_core.configuration import ConfigurationProvider
from processforge_core.database import DatabaseFactory, SQLiteDriver
from processforge_core.database.errors import DatabaseError
from processforge_core.maintenance.contracts import (
    BackupPort,
    JournalRow,
    JournalScanPort,
    JournalSource,
    JsonObject,
    MaintenanceError,
)
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.raw_hook_journal import RawHookJournal
from processforge_core.sqlite_storage import (
    LEGACY_ADMISSION_ORDER_CHECKED,
    JournalError,
    legacy_import_manifest,
    legacy_import_order_pending,
    metadata,
    set_metadata,
    transaction,
)


def _scan_report() -> JsonObject:
    return {
        "events_rows": 0,
        "raw_rows": 0,
        "other_project_raw": 0,
        "invalid": 0,
        "blocked": False,
        "diagnostics": [],
        "sources": [],
        "read_rows": 0,
        "valid_rows": 0,
        "invalid_rows": 0,
        "skipped_rows": 0,
        "duplicate_rows": 0,
    }


def _safe_path(path: Path) -> None:
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise MaintenanceError("migration_unsafe_path")


def _signature(path: Path) -> tuple[int, int, int, int, int]:
    _safe_path(path)
    value = path.stat()
    if not path.is_file():
        raise MaintenanceError("migration_source_not_file")
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _database_identity(path: Path) -> tuple[int, int] | None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        _safe_path(path.with_name(path.name + suffix))
    try:
        value = path.stat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        raise MaintenanceError("migration_destination_not_file")
    return value.st_dev, value.st_ino


def _encoded(record: JsonObject) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _evidence(directory: Path | None, name: str, report: JsonObject) -> None:
    if directory is None:
        return
    path = directory / (name + ".json")
    _safe_path(path)
    content = (
        json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    ).encode("utf-8")
    # Each phase is exclusive and durable; interrupted writes cannot replace
    # earlier recovery facts or claim to be a completed report.
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    report["evidence"].append(
        {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}
    )


@dataclass(frozen=True)
class _PreviousImport:
    result: Path
    before: int
    after: int
    backup_kind: str | None
    sources: list[object]
    attempts: int


@dataclass(frozen=True)
class _ImportSnapshot:
    path: Path
    signature: tuple[int, int, int, int, int]
    manifest: list[object] | None
    sequence: int


_ImportStep = tuple[_PreviousImport, _ImportSnapshot | None]
_LEGACY_IMPORT_BATCH_SIZE = 500


def _previous_import_receipts(
    roots: set[Path], destinations: set[Path], history_count: int
) -> list[_PreviousImport]:
    receipts: list[_PreviousImport] = []
    for root in sorted(roots):
        _safe_path(root)
        for path in root.glob("operation-*/result.json"):
            _safe_path(path)
            try:
                result = json.loads(path.read_bytes())
            except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if (
                not isinstance(result, dict)
                or result.get("applied") is not True
                or result.get("status") != "ready"
                or result.get("migration_state") != "ready"
                or not isinstance(result.get("sources"), list)
            ):
                continue
            backups = result.get("backups")
            if not isinstance(backups, list):
                continue
            previous = next(
                (
                    backup
                    for backup in backups
                    if isinstance(backup, dict)
                    and backup.get("kind") in {"events", "project_main"}
                    and backup.get("status") in {"missing", "verified"}
                    and isinstance(backup.get("database"), str)
                    and Path(backup["database"]) in destinations
                ),
                None,
            )
            if previous is None:
                continue
            verification = result.get("verification")
            before_counts = result.get("before_counts")
            imported_counts = result.get("imported_counts")
            if (
                not isinstance(verification, dict)
                or verification.get("source_hashes") != "verified"
                or not isinstance(before_counts, dict)
                or not isinstance(imported_counts, dict)
            ):
                continue
            before = before_counts.get("events")
            imported = imported_counts.get("events")
            if (
                type(before) is not int
                or type(imported) is not int
                or before < 0
                or imported < 0
                or before + imported > history_count
                or (before > 0 and previous["status"] != "verified")
            ):
                continue
            present_counts = result.get("already_present_counts")
            present = (
                present_counts.get("events")
                if isinstance(present_counts, dict)
                else None
            )
            attempted = result.get("events_rows")
            attempts = (
                attempted
                if type(attempted) is int
                and type(present) is int
                and present >= 0
                and attempted == imported + present
                else 0
            )
            receipts.append(
                _PreviousImport(
                    path,
                    before,
                    before + imported,
                    previous["kind"] if previous["status"] == "verified" else None,
                    result["sources"],
                    attempts,
                )
            )
    return sorted(
        receipts, key=lambda receipt: (-receipt.after, receipt.before, receipt.result)
    )


def _admission_sequence(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT seq FROM sqlite_sequence WHERE name='admissions'"
    ).fetchone()
    return int(row[0]) if row is not None else 0


@contextmanager
def _read_import_snapshot(
    path: Path, signature: tuple[int, int, int, int, int], driver: SQLiteDriver
) -> Iterator[sqlite3.Connection]:
    if _signature(path) != signature:
        raise MaintenanceError("migration_source_changed")
    with closing(driver._connect(path.as_uri() + "?mode=ro", uri=True)) as snapshot:
        yield snapshot
    if _signature(path) != signature:
        raise MaintenanceError("migration_source_changed")


class _DivergentHistory(MaintenanceError):
    """The verified backup belongs to a different sequence of admissions."""


def _verify_admission_prefix(
    snapshot: sqlite3.Connection, current: sqlite3.Connection, sequence: int
) -> None:
    """A pre-import backup must describe the same append-only admissions."""
    if sequence > _admission_sequence(current):
        raise _DivergentHistory("migration_legacy_receipt_required")
    query = (
        "SELECT a.seq, a.event_id, a.payload_hash, e.event_id FROM admissions AS a "
        "LEFT JOIN events AS e ON e.seq = a.seq WHERE a.seq <= ? ORDER BY a.seq"
    )
    saved = snapshot.execute(query, (sequence,))
    active = current.execute(query, (sequence,))
    for before, live in zip_longest(saved, active):
        if before is None or live is None or before[:2] != live[:2]:
            raise _DivergentHistory("migration_legacy_receipt_required")
        if before[2] != live[2]:
            raise MaintenanceError("journal_migration_record_mismatch")
        if before[3] is not None and before[3] != live[3]:
            raise _DivergentHistory("migration_legacy_receipt_required")


def _snapshot_before_import(
    receipt: _PreviousImport,
    backup: BackupPort,
    driver: SQLiteDriver,
    current: sqlite3.Connection,
) -> _ImportSnapshot | None:
    if receipt.backup_kind is None:
        return None
    bundle = receipt.result.parent / "backups" / receipt.backup_kind
    database = bundle / "database.sqlite3"
    _safe_path(database)
    if not database.is_file():
        raise MaintenanceError("migration_legacy_receipt_required")
    signature = _signature(database)
    verified = backup.verify(bundle)
    if (
        verified.get("integrity_check") != "ok"
        or verified.get("status") not in {"ok", "ready", "verified"}
        or verified.get("verified") is False
    ):
        raise MaintenanceError("migration_backup_unverified")
    with _read_import_snapshot(database, signature, driver) as snapshot:
        state = metadata(snapshot, "migration_state", domain="events")
        history = snapshot.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        if history != receipt.before or (
            state != "ready" and (state != "importing" or receipt.before != 0)
        ):
            raise MaintenanceError("migration_legacy_receipt_required")
        sequence = _admission_sequence(snapshot)
        _verify_admission_prefix(snapshot, current, sequence)
        imported = (
            receipt.before > 0
            and metadata(snapshot, "legacy_imported", domain="events") == "1"
        )
        sources = legacy_import_manifest(snapshot) if imported else None
        if imported and sources is None:
            raise MaintenanceError("migration_legacy_receipt_required")
    return _ImportSnapshot(database, signature, sources, sequence)


def _live_tail_proven(
    connection: sqlite3.Connection,
    receipt: _PreviousImport,
    before_sequence: int,
    history_count: int,
) -> bool:
    if receipt.attempts == 0:
        return False
    # Returning to this manifest repeats every recorded admission attempt.
    # Those duplicates consume sequence numbers after any intervening insert.
    boundary = before_sequence + receipt.attempts
    history, first = connection.execute(
        "SELECT COUNT(*), MIN(seq) FROM events WHERE seq > ?", (boundary,)
    ).fetchone()
    if first is None or history != history_count - receipt.after:
        return False
    (admissions,) = connection.execute(
        "SELECT COUNT(*) FROM admissions WHERE seq >= ?", (first,)
    ).fetchone()
    last = _admission_sequence(connection)
    skipped = last - first + 1 - admissions
    if skipped < 0:
        return False
    if skipped < receipt.attempts:
        return True
    # The 1.3.x CLI scanned the event file before any raw sources. Each event
    # batch used one transaction, so fit whole batches in chronological gaps.
    remaining = receipt.attempts
    for (gap,) in connection.execute(
        "SELECT gap FROM (SELECT seq, "
        "COALESCE(LEAD(seq) OVER (ORDER BY seq) - seq - 1, ? - seq) AS gap "
        "FROM admissions WHERE seq >= ?) WHERE gap > 0 ORDER BY seq",
        (last, first),
    ):
        if gap >= remaining:
            return False
        remaining -= gap // _LEGACY_IMPORT_BATCH_SIZE * _LEGACY_IMPORT_BATCH_SIZE
    return True


def _previous_import_chain(
    receipts: list[_PreviousImport],
    manifest: list[object],
    history_count: int,
    backup: BackupPort,
    driver: SQLiteDriver,
    connection: sqlite3.Connection,
) -> list[_ImportStep]:
    by_manifest: dict[str, list[_PreviousImport]] = {}
    current_manifest = json.dumps(manifest, sort_keys=True)
    for receipt in receipts:
        if receipt.after <= history_count:
            key = json.dumps(receipt.sources, sort_keys=True)
            by_manifest.setdefault(key, []).append(receipt)

    # Each predecessor is checked against the exact admissions present at that
    # boundary. Different receipts may end at the same manifest and row count.
    queue: deque[tuple[Path | None, list[object], int, _ImportSnapshot | None]] = deque(
        [(None, manifest, history_count, None)]
    )
    visited: set[Path] = set()
    verified: dict[Path, _ImportStep | None] = {}
    successors: dict[Path, list[Path | None]] = {}
    first_imports: list[Path] = []
    backup_error: MaintenanceError | None = None
    divergent: set[Path] = set()

    def verify_receipt(receipt: _PreviousImport) -> _ImportStep | None:
        nonlocal backup_error
        path = receipt.result
        if path not in verified:
            try:
                verified[path] = (
                    receipt,
                    _snapshot_before_import(receipt, backup, driver, connection),
                )
            except _DivergentHistory:
                divergent.add(path)
                verified[path] = None
            except MaintenanceError as error:
                verified[path] = None
                if (
                    backup_error is None
                    and error.code != "migration_legacy_receipt_required"
                ):
                    backup_error = error
        return verified[path]

    # A later import of a different manifest requires its successor receipt,
    # unless the backup positively identifies a discarded database branch.
    lowest_current = min(
        (entry.after for entry in by_manifest.get(current_manifest, ())),
        default=history_count,
    )
    latest_other_manifest = 0
    for entry in sorted(receipts, key=lambda item: item.after, reverse=True):
        if entry.after <= lowest_current:
            break
        if (
            entry.after > history_count
            or json.dumps(entry.sources, sort_keys=True) == current_manifest
        ):
            continue
        verify_receipt(entry)
        if entry.result not in divergent:
            latest_other_manifest = entry.after
            break
    while queue:
        child, sources, count, boundary = queue.popleft()
        source = connection if boundary is None else None
        candidates = by_manifest.get(json.dumps(sources, sort_keys=True), [])
        with ExitStack() as opened:
            for receipt in candidates:
                path = receipt.result
                if (
                    receipt.after > count
                    or (boundary is None and receipt.after < latest_other_manifest)
                    or path == child
                ):
                    continue
                step = verify_receipt(receipt)
                if step is None:
                    continue
                _, snapshot = step
                if receipt.after < count:
                    if boundary is not None and source is None:
                        source = opened.enter_context(
                            _read_import_snapshot(
                                boundary.path, boundary.signature, driver
                            )
                        )
                    if source is None:
                        raise MaintenanceError("migration_legacy_receipt_required")
                    if not _live_tail_proven(
                        source, receipt, snapshot.sequence if snapshot else 0, count
                    ):
                        continue
                successors.setdefault(path, []).append(child)
                if path in visited:
                    continue
                visited.add(path)
                if snapshot is not None and snapshot.manifest is not None:
                    queue.append((path, snapshot.manifest, receipt.before, snapshot))
                else:
                    first_imports.append(path)
    if not first_imports:
        if backup_error is not None:
            raise backup_error
        raise MaintenanceError("migration_legacy_receipt_required")

    return _consistent_import_steps(first_imports, successors, verified, history_count)


def _consistent_import_steps(
    first_imports: list[Path],
    successors: dict[Path, list[Path | None]],
    verified: dict[Path, _ImportStep | None],
    history_count: int,
) -> list[_ImportStep]:
    # Follow the successful paths back to the current journal. An admission
    # cannot be archived on one complete path and live on another.
    live: list[tuple[int, int]] = []
    archived: list[tuple[int, int]] = []
    steps: list[_ImportStep] = []
    pending = deque(first_imports)
    seen = set(first_imports)
    for path in first_imports:
        step = verified[path]
        if step is None:
            raise MaintenanceError("migration_legacy_receipt_required")
        live.append((0, step[0].before))
    while pending:
        path = pending.popleft()
        step = verified[path]
        if step is None:
            raise MaintenanceError("migration_legacy_receipt_required")
        steps.append(step)
        receipt = step[0]
        if receipt.before < receipt.after:
            archived.append((receipt.before, receipt.after))
        for successor in successors[path]:
            next_step = verified[successor] if successor is not None else None
            boundary = next_step[0].before if next_step is not None else history_count
            if receipt.after < boundary:
                live.append((receipt.after, boundary))
            if successor is not None and successor not in seen:
                seen.add(successor)
                pending.append(successor)
    imported = iter(sorted(archived))
    span = next(imported, None)
    for start, end in sorted(live):
        while span is not None and span[1] <= start:
            span = next(imported, None)
        if start < end and span is not None and span[0] < end:
            raise MaintenanceError("migration_legacy_receipt_required")
    return steps


def _failure_code(error: BaseException) -> str:
    if isinstance(error, (MaintenanceError, DatabaseError)):
        return error.code
    if isinstance(error, JournalError):
        return str(error).split(":", 1)[0]
    if isinstance(error, OSError):
        return "migration_io_failed"
    if isinstance(error, sqlite3.Error):
        return "migration_database_error"
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        return "migration_interrupted"
    return "migration_failed"


class JournalMaintenanceService:
    """Migrate journals with explicit backups, validation and durable barriers."""

    def __init__(
        self,
        backup: BackupPort | None = None,
        scan: JournalScanPort | None = None,
        *,
        configuration: ConfigurationProvider | None = None,
        driver: SQLiteDriver | None = None,
        storage_host: StorageMigrationHost | None = None,
    ) -> None:
        """Bind operation ports without reading files or opening databases.

        Args:
            backup: Verified SQLite backup owner; defaults to SQLiteBackupService.
            scan: Legacy scan/quarantine owner; defaults to JournalScanService.
            configuration: Project configuration provider for journal storage.
            driver: SQLite driver for opening the selected journal store.
            storage_host: Admission and offline-safety service for a bound migration.
        """
        self.storage_host = storage_host
        self.configuration = configuration
        self.driver = driver
        self._backup = backup
        self._scan = scan

    def migrate(
        self,
        project_root: Path,
        workplace: Path,
        *,
        apply: bool = False,
        skip_invalid: bool = False,
        evidence_dir: Path | None = None,
    ) -> JsonObject:
        """Keep admitted writers out throughout an explicit operator import."""
        if not apply or self.storage_host is None:
            return self._migrate(
                project_root,
                workplace,
                apply=apply,
                skip_invalid=skip_invalid,
                evidence_dir=evidence_dir,
            )
        host = self.storage_host
        context = host.context
        with host.service._admit(context, None):
            proof = host.service.safety(context)
            if proof.state != "proven":
                raise MaintenanceError("storage_offline_confirmation_required")
            result = self._migrate(
                project_root,
                workplace,
                apply=apply,
                skip_invalid=skip_invalid,
                evidence_dir=evidence_dir,
            )
            if host.service.safety(context) != proof:
                raise MaintenanceError("storage_safety_changed")
            return result

    def _migrate(
        self,
        project_root: Path,
        workplace: Path,
        *,
        apply: bool = False,
        skip_invalid: bool = False,
        evidence_dir: Path | None = None,
    ) -> JsonObject:
        """Plan or explicitly apply an import without changing legacy sources.

        Args:
            project_root: Explicit project containing the existing PF manifest.
            workplace: Explicit root containing shared legacy raw journals.
            apply: Permit database mutations after successful preflight/backups.
            skip_invalid: Explicitly permit skipping quarantined invalid rows.
            evidence_dir: Optional evidence base. Applying creates an exclusive
                operation directory; planning writes only requested scan evidence.

        Returns:
            A JSON report with counts, backups, verification and private evidence
            paths. Invalid input returns blocked unless skipping was explicit.

        Raises:
            MaintenanceError: A safety or verification requirement failed.
            JournalError: An existing journal owner refused an operation.
            OSError: Required I/O or recovery evidence could not be committed.

        An interrupted import retains data and importing barriers for an explicit
        retry. Backups are independent database snapshots, not a global snapshot.
        """
        project, workplace = Path(project_root).absolute(), Path(workplace).absolute()
        _safe_path(project)
        _safe_path(workplace)
        project, workplace = project.resolve(), workplace.resolve()
        from processforge_core.composition import build_configuration_provider

        provider = (
            self.configuration
            if self.configuration is not None
            else build_configuration_provider(
                project_root=project,
                workplace_root=workplace,
            )
        )
        snapshot = provider.snapshot()
        provider = ConfigurationProvider.pinned(snapshot.config, errors=snapshot.errors)
        driver = (
            self.driver
            if self.driver is not None
            else DatabaseFactory.resolve_driver(provider.current().database)
        )
        if self._backup is None or self._scan is None:
            from processforge_core.maintenance.backup import SQLiteBackupService
            from processforge_core.maintenance.journal_scan import JournalScanService

            # Bind default ports to this operation's driver without mutating a
            # reusable service or rereading configuration in downstream ports.
            operation_service = JournalMaintenanceService(
                backup=self._backup
                if self._backup is not None
                else SQLiteBackupService(driver=driver),
                scan=self._scan
                if self._scan is not None
                else JournalScanService(driver=driver),
                configuration=provider,
                driver=driver,
                storage_host=self.storage_host,
            )
            return operation_service.migrate(
                project_root,
                workplace,
                apply=apply,
                skip_invalid=skip_invalid,
                evidence_dir=evidence_dir,
            )
        flow, sources = self._scan.discover(project, workplace)
        _safe_path(flow)
        event_path = flow / "runtime/events/events.sqlite3"
        raw_path = flow / "runtime/agent-events/hooks.sqlite3"
        from ..project_journals import journal_database, unified_layout

        physical = {event_path: event_path, raw_path: raw_path}
        if unified_layout(project):
            if self.storage_host is None:
                raise MaintenanceError("storage_host_required")
            for kind, path in (("events", event_path), ("raw", raw_path)):
                selected = journal_database(self.storage_host, path, kind)
                if selected is None:
                    raise MaintenanceError("storage_target_invalid")
                physical[path] = selected[0].target.path
        for path in physical.values():
            _database_identity(path)
        operation: Path | None = None
        if apply:
            base = (
                Path(evidence_dir).absolute()
                if evidence_dir is not None
                else flow / "runtime/journal-maintenance"
            )
            _safe_path(base)
            operation = base / ("operation-" + uuid4().hex)
            operation.mkdir(parents=True, exist_ok=False)
        report: JsonObject = {
            **_scan_report(),
            "applied": False,
            "status": "planned",
            "migration_state": "not_started",
            "backups": [],
            "evidence": [],
            "evidence_dir": str(operation) if operation else None,
            "backup_consistency": "per_database",
            "imported_counts": {"events": 0, "raw": 0},
            "already_present_counts": {"events": 0, "raw": 0},
        }
        barriers: list[
            tuple[ProcessEventJournal | RawHookJournal, Path, tuple[int, int] | None]
        ] = []
        events, raw = (
            ProcessEventJournal(driver=driver, storage_host=self.storage_host),
            RawHookJournal(driver=driver, storage_host=self.storage_host),
        )
        scan_evidence = operation / "quarantine" if operation else evidence_dir
        preflight_complete = False
        try:
            report.update(
                self._scan.preflight(
                    project,
                    workplace,
                    skip_invalid=skip_invalid,
                    evidence_dir=scan_evidence,
                )
            )
            preflight_complete = True
            report["evidence_dir"] = str(operation) if operation else None
            report["status"] = "blocked" if report["blocked"] else "planned"
            self._counts(report, skip_invalid)
            self._unchanged(project, workplace, flow, sources, report)
            _evidence(operation, "preflight", report)
            if not apply or report["blocked"]:
                _evidence(operation, "result", report)
                return report

            self._check_bound_destinations(events, raw, event_path, raw_path, physical)
            destinations = self._backups(
                physical[event_path], physical[raw_path], operation, report
            )
            _evidence(operation, "backups", report)
            # Backup waits may have allowed a legacy writer to change a source.
            self._unchanged(project, workplace, flow, sources, report)
            self._same_destinations(destinations)
            for owner, path in ((events, event_path), (raw, raw_path)):
                if _database_identity(physical[path]) != destinations[physical[path]]:
                    raise MaintenanceError("migration_destination_changed")
                # Initialization may commit a barrier before context exit fails.
                barriers.append((owner, path, destinations[physical[path]]))
                with owner.connection(
                    path,
                    writable=True,
                    migrating=True,
                    driver=owner.driver,
                    storage_host=owner.storage_host,
                ) as connection:
                    destinations[physical[path]] = _database_identity(physical[path])
                    barriers[-1] = (owner, path, destinations[physical[path]])
                    with transaction(connection):
                        if owner is events:
                            if operation is None:
                                raise MaintenanceError("migration_evidence_required")
                            self._restore_previous_import_order(
                                connection,
                                flow,
                                operation.parent,
                                path,
                                physical[path],
                                driver,
                            )
                        set_metadata(
                            connection,
                            "migration_state",
                            "importing",
                            domain="events" if owner is events else "raw",
                        )
            report["migration_state"] = "importing"
            before = self._statistics(events, raw, event_path, raw_path)
            report["before_counts"] = before
            _evidence(operation, "importing", report)

            imported = _scan_report()
            batch: list[JournalRow] = []
            for row in self._scan.rows(
                sources,
                project,
                imported,
                skip_invalid=skip_invalid,
                quarantine_dir=scan_evidence,
            ):
                batch.append(row)
                if len(batch) >= 500:
                    self._flush(batch, events, raw, event_path, raw_path, report)
            self._flush(batch, events, raw, event_path, raw_path, report)
            self._same_scan(report, imported)
            self._same_destinations(destinations)
            self._unchanged(project, workplace, flow, sources, report)

            replay = _scan_report()
            from itertools import groupby

            rows = self._scan.rows(
                sources,
                project,
                replay,
                skip_invalid=skip_invalid,
                quarantine_dir=scan_evidence,
            )
            # Both journals share one owner gate. Verify one kind at a time
            # while retaining a single bounded replay of the source stream.
            for kind, records in groupby(rows, key=lambda row: row[0]):
                owner, path = (
                    (events, event_path) if kind == "events" else (raw, raw_path)
                )
                with owner.connection(
                    path,
                    migrating=True,
                    driver=owner.driver,
                    storage_host=owner.storage_host,
                ) as connection:
                    for _kind, record, _location in records:
                        if kind == "events":
                            self._verify_event(connection, record)
                        else:
                            self._verify_raw(connection, record, raw_path)
            self._same_scan(report, replay)
            self._same_destinations(destinations)
            after = self._statistics(events, raw, event_path, raw_path)
            for kind in ("events", "raw"):
                if (
                    after[kind] != before[kind] + report["imported_counts"][kind]
                    or after[kind] < report["unique_" + kind]
                ):
                    raise MaintenanceError("migration_count_mismatch")
            self._unchanged(project, workplace, flow, sources, report)
            for owner, path in ((events, event_path), (raw, raw_path)):
                with owner.connection(
                    path,
                    writable=True,
                    migrating=True,
                    driver=owner.driver,
                    storage_host=owner.storage_host,
                ) as connection:
                    with transaction(connection):
                        set_metadata(
                            connection,
                            "legacy_source_manifest",
                            json.dumps(report["sources"], sort_keys=True),
                            domain="events" if owner is events else "raw",
                        )
            report["stored_counts"] = after
            report["verification"] = {
                "integrity": {"events": "ok", "raw": "ok"},
                "source_hashes": "verified",
                "valid_id_counts": {
                    "events": report["unique_events"],
                    "raw": report["unique_raw"],
                },
                "semantic_replay": {
                    "status": "verified",
                    "checked_rows": replay["events_rows"] + replay["raw_rows"],
                    "inserted": 0,
                },
            }
            self._counts(report, skip_invalid)
            _evidence(operation, "verified", report)
            events.finish_migration(event_path)
            raw.finish_migration(raw_path)
            for owner, path in ((events, event_path), (raw, raw_path)):
                with owner.connection(
                    path, driver=owner.driver, storage_host=owner.storage_host
                ) as connection:
                    if (
                        metadata(
                            connection,
                            "migration_state",
                            domain="events" if owner is events else "raw",
                        )
                        != "ready"
                        or metadata(
                            connection,
                            "legacy_imported",
                            domain="events" if owner is events else "raw",
                        )
                        != "1"
                    ):
                        raise MaintenanceError("migration_state_mismatch")
            self._unchanged(project, workplace, flow, sources, report)
            self._same_destinations(destinations)
            report.update(applied=True, status="ready", migration_state="ready")
            _evidence(operation, "result", report)
            return report
        except BaseException as error:
            if scan_evidence is not None and not preflight_complete:
                report["quarantine"] = {
                    "status": "incomplete",
                    "directory": str(scan_evidence),
                    "scan_complete": False,
                }
                report["scan_complete"] = False
            # Cross-database completion is not atomic. Reassert both barriers if
            # a later finish/evidence write fails; never restore or delete data.
            states: JsonObject = {}
            for owner, path, identity in barriers:
                try:
                    current = _database_identity(physical[path])
                    if current is None:
                        states[path.name] = "missing"
                        continue
                    if identity is None or current != identity:
                        raise MaintenanceError("migration_destination_changed")
                    with owner.connection(
                        path,
                        writable=True,
                        migrating=True,
                        driver=owner.driver,
                        storage_host=owner.storage_host,
                    ) as connection:
                        with transaction(connection):
                            set_metadata(
                                connection,
                                "migration_state",
                                "importing",
                                domain="events" if owner is events else "raw",
                            )
                    states[path.name] = "importing"
                except (
                    DatabaseError,
                    MaintenanceError,
                    JournalError,
                    OSError,
                    sqlite3.Error,
                ) as barrier_error:
                    states[path.name] = {
                        "status": "unavailable",
                        "error": _failure_code(barrier_error),
                    }
            report.update(
                applied=False,
                status="failed",
                error=_failure_code(error),
                migration_state="incomplete" if barriers else "not_started",
                recovery={
                    "destination_states": states,
                    "source_mutation_by_service": False,
                    "source_integrity": "unverified_after_failure",
                    "automatic_restore": False,
                    "retry": "explicit_import",
                },
            )
            self._counts(report, skip_invalid)
            _evidence(operation, "failure", report)
            raise

    def _check_bound_destinations(
        self,
        events: ProcessEventJournal,
        raw: RawHookJournal,
        event_path: Path,
        raw_path: Path,
        physical: dict[Path, Path],
    ) -> None:
        if self.storage_host is None:
            return
        from ..project_journals import creation_journal_id
        from .storage_migration import _slot, storage_owner_root

        context = self.storage_host.context
        for owner, path in ((events, event_path), (raw, raw_path)):
            targets = [target for target in context.targets if target.target == path]
            if len(targets) != 1 or targets[0].scope != "project":
                raise MaintenanceError("storage_target_invalid")
            target = targets[0]
            if physical[path] == path:
                expected = creation_journal_id(context, target)
                slot = _slot(storage_owner_root(context, target), target)
                if expected is not None and slot is not None:
                    if slot["store_id"] != expected:
                        raise MaintenanceError("storage_identity_conflict")
                    if slot["state"] == "pending":
                        # The initializer checks this binding when resuming publication.
                        continue
                if slot is None and expected is None:
                    continue
            if physical[path].is_file():
                with owner.connection(
                    path,
                    migrating=True,
                    driver=owner.driver,
                    storage_host=self.storage_host,
                ):
                    pass

    def _restore_previous_import_order(
        self,
        connection: sqlite3.Connection,
        flow: Path,
        evidence_root: Path,
        event_path: Path,
        physical_path: Path,
        driver: SQLiteDriver,
    ) -> None:
        if metadata(connection, LEGACY_ADMISSION_ORDER_CHECKED, domain="events") == "1":
            return
        manifest = legacy_import_manifest(connection)
        if (
            manifest is None
            and metadata(connection, "migration_state", domain="events") == "importing"
            and connection.execute("SELECT 1 FROM events LIMIT 1").fetchone()
            is not None
        ):
            # A 1.3.x batch may already be committed without an origin marker.
            raise MaintenanceError("migration_legacy_receipt_required")
        if manifest is not None and legacy_import_order_pending(connection, manifest):
            if self._backup is None:
                raise AssertionError("A journal import requires the backup service")
            history_count = int(
                metadata(connection, "history_count", domain="events") or 0
            )
            receipts = _previous_import_receipts(
                {flow / "runtime/journal-maintenance", evidence_root},
                {event_path, physical_path},
                history_count,
            )
            chain = _previous_import_chain(
                receipts, manifest, history_count, self._backup, driver, connection
            )
            spans = sorted(
                {
                    (receipt.before, receipt.after)
                    for receipt, _snapshot in chain
                    if receipt.before < receipt.after
                }
            )
            ProcessEventJournal._restore_legacy_admission_times(connection, spans)
            for _receipt, snapshot in chain:
                if snapshot is None:
                    continue
                with _read_import_snapshot(
                    snapshot.path, snapshot.signature, driver
                ) as source:
                    ProcessEventJournal._restore_unrecorded_verification(
                        connection, source
                    )
        set_metadata(connection, LEGACY_ADMISSION_ORDER_CHECKED, "1", domain="events")

    def _backups(
        self,
        event_path: Path,
        raw_path: Path,
        operation: Path | None,
        report: JsonObject,
    ) -> dict[Path, tuple[int, int] | None]:
        if self._backup is None:
            raise AssertionError("A journal import requires the backup service")
        if operation is None:
            raise MaintenanceError("migration_evidence_required")
        (operation / "backups").mkdir()
        identities = {}
        stores = (
            (("project_main", event_path),)
            if event_path == raw_path
            else (("events", event_path), ("raw", raw_path))
        )
        for kind, path in stores:
            identities[path] = _database_identity(path)
            if identities[path] is None:
                report["backups"].append(
                    {"kind": kind, "status": "missing", "database": str(path)}
                )
                continue
            bundle = operation / "backups" / kind
            receipt: JsonObject = {
                "kind": kind,
                "status": "not_verified",
                "database": str(path),
                "bundle": str(bundle),
            }
            report["backups"].append(receipt)
            created = self._backup.create(path, bundle)
            receipt.update(status="created", created=created)
            verified = self._backup.verify(bundle)
            receipt["verification"] = verified
            if (
                created.get("status") not in ("ok", "ready", "verified")
                or verified.get("status") not in ("ok", "ready", "verified")
                or verified.get("integrity_check") != "ok"
                or verified.get("verified") is False
            ):
                raise MaintenanceError("migration_backup_unverified")
            receipt["status"] = "verified"
        return identities

    @staticmethod
    def _same_destinations(identities: dict[Path, tuple[int, int] | None]) -> None:
        if any(
            _database_identity(path) != identity
            for path, identity in identities.items()
        ):
            raise MaintenanceError("migration_destination_changed")

    def _unchanged(
        self,
        project: Path,
        workplace: Path,
        flow: Path,
        sources: list[JournalSource],
        report: JsonObject,
    ) -> None:
        if self._scan is None:
            raise AssertionError("A journal import requires the source scan service")
        actual_flow, actual_sources = self._scan.discover(project, workplace)
        if actual_flow != flow or actual_sources != sources:
            raise MaintenanceError("migration_source_changed")
        observations = report["sources"]
        if [item["path"] for item in observations] != [
            str(path) for _kind, path in sources
        ]:
            raise MaintenanceError("migration_source_changed")
        try:
            for item, (_kind, path) in zip(observations, sources, strict=True):
                before = _signature(path)
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if (
                    before != _signature(path)
                    or before != tuple(item["signature"])
                    or digest != item["sha256"]
                ):
                    raise MaintenanceError("migration_source_changed")
        except FileNotFoundError as error:
            raise MaintenanceError("migration_source_changed") from error

    @staticmethod
    def _same_scan(expected: JsonObject, actual: JsonObject) -> None:
        if (
            any(
                expected[key] != actual[key]
                for key in (
                    "sources",
                    "invalid",
                    "events_rows",
                    "raw_rows",
                    "other_project_raw",
                )
            )
            or actual["blocked"]
        ):
            raise MaintenanceError("migration_source_changed")

    @staticmethod
    def _counts(report: JsonObject, skip_invalid: bool) -> None:
        valid = report["events_rows"] + report["raw_rows"]
        report["counts"] = {
            "read": report.get(
                "read_rows", valid + report["invalid"] + report["other_project_raw"]
            ),
            "valid": valid,
            "imported": sum(report["imported_counts"].values()),
            "already_present": sum(report["already_present_counts"].values()),
            "skipped": (report["invalid"] if skip_invalid else 0)
            + report["other_project_raw"],
            "corrupted": report["invalid"],
        }

    @staticmethod
    def _flush(
        batch: list[JournalRow],
        events: ProcessEventJournal,
        raw: RawHookJournal,
        event_path: Path,
        raw_path: Path,
        report: JsonObject,
    ) -> None:
        for kind, owner, path in (
            ("events", events, event_path),
            ("raw", raw, raw_path),
        ):
            items = [
                (record, location)
                for item_kind, record, location in batch
                if item_kind == kind
            ]
            if not items:
                continue
            inserted = 0
            with owner.connection(
                path,
                writable=True,
                migrating=True,
                driver=owner.driver,
                storage_host=owner.storage_host,
            ) as connection:
                with transaction(connection):
                    for record, location in items:
                        if kind == "events":
                            inserted += events._append(
                                connection,
                                record,
                                lambda item: item.get("event_id") or item["id"],
                                True,
                                True,
                            )
                        else:
                            exists = connection.execute(
                                "SELECT 1 FROM raw_events WHERE raw_event_id = ?",
                                (record["raw_event_id"],),
                            ).fetchone()
                            # The existing journal owner has an untyped batch admission.
                            result = raw._accept(
                                connection,
                                path,
                                record,
                                retain_raw=True,
                                legacy_location=location,
                            )
                            if not result["accepted"]:
                                raise JournalError("migration_existing_raw_conflict")
                            inserted += exists is None
            report["imported_counts"][kind] += inserted
            report["already_present_counts"][kind] += len(items) - inserted
        batch.clear()

    @staticmethod
    def _verify_event(connection: sqlite3.Connection, record: JsonObject) -> None:
        identifier = record.get("event_id") or record["id"]
        row = connection.execute(
            "SELECT a.payload_hash, e.record FROM admissions a "
            "JOIN events e ON e.seq = a.seq AND e.event_id = a.event_id "
            "WHERE a.event_id = ?",
            (identifier,),
        ).fetchone()
        encoded = _encoded(record)
        if (
            row is None
            or row["payload_hash"]
            != hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            or _encoded(json.loads(row["record"])) != encoded
        ):
            raise MaintenanceError("migration_record_mismatch")

    @staticmethod
    def _verify_raw(
        connection: sqlite3.Connection, record: JsonObject, path: Path
    ) -> None:
        from pf_runtime.raw_ingress_kernel import raw_payload_hash

        row = connection.execute(
            "SELECT r.raw_payload_hash, h.record FROM receipts r "
            "JOIN raw_events h ON h.raw_event_id = r.raw_event_id "
            "WHERE r.raw_event_id = ?",
            (record["raw_event_id"],),
        ).fetchone()
        if row is None or row["raw_payload_hash"] != record["raw_payload_hash"]:
            raise MaintenanceError("migration_record_mismatch")
        from ..project_journals import read_payload

        stored = json.loads(read_payload(path, row["record"]))
        # Dedup is based on ID/payload, not received_at or other observation data.
        if (
            not isinstance(stored, dict)
            or stored.get("raw_event_id") != record["raw_event_id"]
            or stored.get("raw_payload_hash") != record["raw_payload_hash"]
            or not isinstance(stored.get("raw_payload"), dict)
            or raw_payload_hash(stored["raw_payload"]) != record["raw_payload_hash"]
        ):
            raise MaintenanceError("migration_record_mismatch")

    @staticmethod
    def _statistics(
        events: ProcessEventJournal,
        raw: RawHookJournal,
        event_path: Path,
        raw_path: Path,
    ) -> dict[str, int]:
        counts = {}
        for kind, owner, path, query in (
            (
                "events",
                events,
                event_path,
                "SELECT COUNT(*), COUNT(DISTINCT event_id) FROM events",
            ),
            (
                "raw",
                raw,
                raw_path,
                "SELECT COUNT(*), COUNT(DISTINCT raw_event_id) FROM raw_events",
            ),
        ):
            with owner.connection(
                path,
                migrating=True,
                driver=owner.driver,
                storage_host=owner.storage_host,
            ) as connection:
                integrity = [
                    row[0] for row in connection.execute("PRAGMA integrity_check")
                ]
                if integrity != ["ok"]:
                    raise MaintenanceError("migration_integrity_failed")
                count, unique = connection.execute(query).fetchone()
                if (
                    count != unique
                    or int(metadata(connection, "history_count", domain=kind) or 0)
                    != count
                ):
                    raise MaintenanceError("migration_count_mismatch")
                if metadata(connection, "migration_state", domain=kind) != "importing":
                    raise MaintenanceError("migration_state_mismatch")
                counts[kind] = count
        return counts
