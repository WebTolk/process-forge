"""Local SQLite storage with explicit transactions and migration readiness."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from .maintenance.contracts import StoreTarget
    from .maintenance.storage_migration import StorageMigrationHost


from .database import DatabaseFactory, SQLiteDriver


class JournalError(RuntimeError):
    """A private journal could not be used safely."""


class JournalMissing(FileNotFoundError):
    """The selected standalone journal has not been created yet."""


class JournalMigrationRequired(JournalError):
    """The legacy journal needs an explicit, completed import."""


LEGACY_ADMISSION_ORDER_CHECKED = "legacy_admission_time.receipts_checked"


def quote_identifier(value: str) -> str:
    """Quote one SQLite identifier using the SQL escape for embedded quotes."""
    return '"' + value.replace('"', '""') + '"'


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit an immediate transaction or roll it back with diagnostic context."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
        connection.execute("COMMIT")
    except BaseException as primary:
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except BaseException as rollback_error:
            try:
                BaseException.add_note(
                    primary,
                    f"journal_rollback_failed: {type(rollback_error).__name__}; "
                    "transaction_outcome_unknown",
                )
            except BaseException:
                pass
        raise


def metadata(
    connection: sqlite3.Connection, key: str, *, domain: str | None = None
) -> str | None:
    """Read a scoped metadata value from the selected SQLite store."""
    if domain is not None:
        from .project_journals import metadata_key

        key = metadata_key(connection, domain, key)
    row = connection.execute(
        "SELECT value FROM journal_metadata WHERE key = ?", (key,)
    ).fetchone()
    return str(row[0]) if row is not None else None


def set_metadata(
    connection: sqlite3.Connection, key: str, value: str, *, domain: str | None = None
) -> None:
    """Persist a metadata value in the selected database domain."""
    if domain is not None:
        from .project_journals import metadata_key

        key = metadata_key(connection, domain, key)
    connection.execute(
        "INSERT INTO journal_metadata(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def legacy_import_manifest(connection: sqlite3.Connection) -> list[object] | None:
    """Load the verified manifest used to interpret legacy imports."""
    from .maintenance.contracts import MaintenanceError

    encoded = metadata(connection, "legacy_source_manifest", domain="events")
    if encoded is None:
        return None
    try:
        sources = json.loads(encoded)
    except ValueError as error:
        raise MaintenanceError("migration_source_manifest_invalid") from error
    if not isinstance(sources, list):
        raise MaintenanceError("migration_source_manifest_invalid")
    return sources


def legacy_import_order_pending(
    connection: sqlite3.Connection, sources: list[object] | None
) -> bool:
    """Check whether legacy import order still requires migration."""
    return (
        sources is not None
        and metadata(connection, LEGACY_ADMISSION_ORDER_CHECKED, domain="events") != "1"
        and int(metadata(connection, "history_count", domain="events") or 0) > 0
    )


def legacy_events_pending(
    path: Path,
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Check the origin of imported admissions and the retained event file."""
    sources = None
    if (
        connection is not None
        and metadata(connection, "legacy_imported", domain="events") == "1"
    ):
        sources = legacy_import_manifest(connection)
        if legacy_import_order_pending(connection, sources):
            return True
    try:
        path.lstat()
    except FileNotFoundError:
        return False

    from .maintenance.journal_scan import _signature, _snapshot

    signature = _signature(path)
    if not signature[2]:
        return False
    if sources is None:
        return True
    absolute_path = Path(os.path.abspath(path))
    for source in sources:
        if (
            isinstance(source, dict)
            and isinstance(source.get("path"), str)
            and Path(source["path"]) == absolute_path
            and source.get("signature") == list(signature)
        ):
            snapshot = _snapshot(path)
            return (
                source.get("signature") != snapshot["signature"]
                or source.get("sha256") != snapshot["sha256"]
            )
    return True


def _enable_wal(connection: sqlite3.Connection) -> None:
    """Retry only WAL activation; SQLite can bypass its busy handler here."""
    with closing(connection.execute("PRAGMA journal_mode")) as cursor:
        if cursor.fetchone()[0].lower() == "wal":
            return
    with closing(connection.execute("PRAGMA busy_timeout")) as cursor:
        timeout = int(cursor.fetchone()[0])
    deadline = time.monotonic() + timeout / 1000
    remaining = timeout / 1000
    failure: BaseException | None = None
    try:
        while True:
            with closing(
                connection.execute(f"PRAGMA busy_timeout = {int(remaining * 1000)}")
            ):
                pass
            try:
                # Closing even a failed statement releases its promotion locks.
                with closing(connection.cursor()) as cursor:
                    mode = cursor.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise JournalError("journal_wal_unavailable")
                return
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.005, remaining))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            with closing(connection.execute(f"PRAGMA busy_timeout = {timeout}")):
                pass
        except sqlite3.Error as restore_error:
            if failure is None:
                raise
            failure.add_note(f"journal_busy_timeout_restore_failed: {restore_error}")


