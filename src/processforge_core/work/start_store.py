"""Core-owned Work start intents and live write scopes in the bound project store."""

from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..common.request_scope import safe_load
from ..database import Database, SchemaManager, SchemaStatus, SqlStatement
from ..database.contracts import SqlRow, SqlSession
from ..executions.composition import select_execution_storage
from ..project.metadata import ProjectMetadataReader
from ..runtime.execution_admission import registry_file_lock
from .capsule_publication import capsule_admission, publish_capsule_bytes
from .context_documents import ContextContractInputs
from .history_changes import history_root, publication_key, source_signature
from .history_schema import (
    admission_history_ready,
    bind_missing_member,
    missing_member_fence,
    stage_readmission,
)
from .projection import HISTORICAL_STATUSES
from .reservation_paths import check_new_reservations, declared_paths, path_key
from .scope_conflicts import ScopeConflictService
from .start_intent import (
    MAX_START_BYTES,
    RENDERING_START,
    StartIntentError,
    owns_publication,
    validate,
)
from .start_schema import (
    ACTIVE_OWNER_INDEX,
    LEGACY_PATH_INDEX,
    PATTERN_KEYS,
    SPECIAL_DECLARATION,
    START_SCHEMA,
    TERMINAL_SCHEMA,
)


def _scope_text(row: SqlRow, column: str) -> str:
    value = row[column]
    if not isinstance(value, str) or not value:
        raise StartIntentError("work_start_paths_invalid")
    return value


class ScopeOverlap(StartIntentError):
    def __init__(self, conflicts: list[dict[str, str]]) -> None:
        self.conflicts = conflicts
        super().__init__("write_scope_overlap")


def conflict_details(conflicts: list[dict[str, str]]) -> dict[str, Any]:
    paths = sorted({item["current_scope"] for item in conflicts})
    return {
        "conflicts": conflicts,
        "blocked_paths": paths,
        "remediation": "wait_or_revise_scope",
        "message": "Cannot write to "
        + ", ".join(paths)
        + ". Wait or revise the task scope.",
    }


