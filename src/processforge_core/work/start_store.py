"""Core-owned Work start intents and live write scopes in the bound project store."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..database import Database, SchemaManager, SchemaStatus, SqlStatement
from ..database.contracts import SqlRow, SqlSession
from ..executions.composition import select_execution_storage
from ..project.metadata import ProjectMetadataReader
from .capsule_publication import publish_capsule_bytes
from .context_documents import ContextContractInputs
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
    SPECIAL_DECLARATION,
    START_SCHEMA,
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
            indexes = (LEGACY_PATH_INDEX, ACTIVE_OWNER_INDEX)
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
            self.database, (START_SCHEMA, LEGACY_PATH_INDEX, ACTIVE_OWNER_INDEX)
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
                self.project, self.flow, self.project_id
            ):
                if released:
                    self._require_quiescent(
                        session, intent["run"]["id"], intent["assignment"]["id"]
                    )
                if not released:
                    collisions = self.conflicts(session, intent["assignment"], "")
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
        return ""

    def pending_reason(
        self,
        run_path: Path,
        assignment: dict[str, Any],
        *,
        required: bool,
        active: bool,
    ) -> str:
        with self.database.read() as session:
            row = session.fetch_one(
                SqlStatement(
                    "SELECT checksum, assignment_id, capsule_checksum, applied, released FROM start_publications WHERE run_id=?",
                    (run_path.parent.name,),
                )
            )
            if row is None:
                return "work_start_intent_invalid" if required else ""
            if row["assignment_id"] != assignment.get("id"):
                if owns_publication(assignment):
                    return "work_start_intent_invalid"
                return "" if row["applied"] else "work_start_publication_pending"
            if row["capsule_checksum"] != (
                assignment.get("process_execution") or {}
            ).get("assignment_capsule_checksum"):
                return "work_start_intent_invalid"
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
        with self.database.transaction() as session:
            previous = session.fetch_one(
                SqlStatement(
                    "SELECT * FROM start_publications WHERE run_id=?", (run_id,)
                )
            )
            if previous is not None:
                if self._decode(previous) != intent or previous["applied"]:
                    raise StartIntentError("work_start_concurrent_change")
                return
            check_new_reservations(self.project, intent["assignment"])
            conflicts = self.conflicts(session, intent["assignment"], predecessor)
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

    def overlap_candidates(
        self, assignment: dict[str, Any], predecessor: str
    ) -> tuple[set[str], list[dict[str, str]]]:
        # Other PF APIs can publish stand-alone YAML assignments. Only skip
        # documents whose immutable start this store owns.
        with self.database.read() as session:
            with session.stream(
                SqlStatement("SELECT assignment_id FROM start_publications")
            ) as rows:
                known = {_scope_text(row, "assignment_id") for row in rows}
            return known, self.conflicts(session, assignment, predecessor)

    def conflicts(
        self, session: SqlSession, assignment: dict[str, Any], predecessor: str
    ) -> list[dict[str, str]]:
        inputs = ContextContractInputs()
        matches = ScopeConflictService(self.project, project_reservations=True)
        conflicts = []
        exempt = {predecessor, assignment["id"]}
        for path in declared_paths(self.project, assignment):
            # The publication owns the declarations. The active cache is repairable.
            select = (
                "SELECT owner.assignment_id,p.path FROM start_publications owner "
                "CROSS JOIN start_declared_paths p ON owner.run_id=p.run_id WHERE owner.released=0"
            )
            if inputs.assignment_has_glob(path):
                query = SqlStatement(select)
            else:
                query = SqlStatement(
                    select
                    + " AND p.path_key=? UNION "
                    + select
                    + f" AND ({SPECIAL_DECLARATION})",
                    (path_key(Path(path).as_posix()),),
                )
            with session.stream(query) as rows:
                for row in rows:
                    owner = _scope_text(row, "assignment_id")
                    if owner in exempt:
                        continue
                    conflicts.extend(
                        matches.conflicts(
                            assignment["id"],
                            [path],
                            owner,
                            [_scope_text(row, "path")],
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

    def _require_quiescent(
        self, session: SqlSession, run_id: str, assignment_id: str
    ) -> None:
        state = session.fetch_one(
            SqlStatement(
                "SELECT 1 FROM execution_state WHERE singleton=1 AND project_id=? AND authority='sql' AND readiness='ready' AND active_coverage='complete'",
                (self.project_id,),
            )
        )
        if state is None:
            raise StartIntentError("worker_quiescence_unknown")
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