@contextmanager
def _database(
    path: Path,
    *,
    application_id: int,
    schema: tuple[str, ...],
    writable: bool = False,
    migrating: bool = False,
    legacy_path: Path | None = None,
    driver: SQLiteDriver | None = None,
    identity: tuple[StoreTarget, str] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Always close the operation-local connection in its calling thread.

    WAL and FULL commits retain durable acceptance. Read-only operations do
    not create a missing file or initialize its schema.
    """
    path = Path(path)
    if path.is_symlink():
        raise JournalError("journal_unsafe_path")
    if not path.is_file():
        if (
            legacy_path is not None
            and (not writable or not migrating)
            and legacy_events_pending(legacy_path)
        ):
            raise JournalMigrationRequired(
                "journal_migration_required: run tools/migrate-hook-journals.py"
            )
        if not writable:
            raise JournalMissing(path.name)
        path.parent.mkdir(parents=True, exist_ok=True)
    target = str(path) if writable else path.resolve().as_uri() + "?mode=ro"
    try:
        connection = (
            driver if driver is not None else DatabaseFactory.resolve_driver()
        )._connect(target, timeout=10.0, isolation_level=None, uri=not writable)
    except sqlite3.Error as exc:
        raise JournalError("journal_database_error: " + str(exc)) from exc
    connection.row_factory = sqlite3.Row
    primary: BaseException | None = None
    try:
        connection.execute("PRAGMA busy_timeout = 10000")
        actual_id = connection.execute("PRAGMA application_id").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        # These reads can straddle another initializer's commit. Either zero
        # requires the existing serialized recheck; only both zero below
        # authorize initialization of an empty store.
        if writable and (version == 0 or actual_id == 0):
            with transaction(connection):
                actual_id = connection.execute("PRAGMA application_id").fetchone()[0]
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if actual_id == 0 and version == 0:
                    if connection.execute(
                        "SELECT 1 FROM sqlite_master LIMIT 1"
                    ).fetchone():
                        raise JournalError("journal_schema_unrecognized")
                    connection.execute(
                        "CREATE TABLE journal_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                    )
                    for statement in schema:
                        connection.execute(statement)
                    set_metadata(connection, "history_count", "0")
                    set_metadata(
                        connection,
                        "migration_state",
                        "importing" if migrating else "ready",
                    )
                    connection.execute(f"PRAGMA application_id = {int(application_id)}")
                    connection.execute("PRAGMA user_version = 1")
                    if identity is not None:
                        from .maintenance.storage_migration import add_store_identity

                        add_store_identity(connection, *identity)
                    actual_id, version = application_id, 1
        if (
            identity is None
            and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='pf_store_meta'"
            ).fetchone()
        ):
            raise JournalError("storage_host_required")
        if actual_id != application_id or version != 1:
            raise JournalError("journal_schema_unsupported")
        if not migrating:
            if metadata(connection, "migration_state") != "ready":
                raise JournalMigrationRequired("journal_migration_incomplete")
            if legacy_path is not None and legacy_events_pending(
                legacy_path, connection
            ):
                raise JournalMigrationRequired(
                    "journal_migration_required: run tools/migrate-hook-journals.py"
                )
        if writable:
            _enable_wal(connection)
            connection.execute("PRAGMA synchronous = FULL")
        yield connection
    except sqlite3.Error as exc:
        primary = JournalError("journal_database_error: " + str(exc))
        raise primary from exc
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            connection.close()
        except (sqlite3.Error, OSError) as cleanup:
            if primary is None:
                from .database.errors import DatabaseError
                from .database.sqlite import _failure

                if isinstance(cleanup, sqlite3.Error):
                    raise _failure(cleanup, None) from cleanup
                raise DatabaseError("database_io_failed") from cleanup
            primary.add_note(f"journal_close_failed: {type(cleanup).__name__}")


@contextmanager
def adapter_identity_access(
    path: Path,
    storage_host: StorageMigrationHost | None,
    *,
    writable: bool = False,
    migrating: bool = False,
    building_search_index: bool = False,
) -> Iterator[tuple[StoreTarget, str] | None]:
    """Use the actual host-selected target and W4 gate; never discover an owner."""
    if storage_host is None:
        from .project.configuration_inputs import operation_storage_host

        storage_host = operation_storage_host(path, writable=writable)
    if storage_host is None:
        yield None
        return
    from .maintenance.contracts import MaintenanceError
    from .maintenance.storage_migration import (
        StorageMigrationHost,
        storage_identity_access,
    )

    try:
        selected_context = storage_host.context
    except MaintenanceError as error:
        if writable or error.code != "project_identity_required":
            raise
        from .project.configuration_inputs import verify_operation_legacy_read

        verify_operation_legacy_read(storage_host)
        # Missing stable identity prevents adoption, while the original
        # adapter still refuses any already-adopted envelope without its host.
        yield None
        return
    # Each adapter uses one immutable selection. A later adapter must ask the
    # automatic host again, since the previous operation may establish an owner.
    storage_host = StorageMigrationHost(
        selected_context, storage_host.service, _automatic=storage_host.automatic
    )
    targets = [target for target in selected_context.targets if target.target == path]
    if not targets and any(
        selected == path for _kind, selected in storage_host.context.unqualified_targets
    ):
        if writable:
            raise MaintenanceError("owner_identity_required")
        from .maintenance.storage_migration import _descriptor

        # Qualified layout and no metadata/pending pin are required even when
        # the old workplace has no stable owner ID. No owner is fabricated.
        storage_host.service._unqualified(
            storage_host.context, _descriptor(verify_transforms=False)
        )
        yield None
        return
    if len(targets) != 1 or targets[0].kind == "main":
        raise MaintenanceError("storage_target_invalid")
    target = targets[0]
    if migrating:
        # Explicit import may read its own importing barrier, but never ignores
        # a pending identity binding or a different owner/store.
        from .project_journals import creation_journal_id

        with storage_host.service._admit(selected_context, None):
            if storage_host.service.safety(selected_context).state != "proven":
                raise MaintenanceError("storage_offline_confirmation_required")
            expected = (
                creation_journal_id(selected_context, target)
                if target.scope == "project" and target.kind in {"events", "raw"}
                else None
            )
            if writable and target.kind in {"events", "raw"}:
                from .maintenance.fresh_project import (
                    ordinary_identity_access,
                    owns_target,
                )

                if owns_target(storage_host, target):
                    from .maintenance.storage_migration import _slot, storage_owner_root

                    identity_root = storage_owner_root(selected_context, target)
                    slot = _slot(identity_root, target)
                    if not path.exists() or (
                        slot is not None and slot["state"] == "pending"
                    ):
                        with ordinary_identity_access(storage_host, target) as identity:
                            yield identity
                        return
            with storage_identity_access(
                selected_context,
                target,
                registry_lock=storage_host.service.registry_lock,
                driver=storage_host.service.driver,
                allow_importing=True,
            ) as store_id:
                if expected is not None and store_id != expected:
                    raise MaintenanceError("storage_identity_conflict")
                yield None if store_id is None else (target, store_id)
        return
    if writable and building_search_index and target.scope == "workplace":
        from .maintenance.fresh_workplace import initialize_workplace_search

        initialize_workplace_search(storage_host, target)
    if writable:
        from .maintenance.fresh_project import ordinary_identity_access, owns_target

        if owns_target(storage_host, target):
            with ordinary_identity_access(storage_host, target) as identity:
                yield identity
            return
    if writable and path.exists() and storage_host.automatic:
        # Run adoption/recovery before any target gate or domain SQL session.
        from dataclasses import replace

        context = replace(storage_host.context, targets=(target,))
        report = storage_host.service.ensure_ready(context, trigger="first_write")
        if report.get("blocked"):
            raise MaintenanceError(
                str(
                    (report.get("error") or {}).get("code")
                    or "storage_activity_unknown"
                )
            )
    if writable and not path.exists():
        with storage_host.service.new_store_identity(
            storage_host.context, target
        ) as store_id:
            if store_id is None:
                raise MaintenanceError("storage_migration_required")
            yield target, store_id
    else:
        root = (
            storage_host.context.workplace_root
            if target.scope == "workplace"
            else storage_host.context.project_root / ".pf"
            if storage_host.context.project_root is not None
            else None
        )
        if (
            not writable
            and root is not None
            and not (root / "runtime/.storage-identity.lock.guard").exists()
        ):
            # An unadopted read must not create the identity guard. The domain
            # adapter still rejects unexpected metadata; migration always
            # creates the permanent guard before publishing pending state.
            from .maintenance.storage_migration import (
                _descriptor,
                _inspect_target,
                _slot,
            )

            slot = _slot(root, target)
            if slot is not None:
                if slot["state"] != "ready":
                    raise MaintenanceError("storage_resume_required")
                facts = _inspect_target(
                    target,
                    _descriptor(verify_transforms=False),
                    storage_host.service.driver,
                )
                if facts.get("store_id") != slot["store_id"]:
                    raise MaintenanceError("storage_identity_conflict")
            yield None if slot is None else (target, str(slot["store_id"]))
            return
        with storage_identity_access(
            storage_host.context,
            target,
            registry_lock=storage_host.service.registry_lock,
            driver=storage_host.service.driver,
        ) as store_id:
            if writable and store_id is None:
                raise MaintenanceError("storage_migration_required")
            yield None if store_id is None else (target, store_id)


@dataclass
class JournalSelection:
    """Capture the store selected for one journal connection."""

    store_id: str | None = None


def _unbound_file_id(path: Path) -> str | None:
    """Identify a standalone journal without an enrolled store UUID."""
    try:
        info = path.stat()
    except OSError:
        return None
    return f"file:{info.st_dev}:{info.st_ino}" if info.st_ino else None


@contextmanager
def database(
    path: Path,
    *,
    application_id: int,
    schema: tuple[str, ...],
    writable: bool = False,
    migrating: bool = False,
    legacy_path: Path | None = None,
    driver: SQLiteDriver | None = None,
    storage_host: StorageMigrationHost | None = None,
    selection: JournalSelection | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open the host-selected project namespace or an explicit legacy journal."""
    from .maintenance.contracts import MaintenanceError
    from .project.configuration_inputs import operation_storage_host
    from .project_journals import journal_database, open_journal, unified_layout

    path = Path(path)
    if selection is not None:
        selection.store_id = None
    host = storage_host or operation_storage_host(path, writable=writable)
    if host is not None:
        kind = "events" if legacy_path is not None else "raw"
        try:
            context = host.context
        except MaintenanceError as error:
            if writable or error.code != "project_identity_required":
                raise
            context = None
        if (
            context is not None
            and kind == "raw"
            and context.workplace_root is not None
            and path == context.workplace_root / "runtime/agent-events/hooks.sqlite3"
        ):
            from .history.store import History
            from .history.workplace import initialize_raw

            selected = next(
                (
                    t
                    for t in context.targets
                    if t.target == path and t.scope == "workplace" and t.kind == "raw"
                ),
                None,
            )
            if selected is None:
                raise MaintenanceError("storage_enrollment_conflict")
            if migrating and host.service.safety(context).state != "proven":
                raise MaintenanceError("storage_offline_confirmation_required")
            owner = History(
                context.workplace_root,
                "workplace",
                driver=driver or host.service.driver,
            )
            with owner.connection(
                write=writable, caller_transaction=True
            ) as workplace_connection:
                if workplace_connection is not None:
                    if writable:
                        initialize_raw(workplace_connection, owner)
                    identity = workplace_connection.execute(
                        "SELECT owner_id FROM workplace_journal_domains WHERE kind='raw'"
                    ).fetchone()
                    if identity is None or identity[0] != selected.owner_id:
                        raise MaintenanceError("storage_identity_conflict")
                    workplace_connection.row_factory = sqlite3.Row
                    yield workplace_connection
                    return
        try:
            main = (
                journal_database(host, path, kind, context=context)
                if context is not None
                else None
            )
        except MaintenanceError as error:
            if writable or error.code != "project_identity_required":
                raise
            main = None
        if main is not None:
            db, store_id = main
            context = context if migrating else None
            with (
                host.service._admit(context, None)
                if context is not None
                else nullcontext()
            ):
                if (
                    context is not None
                    and host.service.safety(context).state != "proven"
                ):
                    raise MaintenanceError("storage_offline_confirmation_required")
                with open_journal(
                    db,
                    writable=writable,
                    expected=(kind, store_id),
                    migrating=migrating,
                    legacy_path=legacy_path,
                ) as connection:
                    if selection is not None:
                        selection.store_id = store_id
                    yield connection
            return
    if host is None and not path.is_file():
        # A logical alias is never permission to recreate an old physical journal.
        if len(path.parents) >= 3 and path.parent.parent.name == "runtime":
            flow = path.parents[2]
            if (flow / "runtime/pf-runtime-host/registry-identity").exists() and (
                flow / "workplace.yaml"
            ).is_file():
                raise JournalError("storage_host_required")
            if (flow / "data/execution-storage.json").is_file() and unified_layout(
                flow.parent
            ):
                raise JournalError("storage_host_required")

    with adapter_identity_access(
        Path(path), storage_host, writable=writable, migrating=migrating
    ) as identity:
        # A legacy path can be replaced while SQLite is opening it. Only
        # accept the file identity if it agrees on both sides of the open.
        unbound = None
        if selection is not None and identity is None:
            unbound = _unbound_file_id(path)
        with _database(
            path,
            application_id=application_id,
            schema=schema,
            writable=writable,
            migrating=migrating,
            legacy_path=legacy_path,
            driver=driver,
            identity=identity,
        ) as connection:
            if selection is not None:
                if identity is not None:
                    selection.store_id = identity[1]
                elif unbound is not None and unbound == _unbound_file_id(path):
                    selection.store_id = unbound
            yield connection
