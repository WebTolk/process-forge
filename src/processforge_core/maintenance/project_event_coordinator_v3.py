"""Adopt one project event journal using native registry owner verification."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal

from ..configuration import ConfigurationProvider
from ..database import DatabaseError, DatabaseFactory
from ..executions.composition import _execution_profile
from ..executions.model import ExecutionError
from ..executions.projection import canonical_json
from ..project.metadata import ProjectMetadataReader
from ..runtime.execution_admission import (
    PreparedRegistryOwner,
    prepare_registry_owner,
    try_registry_file_lock,
)
from ..runtime.execution_admission_v2 import ExecutionAdmission
from . import project_event_coordinator as released
from .contracts import (
    JsonObject,
    MaintenanceError,
    StorageMigrationContext,
    StoreTarget,
)
from .execution_migration import _hash, _read_code_document
from .project_event_maintenance import (
    PROJECT_EVENT_MAINTENANCE_BUSY,
    _intent,
    project_event_operation_intent,
    require_compatible_runtime,
    require_imported_history,
)
from .project_event_owner import project_event_binding_path, read_project_event_binding
from .storage_migration import (
    StorageMigrationService,
    _admission_held,
    _deadline,
    _descriptor,
    _safe,
    storage_identity_gate,
    storage_owner_root,
)

MIGRATION_ID = "r02-project-events-v3"
DESCRIPTOR_NAME = "project-event-migration-v3.json"
_V2_DESCRIPTOR = (
    "sha256:464bde026590a3ce20cec8f4af66a7ae34f0f4a7597f9a5a25be9d678842273a"
)
_TRANSFORM_PATHS = (
    *released._TRANSFORM_PATHS,
    "schemas/project-event-migration-v2.json",
    "src/processforge_core/runtime/execution_admission_v2.py",
    "src/processforge_core/maintenance/project_event_coordinator_v3.py",
)


def online_descriptor(root: Path) -> JsonObject:
    """Verify the current descriptor against the precise transform sources."""
    try:
        descriptor = _read_code_document(root / "schemas" / DESCRIPTOR_NAME)
        files = [
            {
                "relative_path": path,
                "sha256": "sha256:"
                + hashlib.sha256((root / path).read_bytes()).hexdigest(),
            }
            for path in _TRANSFORM_PATHS
        ]
    except (OSError, ValueError) as error:
        raise MaintenanceError("storage_transform_changed") from error
    expected = {
        "migration_id": MIGRATION_ID,
        "descriptor_version": 3,
        "min_reader_capability": "storage-identity-v1",
        "min_writer_capability": "storage-identity-v1",
        "legacy_descriptor_checksum": released._V1_DESCRIPTOR,
        "previous_descriptor_checksum": _V2_DESCRIPTOR,
        "transform_files": files,
        "transform_checksum": _hash(files),
    }
    if canonical_json(descriptor) != canonical_json(expected):
        raise MaintenanceError("storage_transform_changed")
    return descriptor


def _new_plan(
    target: StoreTarget, descriptor: str, generation: str, facts: JsonObject
) -> released._Evidence:
    draft = released._new_plan(target, descriptor, generation, facts)
    plan = {key: value for key, value in draft.plan.items() if key != "plan_checksum"}
    plan["migration_id"] = MIGRATION_ID
    plan["plan_checksum"] = _hash(plan)
    return replace(draft, plan=plan, data=released._canonical_bytes(plan))


@contextmanager
def _publication_guards(
    context: StorageMigrationContext,
    target_gate: Path,
    binding_gate: Path,
    owner: PreparedRegistryOwner,
    deadline: float,
) -> Iterator[None]:
    project = context.project_root
    if project is None:
        raise MaintenanceError("storage_project_event_target_invalid")
    admission = ExecutionAdmission()
    gates = (
        (target_gate, released._TARGET_UNKNOWN),
        (binding_gate, released._BINDING_UNKNOWN),
    )
    while True:
        _deadline(deadline)
        with ExitStack() as access:
            contested = None
            with admission.start(project, context.workplace_root, deadline=deadline):
                for path, unknown in gates:
                    _deadline(deadline)
                    result = access.enter_context(
                        try_registry_file_lock(released._lock_path(path), owner=owner)
                    )
                    if result != "acquired":
                        contested = path, unknown
                        break
            if contested is None:
                _deadline(deadline)
                yield
                return
        path, unknown = contested
        with released._wait(path, deadline, unknown):
            pass


class _Coordinator(released._Coordinator):
    def run(
        self,
        operation: Literal["apply", "resume"],
        descriptors: dict[str, str],
        generations: dict[str, tuple[str, ...]],
        released_generation: Callable[[], str],
    ) -> str:
        """Publish a new plan or finish a plan with its original descriptor."""
        target_gate = storage_identity_gate(self.root)
        binding_gate = project_event_binding_path(self.binding.project_root)
        owner = prepare_registry_owner()
        with project_event_operation_intent(
            _intent(self.root), owner, deadline=self.deadline
        ):
            with ExitStack() as witness:
                with released._wait(
                    target_gate, self.deadline, released._TARGET_UNKNOWN
                ):
                    evidence = self.discover()
                    if evidence is None and operation == "resume":
                        raise MaintenanceError(released._PLAN_MISSING)
                    if evidence is not None:
                        released._authentic_plan(
                            evidence.plan, descriptors, generations, released_generation
                        )
                    ready = evidence is not None and evidence.ready
                    scan = witness.enter_context(self.scan(parity=not ready))
                    require_imported_history(self.target, self.driver)
                    checksum = None
                    if ready and evidence is not None:
                        if scan.facts["store_id"] != evidence.store_id:
                            raise MaintenanceError("storage_identity_conflict")
                        checksum = self.backup_checksum(evidence)
                    elif evidence is not None:
                        released._require_parity(evidence, scan.facts)
                        if evidence.slot is None and scan.facts["store_id"] is not None:
                            raise MaintenanceError("storage_pin_missing")
                    elif scan.facts["store_id"] is not None:
                        raise MaintenanceError("storage_pin_missing")

                with _publication_guards(
                    self.context, target_gate, binding_gate, owner, self.deadline
                ):
                    self.authorize()
                    require_imported_history(self.target, self.driver)
                    if self.discover() != evidence:
                        raise MaintenanceError(released._EVIDENCE_CONFLICT)
                    scan.revalidate(self.legacy, self.deadline)
                    _deadline(self.deadline)
                    if evidence is not None and checksum is not None:
                        self.ready(evidence, checksum)
                        return evidence.checksum
                    if evidence is None:
                        evidence = _new_plan(
                            self.target,
                            descriptors[MIGRATION_ID],
                            generations[MIGRATION_ID][0],
                            scan.facts,
                        )
                    if evidence.slot is None:
                        self.pending(evidence)

                with released._wait(
                    target_gate, self.deadline, released._TARGET_UNKNOWN
                ):
                    scan.revalidate(self.legacy, self.deadline)
                    pending = self.discover()
                    if (
                        pending is None
                        or pending.data != evidence.data
                        or pending.ready
                        or pending.slot is None
                    ):
                        raise MaintenanceError(released._EVIDENCE_CONFLICT)
                    checksum = self.apply_identity(pending, scan.facts, binding_gate)
                    final_scan = witness.enter_context(self.scan(parity=True))
                    released._require_parity(pending, final_scan.facts)
                    if final_scan.facts["store_id"] != pending.store_id:
                        raise MaintenanceError("storage_identity_conflict")
                    self.journal(pending, "verified", checksum)
                    verified = self.discover()

                with _publication_guards(
                    self.context, target_gate, binding_gate, owner, self.deadline
                ):
                    self.authorize()
                    require_imported_history(self.target, self.driver)
                    if (
                        verified is None
                        or verified.data != pending.data
                        or verified.slot != pending.slot
                        or verified.journal is None
                        or verified.journal["state"] != "verified"
                        or verified.journal["backup_manifest_checksum"] != checksum
                        or self.discover() != verified
                    ):
                        raise MaintenanceError(released._EVIDENCE_CONFLICT)
                    final_scan.revalidate(self.legacy, self.deadline)
                    self.ready(verified, checksum)
                    return verified.checksum


def run_online_project_event_migration(
    *,
    project_root: Path,
    workplace_root: Path,
    device_config_path: Path,
    configuration: ConfigurationProvider,
    operation: Literal["apply", "resume"],
    deadline: float | None = None,
    expected_target: StoreTarget | None = None,
) -> JsonObject:
    """Apply or resume the selected journal with versioned publication admission."""
    report = StorageMigrationService._report(f"storage-{operation}")
    report["requested_target"] = {"kind": "events", "scope": "project"}
    if expected_target is not None:
        report["selected_target"] = released._target_facts(expected_target)
    stop = time.monotonic() + 30.0 if deadline is None else deadline
    try:
        _deadline(stop)
        if operation not in ("apply", "resume"):
            raise MaintenanceError("storage_operation_invalid")
        project_root = _safe(project_root).resolve(strict=True)
        workplace_root = _safe(workplace_root).resolve(strict=True)
        device_config_path = _safe(device_config_path).resolve()
        flow = ProjectMetadataReader(project_root).flow_root()
        if not _safe(flow / released._EVENT_PATH).is_file():
            raise MaintenanceError("storage_project_event_journal_missing")
        binding = read_project_event_binding(project_root)
        target = StoreTarget(
            "events",
            binding.event_target,
            released._EVENT_PATH,
            "project",
            binding.project_id,
        )
        if expected_target is not None and target != expected_target:
            raise MaintenanceError("storage_enrollment_conflict")
        report["selected_target"] = released._target_facts(target)
        report["phase"] = "events"
        if binding.workplace_manifest != workplace_root / "workplace.yaml":
            raise MaintenanceError("storage_enrollment_conflict")
        context = StorageMigrationContext(
            project_root, workplace_root, device_config_path, (target,)
        )
        if _admission_held(context):
            raise MaintenanceError("storage_activity_unknown")
        snapshot = configuration.snapshot()
        if snapshot.errors:
            raise MaintenanceError("storage_configuration_invalid")
        config = snapshot.config
        root = storage_owner_root(context, target)
        legacy = _descriptor()
        if (
            _hash(legacy) != released._V1_DESCRIPTOR
            or _hash(released._online_descriptor()) != _V2_DESCRIPTOR
        ):
            raise MaintenanceError("storage_transform_changed")
        descriptors = {
            released.V1_MIGRATION_ID: released._V1_DESCRIPTOR,
            released.MIGRATION_ID: _V2_DESCRIPTOR,
            MIGRATION_ID: _hash(
                online_descriptor(Path(__file__).absolute().parents[3])
            ),
        }
        effective = config.to_dict()
        generations: dict[str, tuple[str, ...]] = {
            released.V1_MIGRATION_ID: (
                released._generation("project_events_v1", context, effective),
            ),
            released.MIGRATION_ID: (
                released._generation("project_events_v2", context, effective),
            ),
            MIGRATION_ID: (
                released._generation("project_events_v3", context, effective),
            ),
        }

        def released_generation() -> str:
            _, main, _ = _execution_profile(config.database)
            return released._generation(
                "operator_offline",
                released._full_context(context, root, main),
                effective,
            )

        require_compatible_runtime(workplace_root)
        coordinator = _Coordinator(
            context,
            binding,
            root,
            target,
            DatabaseFactory.resolve_driver(config.database),
            legacy,
            stop,
        )
        checksum = coordinator.run(
            operation, descriptors, generations, released_generation
        )
        report["targets"].append(
            {
                "kind": "events",
                "scope": "project",
                "target_relative_path": target.target_relative_path,
                "state": "ready",
                "plan_checksum": checksum,
            }
        )
        report["per_target_counts"]["ready"] = 1
        report.update(status="ready", phase="ready")
    except (DatabaseError, ExecutionError, OSError, ValueError, sqlite3.Error) as error:
        StorageMigrationService._failure(report, error)
        if report["error"]["code"] in {
            PROJECT_EVENT_MAINTENANCE_BUSY,
            "storage_deadline_exceeded",
            "storage_project_event_runtime_unknown",
        }:
            report["retryable"] = True
    return report
