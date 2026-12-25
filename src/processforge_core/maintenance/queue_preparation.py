"""Prepare the first recheck binding in a frozen, published Host registry."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import UUID

from ..database import Database, SchemaDefinition
from ..database.schema import STORE_ENVELOPE_DDL, _status
from ..history.store import SCHEMA as HISTORY_SCHEMA
from ..history.store import History, encode
from ..runtime.due_queue import DUE_OWNER, DUE_SCHEMA
from ..runtime.state_contracts import Cursor, Source
from ..runtime.workplace_state import SCHEMA, WorkplaceState, workplace_connection
from .contracts import JsonObject, MaintenanceError, MigrationSafety
from .execution_migration import _hash
from .import_checks import independent_roots, proven_safety
from .workplace_cutover import (
    bind_owner,
    require_prior_commit,
    stored_receipt,
    write_receipt,
)
from .workplace_inventory import (
    Archive,
    cold_registry,
    offline_admission,
    published_origin,
    require_offline,
)

_SCHEMAS = (SCHEMA, DUE_SCHEMA)


@dataclass(frozen=True)
class QueuePermit:
    """Independent host approval of both roots, the binding and the freeze.

    Keep all clients stopped through return. The host checks the complete
    backup and retains the attempt identity independently of the database.
    """

    workplace: Path
    backup: Path
    source: Source
    safety: MigrationSafety


@dataclass(frozen=True)
class QueuePlan:
    """Identify the approved cold input without exposing paths or documents."""

    source: Source
    checkpoint: str

    def receipt(self) -> JsonObject:
        """Use the same binding record as the other Workplace owners."""
        return {**asdict(self.source), "checkpoint": self.checkpoint, "position": 0}


def _plan(permit: QueuePermit, archive: Archive) -> QueuePlan:
    """Hash the original copy and required definitions, stable after installation."""
    digest = _hash(
        [
            asdict(permit.source),
            permit.safety.generation,
            os.path.normcase(str(permit.workplace)),
            os.path.normcase(str(permit.backup)),
            archive,
            [schema.checksum for schema in _SCHEMAS],
        ]
    )
    return QueuePlan(permit.source, digest)


def _schemas(
    con: sqlite3.Connection, database: Database
) -> tuple[SchemaDefinition, ...]:
    """Check physical definitions as well as versions before trusting a binding."""
    missing = _status(con, database.target.identity, _SCHEMAS).missing(_SCHEMAS)
    expected = {*STORE_ENVELOPE_DDL, *HISTORY_SCHEMA.statements}
    for schema in _SCHEMAS:
        if schema not in missing:
            expected.update(schema.statements)
    objects = con.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND "
        "(lower(tbl_name) IN ('pf_store_meta','pf_schema_versions') "
        "OR lower(tbl_name) GLOB 'history_*' "
        "OR lower(tbl_name) GLOB 'runtime_state_*' "
        "OR lower(tbl_name) GLOB 'runtime_recheck*' "
        "OR lower(name) GLOB 'runtime_recheck*')"
    )
    if {row[0] for row in objects} != expected:
        raise MaintenanceError("queue_preparation_schema_invalid")
    return missing


def _unbound(
    con: sqlite3.Connection, database: Database
) -> tuple[SchemaDefinition, ...]:
    """Never adopt an existing queue, even when it appears idle."""
    missing = _schemas(con, database)
    if DUE_SCHEMA not in missing or stored_receipt(con, DUE_OWNER) is not None:
        raise MaintenanceError("queue_preparation_conflict")
    if (
        SCHEMA not in missing
        and con.execute(
            "SELECT 1 FROM runtime_state_sources WHERE owner=?", (DUE_OWNER,)
        ).fetchone()
    ):
        raise MaintenanceError("queue_preparation_conflict")
    return missing


def _confirm(con: sqlite3.Connection, database: Database, plan: QueuePlan) -> None:
    """An empty queue may have issued and retired its last reservation."""
    if (
        _schemas(con, database)
        or stored_receipt(con, DUE_OWNER) != encode(plan.receipt())
        or con.execute("SELECT 1 FROM runtime_rechecks LIMIT 1").fetchone()
        or con.execute("SELECT 1 FROM runtime_recheck_cursor LIMIT 1").fetchone()
        or con.execute(
            "SELECT generation,position FROM runtime_state_sources WHERE owner=?",
            (DUE_OWNER,),
        ).fetchone()
        != (plan.source.generation, 0)
        or not WorkplaceState.bind(con, plan.source).matches_initial_rows(0)
    ):
        raise MaintenanceError("queue_preparation_conflict")


@dataclass(frozen=True)
class QueuePreparation:
    """Bind empty storage explicitly. This never starts a scheduler or imports jobs."""

    verify: Callable[[], QueuePermit] = field(repr=False)

    def plan(self) -> QueuePlan:
        """Check first preparation or an unused committed binding without writing."""
        return self._run(None)

    def apply(self, plan: QueuePlan) -> Cursor:
        """Commit once or confirm the identical unused binding after response loss."""
        if type(plan) is not QueuePlan:
            raise MaintenanceError("queue_preparation_plan_changed")
        return Cursor(self._run(plan).source, 0)

    def _permit(self) -> QueuePermit:
        """Resolve authorization outside SQL and before touching either path."""
        try:
            permit = self.verify()
        except Exception:
            raise MaintenanceError("queue_preparation_not_admitted") from None
        if (
            type(permit) is not QueuePermit
            or type(permit.source) is not Source
            or permit.source.owner != DUE_OWNER
            or permit.source.generation > 2**63 - 1
            or type(permit.safety) is not MigrationSafety
            or not proven_safety(permit.safety)
        ):
            raise MaintenanceError("queue_preparation_not_admitted")
        independent_roots(permit.workplace, permit.backup)
        return permit

    def _run(self, requested: QueuePlan | None) -> QueuePlan:
        """Hold the Workplace gate through verification and any commit."""
        permit = self._permit()
        root, backup, source = permit.workplace, permit.backup, permit.source
        with offline_admission(root):
            require_offline(backup)
            current = cold_registry(root, rollback=True)
            archive = cold_registry(backup, rollback=True)
            if current[:-1] != archive[:-1]:
                raise MaintenanceError("workplace_import_backup_mismatch")
            plan = _plan(permit, archive)
            if requested is not None and requested != plan:
                raise MaintenanceError("queue_preparation_plan_changed")
            origin = published_origin(root)
            database = History(root, "workplace").database()
            if database is None or origin.store_id != UUID(source.database_uuid).hex:
                raise MaintenanceError("workplace_import_target_invalid")

            # Only a byte-identical cold input may receive the first write.
            # A different database must already contain the exact receipt.
            fresh = current == archive
            write = fresh and requested is not None
            with workplace_connection(database, source, write=write) as con:
                if con.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                    raise MaintenanceError("workplace_import_source_invalid")
                for presence in (True, False):
                    require_prior_commit(
                        con, root, backup, source.database_uuid, presence=presence
                    )
                if fresh:
                    missing = _unbound(con, database)
                    if not write:
                        return plan
                    bind_owner(con, source, missing)
                    write_receipt(con, DUE_OWNER, plan.receipt())
                _confirm(con, database, plan)
            return plan