@dataclass(frozen=True)
class StartStore:
    database: Database
    project: Path
    flow: Path
    project_id: str

    @classmethod
    def open(cls, project: Path, workplace: Path | None = None) -> StartStore:
        if workplace is None:
            manifest = ProjectMetadataReader(project).workplace_manifest()
            workplace = manifest.parent.resolve() if manifest else None
        route = select_execution_storage(project, workplace)
        if route.repository is None:
            raise StartIntentError("storage_migration_required")
        database = route.repository.database
        return cls(
            database,
            project,
            ProjectMetadataReader(project).flow_root(),
            database.target.identity.owner_id,
        )

    @property
    def fence(self) -> Path:
        # Legacy work.start validates every record here. A versioned format
        # declaration fences old start writers under the same project start lock.
        return self.flow / "runs" / ".work-start-storage" / "start-intent.json"

    def check_fence(self) -> None:
        self._check_marker(self.fence)

    def _check_marker(self, path: Path) -> None:
        from .start_intent import read_record

        try:
            if (
                not path.parent.is_symlink()
                and read_record(path) == self.fence_record()
            ):
                return
        except StartIntentError:
            pass
        raise StartIntentError("work_start_storage_unavailable")

    def _publish_marker(self, path: Path, marker: bytes) -> None:
        try:
            publish_capsule_bytes(path, marker)
        except FileExistsError:
            self._check_marker(path)

    def fence_record(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "kind": "pf.work.start-storage",
            "project_id": self.project_id,
            "store_id": self.database.target.identity.store_id,
        }

    def ready(self) -> bool:
        if not self._sql_ready(SchemaManager().inspect(self.database, (START_SCHEMA,))):
            if self.ready_stamp.exists():
                raise StartIntentError("work_start_storage_unavailable")
            return False
        self.check_fence()
        self._check_marker(self.ready_stamp)
        return True

    def _sql_ready(self, status: SchemaStatus) -> bool:
        if status.state == "migration_required" and not any(
            row[0] == START_SCHEMA.namespace for row in status.versions
        ):
            return False
        if status.state != "ready":
            raise StartIntentError("work_start_storage_unavailable")
        with self.database.read() as session:
            row = session.fetch_one(
                SqlStatement(
                    "SELECT project_id FROM start_storage_state WHERE singleton=1"
                )
            )
            if row is None:
                return False
            if row["project_id"] != self.project_id:
                raise StartIntentError("work_start_storage_unavailable")
        return True

    @property
    def ready_stamp(self) -> Path:
        return self.fence.with_name("active.json")

    def initialize(self, *, repair_marker: bool = False) -> None:
        """Upgrade once under the normal start lock, before admitting any Work."""
        from ..runtime.execution_admission import registry_file_lock

        manager = SchemaManager()
        status = manager.inspect(self.database, (START_SCHEMA,))
        ready = self._sql_ready(status)
        marker = (json.dumps(self.fence_record(), sort_keys=True) + "\n").encode()
        if ready:
            self.check_fence()
            if self.ready_stamp.exists():
                try:
                    self._check_marker(self.ready_stamp)
                except StartIntentError:
                    if not repair_marker or self.ready_stamp.is_symlink():
                        raise
                    with self.ready_stamp.open("rb") as stream:
                        partial = stream.read(len(marker) + 1)
                    if not marker.startswith(partial):
                        raise
                    self.ready_stamp.unlink()
            if not self.ready_stamp.exists():
                self._publish_marker(self.ready_stamp, marker)
            indexes = (
                LEGACY_PATH_INDEX,
                ACTIVE_OWNER_INDEX,
                TERMINAL_SCHEMA,
                PATTERN_KEYS,
            )
            if any(
                (i.namespace, i.version, i.checksum) not in status.versions
                for i in indexes
            ):
                # Upgrade persisted declarations to the capsule's effective actions.
                # A crash before recording the new indexes safely repeats the audit.
                from .start_maintenance import _audit

                _audit(self, repair=True)
                manager.apply(self.database, indexes)
            return
        if self.ready_stamp.exists():
            raise StartIntentError("work_start_storage_unavailable")
        with registry_file_lock(
            self.flow / "runs/.work-start-import", stale_after_seconds=0
        ):
            self._import(marker)

    def _import(self, marker: bytes) -> None:
        from .start_import import imported_owners

        if self.fence.exists():
            self.check_fence()
        if self.fence.parent.is_symlink():
            raise StartIntentError("work_start_storage_unavailable")
        SchemaManager().apply(
            self.database,
            (
                START_SCHEMA,
                LEGACY_PATH_INDEX,
                ACTIVE_OWNER_INDEX,
                TERMINAL_SCHEMA,
                PATTERN_KEYS,
            ),
        )
        with self.database.transaction() as session:
            if (
                session.fetch_one(
                    SqlStatement("SELECT 1 FROM start_publications LIMIT 1")
                )
                is not None
            ):
                raise StartIntentError("work_start_storage_unavailable")
            for intent, applied, released in imported_owners(
                self.project,
                self.flow,
                self.project_id,
                retire_standalone=lambda task: self._fence_terminal(
                    session, task, handoff=True
                ),
            ):
                if released:
                    self._require_quiescent(
                        session, intent["run"]["id"], intent["assignment"]["id"]
                    )
                if not released:
                    collisions = self.admission_conflicts(
                        session, intent["assignment"], ""
                    )
                    if collisions:
                        raise ScopeOverlap(collisions)
                self._insert(session, intent, applied, released)
            self.fence.parent.mkdir(parents=True, exist_ok=True)
            self._publish_marker(self.fence, marker)
            session.execute(
                SqlStatement(
                    "INSERT INTO start_storage_state VALUES(1,?)", (self.project_id,)
                )
            )
        self._publish_marker(self.ready_stamp, marker)

    def _decode(self, row: Any) -> dict[str, Any]:
        try:
            intent = json.loads(row["intent"])
            validate(
                intent, self.flow / "runs" / row["run_id"] / "run.yaml", self.project_id
            )
            if (
                intent["checksum"],
                intent["assignment"]["id"],
                intent["objective"],
                intent["run"]["process_execution"]["assignment_capsule_checksum"],
            ) != (
                row["checksum"],
                row["assignment_id"],
                row["objective"],
                row["capsule_checksum"],
            ):
                raise StartIntentError()
            return intent
        except (KeyError, ValueError, TypeError) as error:
            raise StartIntentError() from error

    def pending(self, objective: str) -> dict[str, Any] | None:
        selected = None
        other_pending = False
        with self.database.read() as session:
            with session.stream(
                SqlStatement("SELECT * FROM start_publications WHERE applied=0")
            ) as rows:
                for row in rows:
                    intent = self._decode(row)
                    if intent["objective"] != objective:
                        other_pending = True
                    elif selected is not None:
                        raise StartIntentError("work_start_ambiguous")
                    else:
                        selected = intent
        if selected is None and other_pending:
            raise StartIntentError("work_start_publication_pending")
        return selected

    @staticmethod
    def has_work_id(
        session: SqlSession, kind: Literal["run", "assignment"], identifier: str
    ) -> bool:
        """Both a signed start and a migrated document retain their identity."""
        column, table = (
            ("run_id", "journal_runs")
            if kind == "run"
            else ("assignment_id", "journal_assignments")
        )
        if (
            session.fetch_one(
                SqlStatement(
                    f"SELECT 1 FROM start_publications WHERE {column}=?", (identifier,)
                )
            )
            is not None
        ):
            return True
        if (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                )
            )
            is None
        ):
            return False
        return (
            session.fetch_one(
                SqlStatement(f"SELECT 1 FROM {table} WHERE id=?", (identifier,))
            )
            is not None
        )

    def mutation_reason(
        self, run_id: str, assignment_id: str, *, creating: bool
    ) -> str:
        with self.database.read() as session:
            row = session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM start_publications WHERE applied=0 AND (run_id=? OR assignment_id=?)",
                    (run_id, assignment_id),
                )
            )
            if row is not None:
                return "work_start_publication_pending"
            if (
                creating
                and session.fetch_one(
                    SqlStatement(
                        "SELECT 1 FROM start_publications WHERE assignment_id=?",
                        (assignment_id,),
                    )
                )
                is not None
            ):
                return "work_start_assignment_reserved"
            if (
                creating
                and not assignment_id
                and self.has_work_id(session, "run", run_id)
            ):
                return "work_start_run_reserved"
            if (
                creating
                and assignment_id
                and not (self.flow / "assignments" / f"{assignment_id}.yaml").exists()
                and self.has_work_id(session, "assignment", assignment_id)
            ):
                return "work_start_assignment_reserved"
        return ""

    def pending_reason(
        self,
        run_path: Path,
        assignment: dict[str, Any],
        *,
        required: bool,
        active: bool,
        terminal_view: bool = True,
        reopening: bool = False,
        executing: bool = False,
        observed_session: SqlSession | None = None,
    ) -> str:
        if executing and observed_session is None:
            from .history_catalog import WorkHistoryCatalog

            WorkHistoryCatalog(self.database, self.flow).observe_execution(
                run_path.parent.name,
                assignment["id"],
            )
        with (
            self.database.read()
            if observed_session is None
            else nullcontext(observed_session)
        ) as session:
            row = session.fetch_one(
                SqlStatement(
                    "SELECT checksum, assignment_id, capsule_checksum, applied, released FROM start_publications WHERE run_id=?",
                    (run_path.parent.name,),
                )
            )
            if executing and not self._has_current_path_keys(session):
                return "work_start_paths_migration_required"
            managed = row is not None and row["assignment_id"] == assignment.get("id")
            if (
                executing
                and not managed
                and (history_root(self.flow) / "ready").is_file()
                and not admission_history_ready(
                    session, self.database.target.identity.owner_id
                )
            ):
                return "work_history_migration_required"
            if (
                managed
                and row is not None
                and row["capsule_checksum"]
                != (assignment.get("process_execution") or {}).get(
                    "assignment_capsule_checksum"
                )
            ):
                return "work_start_intent_invalid"
            if active and self._has_terminal_fences(session):
                fence = session.fetch_one(
                    SqlStatement(
                        "SELECT handoff,capsule_checksum FROM start_terminal_fences WHERE run_id=? AND assignment_id=?",
                        (run_path.parent.name, assignment.get("id")),
                    )
                )
                if fence is not None and (managed or not reopening or fence["handoff"]):
                    if managed and row is not None and not row["released"]:
                        return "work_terminal_release_pending"
                    return "work_write_scope_released"
                if (
                    fence is not None
                    and fence["capsule_checksum"]
                    != (
                        (assignment.get("process_execution") or {}).get(
                            "assignment_capsule_checksum"
                        )
                        or ""
                    )
                    and not missing_member_fence(
                        session, run_path.parent.name, assignment["id"]
                    )
                ):
                    return "work_write_scope_released"
            # A new external terminal document can precede its first catalog import.
            if (
                executing
                and not managed
                and not reopening
                and assignment.get("status") in HISTORICAL_STATUSES
            ):
                return "work_write_scope_released"
            if row is None:
                return "work_start_intent_invalid" if required else ""
            if row["assignment_id"] != assignment.get("id"):
                if owns_publication(assignment):
                    return "work_start_intent_invalid"
                return "" if row["applied"] else "work_start_publication_pending"
            if (
                terminal_view
                and assignment.get("status")
                in {"done", "completed", "cancelled", "failed"}
                and row["applied"]
                and not row["released"]
            ):
                return "work_terminal_release_pending"
            if active and row["released"]:
                return "work_write_scope_released"
            if row["applied"] or RENDERING_START.get() == (
                str(run_path),
                row["checksum"],
            ):
                return ""
            return "work_start_publication_pending"

    def _insert(
        self, session: SqlSession, intent: dict[str, Any], applied: bool, released: bool
    ) -> None:
        assignment, run = intent["assignment"], intent["run"]
        payload = json.dumps(intent, ensure_ascii=False, sort_keys=True)
        if len(payload.encode("utf-8")) > MAX_START_BYTES:
            raise StartIntentError()
        session.execute(
            SqlStatement(
                "INSERT INTO start_publications VALUES(?,?,?,?,?,?,?,?)",
                (
                    run["id"],
                    assignment["id"],
                    intent["objective"],
                    run["process_execution"]["assignment_capsule_checksum"],
                    intent["checksum"],
                    payload,
                    int(applied),
                    int(released),
                ),
            )
        )
        inputs = ContextContractInputs()
        for path in declared_paths(self.project, assignment):
            key = path_key(path)
            session.execute(
                SqlStatement(
                    "INSERT INTO start_declared_paths VALUES(?,?,?)",
                    (run["id"], key, path),
                )
            )
            if not released:
                session.execute(
                    SqlStatement(
                        "INSERT INTO start_active_paths VALUES(?,?,?,?)",
                        (run["id"], key, path, int(inputs.assignment_has_glob(path))),
                    )
                )

    def prepare(self, intent: dict[str, Any], predecessor: str) -> None:
        run_id = intent["run"]["id"]
        validate(intent, self.flow / "runs" / run_id / "run.yaml", self.project_id)
        capsule = (
            self.flow
            / "contexts/assignment-capsules"
            / (intent["assignment"]["id"] + ".capsule.yaml")
        )
        with capsule_admission(capsule), self.database.transaction() as session:
            previous = session.fetch_one(
                SqlStatement(
                    "SELECT * FROM start_publications WHERE run_id=?", (run_id,)
                )
            )
            if previous is not None:
                if self._decode(previous) != intent or previous["applied"]:
                    raise StartIntentError("work_start_concurrent_change")
                conflicts = self._external_conflicts(session, intent["assignment"])
                if conflicts:
                    raise ScopeOverlap(conflicts)
                return
            if capsule.exists() or capsule.is_symlink():
                raise StartIntentError("immutable_context_exists")
            if self.has_work_id(session, "run", run_id) or self.has_work_id(
                session, "assignment", intent["assignment"]["id"]
            ):
                raise StartIntentError("work_start_identity_reserved")
            check_new_reservations(self.project, intent["assignment"])
            conflicts = self.admission_conflicts(
                session, intent["assignment"], predecessor
            )
            conflicts.extend(self._external_conflicts(session, intent["assignment"]))
            if conflicts:
                raise ScopeOverlap(conflicts)
            if predecessor:
                prior = intent["assignment"]["coordination_requirements"][
                    "scope_predecessor"
                ]
                owner = (prior["run_id"], predecessor, prior["capsule_checksum"])
                published = session.fetch_one(
                    SqlStatement(
                        "SELECT released FROM start_publications WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND applied=1",
                        owner,
                    )
                )
                if published is None:
                    raise StartIntentError("predecessor_not_managed")
                conflicts = [
                    item
                    for item in self.conflicts(session, intent["assignment"], "")
                    if item["other_assignment"] == predecessor
                ]
                if conflicts:
                    self._require_quiescent(session, prior["run_id"], predecessor)
                    retired = session.execute(
                        SqlStatement(
                            "UPDATE start_publications SET released=1 WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND applied=1",
                            (prior["run_id"], predecessor, prior["capsule_checksum"]),
                        )
                    )
                    if retired.affected_rows != 1:
                        raise StartIntentError("predecessor_changed")
                    session.execute(
                        SqlStatement(
                            "DELETE FROM start_active_paths WHERE run_id=?",
                            (prior["run_id"],),
                        )
                    )
            self._insert(session, intent, False, False)

    def admit_allocation(
        self, session: SqlSession, run_id: str, assignment_id: str
    ) -> None:
        """Check Work readiness and retirement inside the attempt-allocation transaction."""
        from ..executions.model import ExecutionError

        if not self.fence.is_file():
            return
        publication = session.fetch_one(
            SqlStatement(
                "SELECT assignment_id,applied,released FROM start_publications WHERE run_id=?",
                (run_id,),
            )
        )
        if publication is not None:
            if not publication["applied"]:
                raise ExecutionError("work_start_publication_pending")
            if (
                publication["assignment_id"] == assignment_id
                and publication["released"]
            ):
                raise ExecutionError("work_write_scope_released")
        if (
            history_root(self.flow) / "ready"
        ).is_file() and not admission_history_ready(
            session, self.database.target.identity.owner_id
        ):
            raise ExecutionError("work_history_migration_required")
        if (
            self._has_terminal_fences(session)
            and session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM start_terminal_fences WHERE run_id=? AND assignment_id=?",
                    (run_id, assignment_id),
                )
            )
            is not None
        ):
            raise ExecutionError("work_write_scope_released")

    def admit_execution(
        self, session: SqlSession, run_id: str, assignment_id: str
    ) -> None:
        """Share the physical start transaction with managed path admission."""
        from ..executions.model import ExecutionError
        from ..maintenance.contracts import MaintenanceError

        managed = (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='start_storage_state'"
                )
            )
            is not None
        )
        owner = None
        external = None
        if managed:
            state = session.fetch_one(
                SqlStatement(
                    "SELECT project_id FROM start_storage_state WHERE singleton=1"
                )
            )
            if state is None or state["project_id"] != self.project_id:
                raise ExecutionError("work_start_storage_unavailable")
            if not self._has_current_path_keys(session):
                raise ExecutionError("work_start_paths_migration_required")
            owner = session.fetch_one(
                SqlStatement(
                    "SELECT * FROM start_publications WHERE run_id=? AND assignment_id=?",
                    (run_id, assignment_id),
                )
            )
        elif self.fence.exists():
            raise ExecutionError("work_start_storage_unavailable")
        elif (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM execution_current WHERE project_id=? AND (run_id<>? OR task_id<>?) LIMIT 1",
                    (self.project_id, run_id, assignment_id),
                )
            )
            is None
        ):
            try:
                external = self._external_owners(session)
                if not any(
                    path.stem != assignment_id and declared_paths(self.project, other)
                    for path, other in external
                ):
                    return
            except (MaintenanceError, StartIntentError) as error:
                raise ExecutionError(error.code) from error

        if owner is not None:
            if not owner["applied"] or owner["released"]:
                raise ExecutionError("work_write_scope_released")
            assignment = self._decode(owner)["assignment"]
        else:
            inputs = ContextContractInputs()
            assignment = inputs.load_yaml_document(
                inputs.assignment_path(self.project, assignment_id)
            )
            if (
                assignment.get("id") != assignment_id
                or assignment.get("run_id") != run_id
            ):
                raise ExecutionError("worker_scope_unknown")
            if assignment.get("status") in {"done", "completed", "cancelled", "failed"}:
                raise ExecutionError("work_is_terminal")
        try:
            if (
                self._standalone_writers(session, assignment, managed=managed)
                or (managed and self.conflicts(session, assignment, ""))
                or self._external_conflicts(session, assignment, external)
            ):
                raise ExecutionError("write_scope_overlap")
        except (MaintenanceError, StartIntentError) as error:
            raise ExecutionError(error.code) from error

    def standalone_conflicts(self, assignment: dict[str, Any]) -> list[dict[str, str]]:
        with self.database.read() as session:
            return self._standalone_writers(session, assignment, managed=False)

    def admission_conflicts(
        self, session: SqlSession, assignment: dict[str, Any], predecessor: str
    ) -> list[dict[str, str]]:
        return [
            *self.conflicts(session, assignment, predecessor),
            *self._standalone_writers(session, assignment),
        ]

    def _external_owners(
        self, session: SqlSession
    ) -> list[tuple[Path, dict[str, Any]]]:
        from ..process_execution import ACTIVE_ASSIGNMENT_STATUSES
        from .history_catalog import WorkHistoryCatalog

        return WorkHistoryCatalog(self.database, self.flow).owners_for_admission(
            session, tuple(sorted(ACTIVE_ASSIGNMENT_STATUSES))
        )

    def _external_conflicts(
        self,
        session: SqlSession,
        assignment: dict[str, Any],
        owners: list[tuple[Path, dict[str, Any]]] | None = None,
    ) -> list[dict[str, str]]:
        requested = declared_paths(self.project, assignment)
        if not requested:
            return []
        matcher = ScopeConflictService(self.project, project_reservations=True)
        if owners is None:
            owners = self._external_owners(session)
        conflicts = []
        for path, other in owners:
            if path.stem != assignment["id"]:
                conflicts.extend(
                    matcher.conflicts(
                        assignment["id"],
                        requested,
                        path.stem,
                        declared_paths(self.project, other),
                    )
                )
        return conflicts

    def _standalone_writers(
        self, session: SqlSession, assignment: dict[str, Any], *, managed: bool = True
    ) -> list[dict[str, str]]:
        requested = declared_paths(self.project, assignment)
        if not requested:
            return []
        self._require_worker_coverage(session)
        query = (
            "SELECT e.run_id,e.task_id FROM execution_current e WHERE e.project_id=? "
            "AND (e.run_id<>? OR e.task_id<>?)"
        )
        if managed:
            query += (
                " AND NOT EXISTS (SELECT 1 FROM start_publications p "
                "WHERE p.run_id=e.run_id AND p.assignment_id=e.task_id)"
            )
        rows = SqlStatement(
            query, (self.project_id, assignment.get("run_id", ""), assignment["id"])
        )
        inputs = ContextContractInputs()
        matcher = ScopeConflictService(self.project, project_reservations=True)
        conflicts = []
        with session.stream(rows) as workers:
            for worker in workers:
                task_id = _scope_text(worker, "task_id")
                document = inputs.load_yaml_document(
                    inputs.assignment_path(self.project, task_id)
                )
                if (
                    document.get("id") != task_id
                    or document.get("run_id") != worker["run_id"]
                ):
                    raise StartIntentError("worker_scope_unknown")
                conflicts.extend(
                    matcher.conflicts(
                        assignment["id"],
                        requested,
                        task_id,
                        declared_paths(self.project, document),
                    )
                )
        return conflicts

    def overlap_candidates(
        self,
        assignment: dict[str, Any],
        predecessor: str,
        *,
        verify_external: bool = True,
    ) -> tuple[list[tuple[Path, dict[str, Any]]], list[dict[str, str]]]:
        from ..process_execution import ACTIVE_ASSIGNMENT_STATUSES
        from .history_catalog import WorkHistoryCatalog

        history = WorkHistoryCatalog(self.database, self.flow)
        history.synchronize(mode="admission" if verify_external else "publication")
        with self.database.read() as session:
            if not self._has_current_path_keys(session):
                raise StartIntentError("work_start_paths_migration_required")
            return history.standalone_assignments(
                session, tuple(sorted(ACTIVE_ASSIGNMENT_STATUSES))
            ), self.admission_conflicts(session, assignment, predecessor)

    def conflicts(
        self, session: SqlSession, assignment: dict[str, Any], predecessor: str
    ) -> list[dict[str, str]]:
        inputs = ContextContractInputs()
        matches = ScopeConflictService(self.project, project_reservations=True)
        conflicts = []
        exempt = {predecessor, assignment["id"]}
        layout = session.fetch_one(
            SqlStatement(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='index' AND name='start_declared_special') AS special_index, "
                "EXISTS(SELECT 1 FROM pf_schema_versions WHERE namespace=? AND version=? AND checksum=?) AS character_keys",
                (PATTERN_KEYS.namespace, PATTERN_KEYS.version, PATTERN_KEYS.checksum),
            )
        )
        assert layout is not None
        # The publication owns the declarations. The active cache is repairable.
        sources = (
            "SELECT owner.assignment_id,p.path,p.path_key FROM start_publications owner "
            "CROSS JOIN start_declared_paths p"
        )
        live = " ON owner.run_id=p.run_id WHERE owner.released=0"
        select = sources + live
        special = (
            sources
            + (" INDEXED BY start_declared_special" if layout["special_index"] else "")
            + live
        )
        for path in declared_paths(self.project, assignment):
            # A pre-upgrade key may differ even for an exact name. Until its
            # declarations have been rebuilt, compare every live declaration.
            if inputs.assignment_has_glob(path) or not layout["character_keys"]:
                query = SqlStatement(select)
            else:
                query = SqlStatement(
                    select
                    + " AND p.path_key=? UNION "
                    + special
                    + f" AND ({SPECIAL_DECLARATION})",
                    (path_key(Path(path).as_posix()),),
                )
            with session.stream(query) as rows:
                for row in rows:
                    owner = _scope_text(row, "assignment_id")
                    path_value = _scope_text(row, "path")
                    if path_key(path_value) != _scope_text(row, "path_key"):
                        raise StartIntentError("work_start_paths_invalid")
                    if owner in exempt:
                        continue
                    conflicts.extend(
                        matches.conflicts(
                            assignment["id"],
                            [path],
                            owner,
                            [path_value],
                        )
                    )
        return conflicts

    def record_failure(self, intent: dict[str, Any], phase: str, code: str) -> None:
        with self.database.transaction() as session:
            session.execute(
                SqlStatement(
                    "INSERT INTO start_failures SELECT run_id,?,? FROM start_publications WHERE run_id=? AND checksum=? AND applied=0 "
                    "ON CONFLICT(run_id) DO UPDATE SET phase=excluded.phase,code=excluded.code",
                    (phase, code, intent["run"]["id"], intent["checksum"]),
                )
            )

    def finish(self, intent: dict[str, Any]) -> None:
        with self.database.transaction() as session:
            result = session.execute(
                SqlStatement(
                    "UPDATE start_publications SET applied=1 WHERE run_id=? AND checksum=? AND applied=0",
                    (intent["run"]["id"], intent["checksum"]),
                )
            )
            if result.affected_rows != 1:
                raise StartIntentError("work_start_concurrent_change")

    def terminal_run_reason(
        self, run_id: str, members: list[dict[str, Any]], *, managed: bool
    ) -> str:
        with self.database.read() as session:
            if managed:
                row = session.fetch_one(
                    SqlStatement(
                        "SELECT assignment_id,applied,released FROM start_publications WHERE run_id=?",
                        (run_id,),
                    )
                )
                if row is not None and row["assignment_id"] in {
                    m["id"] for m in members
                }:
                    if not row["applied"] or not row["released"]:
                        return "work_terminal_release_pending"
                elif row is None and any(owns_publication(m) for m in members):
                    return "work_start_intent_invalid"
            for task in members:
                self._require_quiescent(session, run_id, task["id"])
        return ""

    def begin_terminal(self, members: list[dict[str, Any]]) -> None:
        """Fence every retiring worker in one transaction before publishing terminal effects."""
        SchemaManager().apply(self.database, (TERMINAL_SCHEMA,))
        with self.database.transaction() as session:
            for task in members:
                self._fence_terminal(session, task)

    def _fence_terminal(
        self, session: SqlSession, assignment: dict[str, Any], *, handoff: bool = False
    ) -> None:
        run_id, task_id = assignment["run_id"], assignment["id"]
        checksum = (assignment.get("process_execution") or {}).get(
            "assignment_capsule_checksum"
        ) or ""
        has_store = (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE name='start_publications' AND type='table'"
                )
            )
            is not None
        )
        published = (
            session.fetch_one(
                SqlStatement(
                    "SELECT applied,released,capsule_checksum FROM start_publications WHERE run_id=? AND assignment_id=?",
                    (run_id, task_id),
                )
            )
            if has_store
            else None
        )
        if published is not None:
            if not published["applied"] or published["capsule_checksum"] != checksum:
                raise StartIntentError("work_start_concurrent_change")
        elif owns_publication(assignment):
            raise StartIntentError("work_start_concurrent_change")
        self._require_quiescent(session, run_id, task_id)
        bind_missing_member(session, run_id, task_id, checksum)
        session.execute(
            SqlStatement(
                "INSERT INTO start_terminal_fences VALUES(?,?,?,?) ON CONFLICT(run_id,assignment_id) DO UPDATE SET handoff=max(handoff,excluded.handoff) WHERE capsule_checksum=excluded.capsule_checksum",
                (run_id, task_id, checksum, int(handoff)),
            )
        )
        fence = session.fetch_one(
            SqlStatement(
                "SELECT capsule_checksum FROM start_terminal_fences WHERE run_id=? AND assignment_id=?",
                (run_id, task_id),
            )
        )
        if fence is None or fence["capsule_checksum"] != checksum:
            raise StartIntentError("work_start_concurrent_change")

    def stage_standalone_projection(
        self, assignment: dict[str, Any], raw: bytes, temporary: Path
    ) -> None:
        """Keep exactly these staged Assignment bytes out of path ownership until commit."""
        checksum = (assignment.get("process_execution") or {}).get(
            "assignment_capsule_checksum"
        ) or ""
        with self.database.transaction() as session:
            if not admission_history_ready(
                session, self.database.target.identity.owner_id
            ):
                raise StartIntentError("work_history_migration_required")
            bind_missing_member(
                session, assignment["run_id"], assignment["id"], checksum
            )
            stage_readmission(
                session,
                assignment["run_id"],
                assignment["id"],
                checksum,
                hashlib.sha256(raw).hexdigest(),
                publication_key(source_signature(temporary)),
            )

    def carry_standalone_projection(
        self, assignment: dict[str, Any], path: Path, raw: bytes, temporary: Path
    ) -> None:
        """A Core metadata edit of an unfinished start keeps that projection provisional."""
        owner = (assignment["id"], assignment["run_id"])
        query = (
            "SELECT 1 FROM journal_provisional_files WHERE assignment_id=? AND run_id=?"
        )
        with self.database.read() as sql:
            if (
                not admission_history_ready(sql, self.database.target.identity.owner_id)
                or sql.fetch_one(SqlStatement(query + " LIMIT 1", owner)) is None
            ):
                return
        with self.database.transaction() as sql:
            signature = source_signature(path)
            prior_bytes = path.read_bytes()
            previous = hashlib.sha256(prior_bytes).hexdigest()
            if source_signature(path) != signature:
                raise StartIntentError("work_history_source_changed")
            known = sql.fetch_one(
                SqlStatement(
                    query + " AND digest=? AND file_key=?",
                    (*owner, previous, publication_key(signature)),
                )
            )
            if known is None:
                return
            prior_scope = declared_paths(
                self.project, safe_load(prior_bytes.decode("utf-8-sig"))
            )
            if prior_scope != declared_paths(self.project, assignment):
                return
            checksum = (assignment.get("process_execution") or {}).get(
                "assignment_capsule_checksum"
            ) or ""
            stage_readmission(
                sql,
                assignment["run_id"],
                assignment["id"],
                checksum,
                hashlib.sha256(raw).hexdigest(),
                publication_key(source_signature(temporary)),
            )

    def resume_standalone(self, assignment: dict[str, Any]) -> None:
        reason = self._resume_standalone(assignment)
        if reason:
            raise StartIntentError(reason)

    def _resume_standalone(self, assignment: dict[str, Any]) -> str:
        owner = (assignment["run_id"], assignment["id"])
        with ExitStack() as locks, self.database.transaction() as session:
            if not self._has_terminal_fences(session):
                return ""
            checksum = (assignment.get("process_execution") or {}).get(
                "assignment_capsule_checksum"
            ) or ""
            release = SqlStatement(
                "SELECT capsule_checksum,handoff FROM start_terminal_fences WHERE run_id=? AND assignment_id=?",
                owner,
            )
            published = self.fence.is_file()
            if not published and session.fetch_one(release) is None:
                return ""
            if published:
                # The writer commits before tracked Run or Assignment publishers can proceed.
                locks.enter_context(
                    registry_file_lock(
                        history_root(self.flow) / "publication", stale_after_seconds=0
                    )
                )
            from .history_catalog import WorkHistoryCatalog

            reason = WorkHistoryCatalog(
                self.database, self.flow
            ).confirm_standalone_start(session, assignment)
            if not reason:
                bind_missing_member(session, *owner, checksum)
            fence = session.fetch_one(release)
            if fence is not None and (
                fence["handoff"] or fence["capsule_checksum"] != checksum
            ):
                return "work_write_scope_released"
            if (
                not reason
                and published
                and (
                    self.admission_conflicts(session, assignment, "")
                    or self._external_conflicts(session, assignment)
                )
            ):
                reason = "write_scope_overlap"
            if reason:
                # Commit the refusal before reporting it, including on a repeated start
                # whose previous admission had already removed the fence.
                if fence is None and published:
                    session.execute(
                        SqlStatement(
                            """INSERT INTO start_terminal_fences
                               SELECT ?,?,?,0 WHERE NOT EXISTS(
                                   SELECT 1 FROM start_publications WHERE run_id=? AND assignment_id=?)""",
                            (*owner, checksum, *owner),
                        )
                    )
                return reason
            session.execute(
                SqlStatement(
                    "DELETE FROM start_terminal_fences WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND handoff=0",
                    (*owner, checksum),
                )
            )
            return ""

    @staticmethod
    def _has_current_path_keys(session: SqlSession) -> bool:
        return (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM pf_schema_versions WHERE namespace=? AND version=? AND checksum=?",
                    (
                        PATTERN_KEYS.namespace,
                        PATTERN_KEYS.version,
                        PATTERN_KEYS.checksum,
                    ),
                )
            )
            is not None
        )

    @staticmethod
    def _has_terminal_fences(session: SqlSession) -> bool:
        return (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE name='start_terminal_fences' AND type='table'"
                )
            )
            is not None
        )

    def release(self, assignment: dict[str, Any]) -> None:
        if assignment.get("status") not in {"done", "completed", "cancelled", "failed"}:
            raise StartIntentError("work_not_terminal")
        owner = (
            assignment["run_id"],
            assignment["id"],
            (assignment.get("process_execution") or {}).get(
                "assignment_capsule_checksum"
            ),
        )
        with self.database.transaction() as session:
            if (
                not owns_publication(assignment)
                and session.fetch_one(
                    SqlStatement(
                        "SELECT 1 FROM start_publications WHERE run_id=? AND assignment_id=?",
                        owner[:2],
                    )
                )
                is None
            ):
                return
            row = session.fetch_one(
                SqlStatement(
                    "SELECT released FROM start_publications WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND applied=1",
                    owner,
                )
            )
            if row is None:
                raise StartIntentError("work_start_concurrent_change")
            if row["released"]:
                return
            self._require_quiescent(session, owner[0], owner[1])
            result = session.execute(
                SqlStatement(
                    "UPDATE start_publications SET released=1 WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND applied=1",
                    owner,
                )
            )
            if result.affected_rows != 1:
                raise StartIntentError("work_start_concurrent_change")
            session.execute(
                SqlStatement(
                    "DELETE FROM start_active_paths WHERE run_id=?", (owner[0],)
                )
            )

    def _require_worker_coverage(self, session: SqlSession) -> None:
        state = session.fetch_one(
            SqlStatement(
                "SELECT 1 FROM execution_state WHERE singleton=1 AND project_id=? AND authority='sql' AND readiness='ready' AND active_coverage='complete'",
                (self.project_id,),
            )
        )
        if state is None:
            raise StartIntentError("worker_quiescence_unknown")

    def _require_quiescent(
        self, session: SqlSession, run_id: str, assignment_id: str
    ) -> None:
        self._require_worker_coverage(session)
        if (
            session.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM execution_current WHERE project_id=? AND run_id=? AND task_id=?",
                    (self.project_id, run_id, assignment_id),
                )
            )
            is not None
        ):
            raise StartIntentError("worker_not_quiescent")
