"""Offline project Work rehearsal on an independent restore, never a live cutover."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from ..database import (
    Database,
    DatabaseError,
    DatabaseFactory,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaManager,
)
from ..executions.schema import EXECUTION_SCHEMA
from ..executions.sqlite_repository import SQLiteExecutionRepository
from ..work.import_artifacts import ArtifactSeal
from ..work.import_store import (
    LEGACY_VERSION,
    REHEARSAL_ID,
    SCHEMAS,
    ArtifactProof,
    CatalogImport,
    HandoffProof,
    RecordProof,
    SelectionLink,
    SelectionProof,
)
from ..work.mutation_model import EntityKey, MutationError, StoreBinding
from ..work.repository import SqlWorkRepository
from .contracts import MaintenanceError, MigrationSafety
from .execution_migration import _hash
from .import_checks import independent_roots, isolated_file, proven_safety
from .work_catalog import WorkCatalog
from .work_inventory import database_hash, inventory

_RESTORE = "work-rehearsal.sqlite3"


@dataclass(frozen=True)
class WorkImportPermit:
    """Independent host facts for this operation, never supplied by a client.

    The host owns the stopped project snapshot, complete backup and dedicated
    restore directory. It excludes every writer through return and verifies the
    origin of the restore, including after a lost response.
    """

    project: Path
    backup: Path
    restore: Path
    binding: StoreBinding
    safety: MigrationSafety = field(repr=False)


@dataclass(frozen=True)
class WorkImportPlan:
    """Bind the host generation and exact kit without returning document bodies."""

    binding: StoreBinding
    descriptor: str
    manifest: str
    entities: int
    members: int
    continuations: int
    selections: int
    handoffs: int
    artifacts: int


@dataclass(frozen=True)
class WorkImportReceipt:
    """Identify a verified rehearsal, not a transfer of operational authority."""

    plan: WorkImportPlan
    verification_hash: str
    _hashes: Mapping[EntityKey, tuple[str, str | None]] = field(repr=False, hash=False)
    _selections: Mapping[str, tuple[EntityKey, str, int, SelectionLink]] = field(
        repr=False, hash=False
    )

    _handoffs: Mapping[str, tuple[str, tuple[str, ...]]] = field(repr=False, hash=False)
    _artifacts: Mapping[tuple[str, str], ArtifactSeal] = field(repr=False, hash=False)
    _descriptor_version: int = field(default=LEGACY_VERSION, repr=False)

    def proof(self, key: EntityKey) -> RecordProof:
        """Pin one full record and any compact projection for later offline reads."""
        if type(key) is not EntityKey or key not in self._hashes:
            raise MutationError("work_import_record_missing")
        body, projection = self._hashes[key]
        return RecordProof(
            self.plan.binding,
            key,
            self.plan.descriptor,
            self.plan.manifest,
            self.verification_hash,
            body,
            projection,
            self.plan.entities,
            self.plan.members,
            self._descriptor_version,
        )

    def handoff_proof(self, handoff_id: str) -> HandoffProof:
        """Pin the return and explicit Run links without manufacturing a source."""
        if type(handoff_id) is not str or handoff_id not in self._handoffs:
            raise MutationError("work_import_handoff_missing")
        body, run_ids = self._handoffs[handoff_id]
        runs = []
        for run_id in run_ids:
            key = EntityKey("run", run_id)
            runs.append((run_id, self.proof(key) if key in self._hashes else None))
        return HandoffProof(
            self.plan.binding,
            handoff_id,
            self.plan.descriptor,
            self.plan.manifest,
            self.verification_hash,
            self.plan.entities,
            self.plan.members,
            body,
            tuple(runs),
            self._descriptor_version,
        )

    def artifact_proof(self, kind: str, owner_id: str) -> ArtifactProof:
        """Pin a group by owner, never by the current contents of a file."""
        if type(kind) is not str or type(owner_id) is not str:
            raise MutationError("work_import_artifact_missing")
        seal = self._artifacts.get((kind, owner_id))
        if seal is None:
            raise MutationError("work_import_artifact_missing")
        if kind == "handoff":
            return ArtifactProof(self.handoff_proof(owner_id), seal)
        if kind not in ("run", "assignment"):
            raise MutationError("work_import_artifact_missing")
        key = EntityKey("run" if kind == "run" else "assignment", owner_id)
        return ArtifactProof(self.proof(key), seal)

    def selection_proof(self, session_id: str) -> SelectionProof:
        """Resolve only a published selection, never an assignment session hint."""
        if type(session_id) is not str or session_id not in self._selections:
            raise MutationError("work_import_selection_missing")
        key, body_hash, sequence, link = self._selections[session_id]
        return SelectionProof(session_id, self.proof(key), body_hash, sequence, link)


def _target(
    permit: WorkImportPermit, store_hash: str
) -> tuple[SqlWorkRepository, bool]:
    path = permit.restore / _RESTORE
    allowed = {_RESTORE, _RESTORE + "-wal", _RESTORE + "-shm"}
    for entry in permit.restore.iterdir():
        if entry.name not in allowed or isolated_file(entry) is None:
            raise MaintenanceError("work_import_restore_unsafe")
    # Read-only SQLite clients can leave an empty WAL and an SHM file.
    wal = isolated_file(path.with_name(_RESTORE + "-wal"))
    restored = database_hash(path) == store_hash and (wal is None or wal.st_size == 0)
    binding = permit.binding
    identity = DatabaseIdentity(binding.store_id, "project", binding.project_id)
    db = Database(DatabaseFactory.resolve_driver(), DatabaseTarget(path, identity))
    status = SchemaManager().inspect(db, (EXECUTION_SCHEMA, *SCHEMAS))
    if status.state != "ready":
        raise MaintenanceError("work_import_schema_unsupported")
    if not SQLiteExecutionRepository(db, binding.project_id).readiness().ready:
        raise MaintenanceError("work_import_execution_not_ready")
    return SqlWorkRepository(db, binding), restored


@dataclass(frozen=True)
class ProjectWorkImport:
    """Authorize and check every plan, write and retry against current host facts."""

    verify: Callable[[], WorkImportPermit] = field(repr=False)

    def plan(self) -> WorkImportPlan:
        """Verify the complete input, backup, target and schema without writing Work."""
        return self._run(None)[0]

    def inspect(self, plan: WorkImportPlan) -> WorkImportReceipt | None:
        """Reconcile a pinned plan read-only. Only a verified cold copy returns None."""
        if type(plan) is not WorkImportPlan:
            raise MaintenanceError("work_import_plan_mismatch")
        return self._run(plan)[1]

    def apply(self, plan: WorkImportPlan) -> WorkImportReceipt:
        """Stage a single catalog or reconcile a prior commit of this exact plan."""
        if type(plan) is not WorkImportPlan:
            raise MaintenanceError("work_import_plan_mismatch")
        _, receipt = self._run(plan, apply=True)
        if receipt is None:
            raise MaintenanceError("work_import_database_unconfirmed")
        return receipt

    def _permit(self) -> WorkImportPermit:
        try:
            permit = self.verify()
        except Exception:
            raise MaintenanceError("work_import_not_admitted") from None
        if (
            type(permit) is not WorkImportPermit
            or type(permit.binding) is not StoreBinding
            or permit.binding.project_id != permit.binding.owner_id
            or type(permit.safety) is not MigrationSafety
            or not proven_safety(permit.safety)
        ):
            raise MaintenanceError("work_import_not_admitted")
        independent_roots(permit.project, permit.backup, permit.restore)
        return permit

    def _prepare(
        self, expected: WorkImportPlan | None
    ) -> tuple[WorkImportPlan, CatalogImport, SqlWorkRepository, bool]:
        permit = self._permit()
        binding = permit.binding
        source = inventory(permit.project)
        # Retain the exact v5 identity for verifying previously sealed copies.
        original = _hash(
            (
                REHEARSAL_ID,
                str(permit.project),
                str(permit.backup),
                str(permit.restore),
                binding.store_id,
                binding.project_id,
                binding.generation,
                permit.safety.generation,
                permit.safety.evidence,
                source.fingerprint,
            )
        )
        catalog = WorkCatalog(permit.project, binding, source).prepare(original)
        plan = WorkImportPlan(
            binding,
            catalog.protected_descriptor,
            source.fingerprint,
            len(catalog.entities),
            len(catalog.members),
            len(catalog.continuations),
            len(catalog.selections),
            len(catalog.handoffs),
            catalog.artifact_count,
        )
        # StoreBinding validates its own fields. Dataclass equality alone would
        # accept True as 1 or 0.0 as 0, even for counts absent from the host row.
        if expected is not None and (
            type(expected.binding) is not StoreBinding
            or type(expected.descriptor) is not str
            or type(expected.manifest) is not str
            or type(expected.entities) is not int
            or type(expected.members) is not int
            or type(expected.continuations) is not int
            or type(expected.selections) is not int
            or type(expected.handoffs) is not int
            or type(expected.artifacts) is not int
            or (plan != expected and replace(plan, descriptor=original) != expected)
        ):
            raise MaintenanceError("work_import_plan_mismatch")

        # No host callback or file enumeration inside the database transaction.
        if self._permit() != permit:
            raise MaintenanceError("work_import_not_admitted")
        if inventory(permit.project) != source:
            raise MaintenanceError("migration_source_changed")
        if inventory(permit.backup) != source:
            raise MaintenanceError("work_import_backup_mismatch")
        repository, restored = _target(permit, source.store_hash)
        if restored and expected is not None and expected.descriptor != plan.descriptor:
            raise MaintenanceError("work_import_plan_mismatch")
        return plan, catalog, repository, restored

    def _run(
        self, expected: WorkImportPlan | None, *, apply: bool = False
    ) -> tuple[WorkImportPlan, WorkImportReceipt | None]:
        try:
            plan, catalog, repository, restored = self._prepare(expected)
            version, verified = repository.rehearse_import_with_version(
                catalog, restored=restored, apply=apply
            )
            if version == LEGACY_VERSION:
                plan = replace(plan, descriptor=catalog.descriptor)
            if expected is not None and plan.descriptor != expected.descriptor:
                raise MaintenanceError("work_import_plan_mismatch")
            if verified is None:
                return plan, None
            return plan, WorkImportReceipt(
                plan,
                verified,
                catalog.record_hashes,
                catalog.selection_hashes,
                catalog.handoff_hashes,
                catalog.artifact_seals,
                version,
            )
        except MaintenanceError as error:
            if error.code.startswith("workplace_import_"):
                raise MaintenanceError("work_import_path_invalid") from None
            raise
        except MutationError as error:
            raise MaintenanceError(error.code) from None
        except DatabaseError:
            # A failed commit acknowledgment does not prove a rollback.
            raise MaintenanceError("work_import_database_unconfirmed") from None
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            OverflowError,
            yaml.YAMLError,
        ):
            raise MaintenanceError("work_import_invalid_catalog") from None
