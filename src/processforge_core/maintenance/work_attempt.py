"""Persist the host's decision independently of the restored project catalog."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ..database import (
    STORE_ENVELOPE_DDL,
    Database,
    DatabaseError,
    SchemaDefinition,
    SqlSession,
    SqlStatement,
)
from .contracts import MaintenanceError
from .execution_migration import _hash
from .import_checks import independent_roots, isolated_file
from .work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportPlan,
    WorkImportReceipt,
)

_DDL = (
    "CREATE TABLE host_work_attempts("
    "project_id TEXT PRIMARY KEY NOT NULL,attempt_id TEXT NOT NULL UNIQUE,"
    "store_id TEXT NOT NULL UNIQUE,generation INTEGER NOT NULL,"
    "descriptor TEXT NOT NULL,manifest TEXT NOT NULL,"
    "entities INTEGER NOT NULL,members INTEGER NOT NULL,verification_hash TEXT)",
)
_NAMESPACE = "host_work_attempts"
WORK_ATTEMPT_SCHEMA = SchemaDefinition(
    _NAMESPACE,
    1,
    _DDL,
    _hash({"namespace": _NAMESPACE, "version": 1, "statements": _DDL}),
)


def _schema(sql: SqlSession) -> None:
    schema = WORK_ATTEMPT_SCHEMA
    lookup = SqlStatement(
        "SELECT namespace,version,checksum FROM pf_schema_versions "
        "WHERE namespace IN (?,CAST(? AS BLOB)) LIMIT 2",
        (_NAMESPACE, _NAMESPACE),
    )
    with sql.stream(lookup) as rows:
        versions = tuple(rows)
    objects = SqlStatement(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND "
        "lower(tbl_name) IN (?, 'pf_store_meta', 'pf_schema_versions') ORDER BY sql",
        (_NAMESPACE,),
    )
    with sql.stream(objects) as rows:
        physical = tuple(row[0] for row in rows)
    if (
        physical != tuple(sorted((*STORE_ENVELOPE_DDL, *_DDL)))
        or len(versions) != 1
        or type(versions[0]["version"]) is not int
        or versions[0].values != (schema.namespace, schema.version, schema.checksum)
    ):
        raise MaintenanceError("work_attempt_schema_unsupported")


@dataclass(frozen=True)
class WorkImportAttempt:
    """One offline rehearsal per project on a pinned, independently retained host.

    The host supplies a fresh ID for start, keeps all writers excluded across
    both commits, and retains the Workplace database through project recovery.
    Losing the host's own history requires external reconciliation.
    """

    host: Database
    verify: Callable[[], WorkImportPermit] = field(repr=False)
    attempt_id: str

    def _permit(self) -> WorkImportPermit:
        permit = self.verify()
        target = self.host.target
        identity = target.identity
        if (
            type(self.attempt_id) is not str
            or not re.fullmatch(r"[0-9a-f]{32}", self.attempt_id)
            or identity.scope != "workplace"
            or identity.store_id in (None, permit.binding.store_id)
        ):
            raise MaintenanceError("work_attempt_invalid")
        independent_roots(
            permit.project, permit.backup, permit.restore, target.path.parent
        )
        if isolated_file(target.path) is None:
            raise MaintenanceError("work_attempt_store_missing")
        for suffix in ("-wal", "-shm", "-journal"):
            isolated_file(target.path.with_name(target.path.name + suffix))
        return permit

    def start(self, plan: WorkImportPlan) -> WorkImportReceipt:
        """Reserve a clean target before its first write. Never adopt an old seal."""
        project = ProjectWorkImport(self._permit)
        if project.inspect(plan) is not None:
            raise MaintenanceError("work_attempt_target_used")
        self._record(plan, None)
        receipt = project.apply(plan)
        if project.inspect(plan) != receipt:
            raise MaintenanceError("work_attempt_unconfirmed")
        self._record(plan, receipt)
        return receipt

    def recover(self, plan: WorkImportPlan) -> WorkImportReceipt:
        """Confirm the same operation after a lost reply, without writing the project."""
        receipt = ProjectWorkImport(self._permit).inspect(plan)
        if receipt is None:
            raise MaintenanceError("work_attempt_unconfirmed")
        self._record(plan, receipt)
        return receipt

    def _record(self, plan: WorkImportPlan, receipt: WorkImportReceipt | None) -> None:
        binding = plan.binding
        key = (binding.project_id, self.attempt_id, binding.store_id)
        expected = (
            *key,
            binding.generation,
            plan.descriptor,
            plan.manifest,
            plan.entities,
            plan.members,
        )
        try:
            with self.host.transaction() as sql:
                _schema(sql)
                # SQLite UNIQUE distinguishes TEXT from the same bytes in a BLOB.
                # Either form blocks registration. Only one exact row can confirm.
                lookup = SqlStatement(
                    "SELECT * FROM host_work_attempts "
                    "WHERE project_id IN (?,CAST(? AS BLOB)) "
                    "OR attempt_id IN (?,CAST(? AS BLOB)) "
                    "OR store_id IN (?,CAST(? AS BLOB)) LIMIT 2",
                    tuple(value for value in key for _ in range(2)),
                )
                with sql.stream(lookup) as matches:
                    row = next(matches, None)
                    if next(matches, None) is not None:
                        raise MaintenanceError("work_attempt_conflict")
                if receipt is None:
                    if row is not None:
                        raise MaintenanceError("work_attempt_conflict")
                    sql.execute(
                        SqlStatement(
                            "INSERT INTO host_work_attempts VALUES(?,?,?,?,?,?,?,?,NULL)",
                            expected,
                        )
                    )
                    return
                # A REAL counter can compare equal to an integer in Python.
                if (
                    row is None
                    or type(row["generation"]) is not int
                    or type(row["entities"]) is not int
                    or type(row["members"]) is not int
                    or row.values[:-1] != expected
                ):
                    raise MaintenanceError("work_attempt_conflict")
                saved = row["verification_hash"]
                if saved is None:
                    sql.execute(
                        SqlStatement(
                            "UPDATE host_work_attempts SET verification_hash=? "
                            "WHERE attempt_id=?",
                            (receipt.verification_hash, self.attempt_id),
                        )
                    )
                elif saved != receipt.verification_hash:
                    raise MaintenanceError("work_attempt_conflict")
        except DatabaseError:
            raise MaintenanceError("work_attempt_database_unconfirmed") from None
