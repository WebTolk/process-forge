"""Atomic internal metadata repository over the existing Database/SqlSession.

Cold construction never initializes/imports/activates. Trusted domain planners
and host authorization remain outside this disconnected storage kernel. The
supported variants edit metadata, ordered members and immutable associations;
bindings, reservations, health and pending-completion proofs remain gated.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from ..database import Database, DatabaseError, SqlSession
from ..sqlite_storage import quote_identifier
from .compact_codec import decode_canonical
from .compact_model import CompactError, JsonValue, ObjectRef
from .import_artifacts import ArtifactRef
from .import_bindings import insert_selection
from .import_continuations import insert_continuations
from .import_records import insert_records
from .import_store import (
    REHEARSAL_FEATURES,
    ArtifactProof,
    CatalogImport,
    HandoffProof,
    ImportCheckpoint,
    RecordProof,
    SelectionProof,
    has_rehearsal,
)
from .mutation_codec import (
    association_history,
    digest,
    document,
    encode,
    link_payload,
    raw_text,
    use_descriptor,
)
from .mutation_model import (
    AcceptedReceipt,
    AssociationMetadata,
    DeliveryState,
    Encoded,
    EntityFileUse,
    EntityKey,
    EntityKind,
    HistoryPage,
    HistoryRecord,
    MutationError,
    MutationPlan,
    MutationResult,
    PreparedObject,
    StoreBinding,
    integer,
    text,
)
from .pinned_state import AssignmentPin, Pin, WorkLink, check_replacement
from .schema import work_schema
from .selection_contract import normalize_objective
from .selection_schema import selection_schema
from .selection_update import (
    Row,
    SelectionUpdater,
    checked_body,
    entity,
    insert,
    member_fields,
    number,
    one,
    rows,
    string,
    write,
)

_SCHEMAS = (work_schema(), selection_schema())


@dataclass(frozen=True, slots=True)
class WorkMembership:
    """One observed Run position, including the member's own recorded status."""

    run_id: str
    ordinal: int
    payload: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class ActiveWorkEntity:
    """Checked current metadata and ordered occurrences for an assignment."""

    key: EntityKey
    revision: int
    source_order: str
    metadata: Mapping[str, JsonValue]
    memberships: tuple[WorkMembership, ...] = ()
    pin: Pin | None = None


@dataclass(frozen=True, slots=True)
class ActiveWorkSnapshot:
    """Independent active sets from one verified project catalog revision."""

    binding: StoreBinding
    catalog_revision: int
    runs: tuple[ActiveWorkEntity, ...]
    assignments: tuple[ActiveWorkEntity, ...]


@dataclass(frozen=True, slots=True)
class RunCounts:
    """Report a bounded selection from one confirmed Work generation."""

    binding: StoreBinding
    in_progress: int
    blocked: int
    complete: bool


@dataclass(frozen=True, slots=True)
class PinnedWorkSnapshot:
    """Return one exact continuation and its Work at a single catalog revision."""

    binding: StoreBinding
    catalog_revision: int
    run_revision: int
    assignment_revision: int
    continuation_revision: int
    pin: AssignmentPin
    run_status: str
    assignment_status: str
    continuation_id: str
    continuation_status: str
    memberships: tuple[WorkMembership, ...]


class SqlWorkRepository:
    """One transaction coordinator; no new connection wrapper or public writer."""

    def __init__(self, database: Database, binding: StoreBinding) -> None:
        """Bind the Work repository to a verified storage identity."""
        if type(binding) is not StoreBinding:
            raise MutationError("mutation_input_invalid")
        identity = database.target.identity
        if (identity.store_id, identity.scope, identity.owner_id) != (
            binding.store_id,
            "project",
            binding.owner_id,
        ) or not binding.project_id:
            raise MutationError("mutation_store_mismatch")
        self._database, self._binding = database, binding

    def _schema(self, sql: SqlSession) -> None:
        for schema in _SCHEMAS:
            actual = one(
                sql,
                "SELECT version,checksum FROM pf_schema_versions WHERE namespace=?",
                (schema.namespace,),
            )
            if actual is None or (actual["version"], actual["checksum"]) != (
                schema.version,
                schema.checksum,
            ):
                raise MutationError("mutation_schema_unsupported")

    def _state(self, sql: SqlSession) -> Row:
        self._schema(sql)
        p = self._binding.project_id
        states = rows(sql, "SELECT * FROM work_state LIMIT 2", ())
        if len(states) != 1:
            raise MutationError("mutation_state_not_ready")
        state = states[0]
        selection = one(sql, "SELECT * FROM work_selection_state WHERE p=?", (p,))
        if (
            number(state, "singleton") != 1
            or state["project_id"] != p
            or state["generation"] != self._binding.generation
            or state["authority"] != "sql"
            or state["readiness"] != "ready"
            or state["active_coverage"] != "complete"
            or number(state, "protocol_version") != 1
            or state["required_features"] not in ("[]", REHEARSAL_FEATURES)
            or selection is None
            or number(selection, "coverage_complete") != 1
            or number(selection, "catalog_revision") != state["catalog_revision"]
        ):
            raise MutationError("mutation_state_not_ready")
        number(state, "generation")
        number(state, "catalog_revision", 1)
        number(state, "next_change_seq", 1)
        return state

    def run_counts(
        self, project_id: str, *, limit: int, deadline: float | None = None
    ) -> RunCounts:
        """Validate only the selected Run rows, without loading their members."""
        if project_id != self._binding.project_id:
            raise MutationError("mutation_store_mismatch")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid run limit")
        with self._database.read(deadline=deadline) as sql:
            self._state(sql)
            selected = rows(
                sql,
                "SELECT * FROM work_entities INDEXED BY work_entity_status "
                "WHERE project_id=? AND kind='run' AND deleted=0 "
                "AND status_raw IN ('blocked','in_progress') "
                "ORDER BY status_raw,entity_id LIMIT ?",
                (project_id, limit + 1),
            )
            counts = {"in_progress": 0, "blocked": 0}
            for row in selected[:limit]:
                self._checked_entity(row, "run")
                counts[string(row, "status_raw")] += 1
            return RunCounts(
                self._binding,
                counts["in_progress"],
                counts["blocked"],
                len(selected) <= limit,
            )

    def active_work(self) -> ActiveWorkSnapshot:
        """Read recognized active metadata under the store's coverage guarantee.

        Unlike the file reader's terminal exclusion, this cannot discover unknown
        statuses or external edits. Membership is checked only for selected tasks.
        """
        from ..process_execution import ACTIVE_ASSIGNMENT_STATUSES, ACTIVE_RUN_STATUSES

        with self._database.read() as sql:
            state = self._state(sql)
            runs = self._active_entities(sql, "run", ACTIVE_RUN_STATUSES)
            verified = {run.key.entity_id: run for run in runs}
            assignments = self._active_entities(
                sql, "assignment", ACTIVE_ASSIGNMENT_STATUSES
            )
            return ActiveWorkSnapshot(
                self._binding,
                number(state, "catalog_revision", 1),
                runs,
                tuple(
                    replace(task, memberships=self._memberships(sql, task, verified))
                    for task in assignments
                ),
            )

    def _active_entities(
        self, sql: SqlSession, kind: Literal["run", "assignment"], statuses: set[str]
    ) -> tuple[ActiveWorkEntity, ...]:
        """Seek only recognized status ranges, then order the selected rows."""
        marks = ",".join("?" for _ in statuses)
        selected = rows(
            sql,
            "SELECT * FROM work_entities INDEXED BY work_entity_status "  # nosec B608
            "WHERE project_id=? AND kind=? AND deleted=0 "
            f"AND status_raw IN ({marks}) ORDER BY source_order,entity_id",
            (self._binding.project_id, kind, *sorted(statuses)),
        )
        return tuple(self._checked_entity(row, kind) for row in selected)

    def _checked_entity(self, row: Row, kind: EntityKind) -> ActiveWorkEntity:
        """Bind decoded metadata to its exact stored identity and generation."""
        from ..process_execution import SAFE_ID_RE

        key = EntityKey(kind, string(row, "entity_id"))
        data, pin = checked_body(row)
        if (
            row["project_id"] != self._binding.project_id
            or row["kind"] != kind
            or number(row, "generation") != self._binding.generation
            or row["integrity"] != "valid"
            or not SAFE_ID_RE.fullmatch(key.entity_id)
            or data.get("id") != key.entity_id
            or (kind == "run" and data.get("run_id", key.entity_id) != key.entity_id)
        ):
            raise MutationError("selection_invariant_failed")
        return ActiveWorkEntity(
            key, number(row, "revision", 1), string(row, "source_order"), data, pin=pin
        )

    def _memberships(
        self,
        sql: SqlSession,
        task: ActiveWorkEntity,
        checked_runs: dict[str, ActiveWorkEntity],
    ) -> tuple[WorkMembership, ...]:
        """Verify every reverse reference, including those from inactive Runs."""
        project = self._binding.project_id
        members = rows(
            sql,
            "SELECT * FROM work_members INDEXED BY work_member_lookup "
            "WHERE project_id=? AND assignment_ref=? ORDER BY run_id,ordinal",
            (project, task.key.entity_id),
        )
        if "run_id" not in task.metadata and not members:
            return ()
        run_id = task.metadata.get("run_id")
        if not isinstance(run_id, str) or not run_id or not members:
            raise MutationError("selection_invariant_failed")
        result = []
        for member in members:
            try:
                raw = decode_canonical(string(member, "member_payload").encode("utf-8"))
            except CompactError:
                raise MutationError("mutation_codec_invalid") from None
            if (
                member["run_id"] != run_id
                or not isinstance(raw, Mapping)
                or raw.get("id") != task.key.entity_id
                or raw.get("run_id", run_id) != run_id
                or raw_text(raw.get("status")) != member["member_status"]
                or (
                    task.pin is not None
                    and "assignment" in raw
                    and raw["assignment"]
                    != f".pf/assignments/{task.key.entity_id}.yaml"
                )
            ):
                raise MutationError("selection_invariant_failed")
            result.append(WorkMembership(run_id, number(member, "ordinal"), raw))

        if run_id not in checked_runs:
            parent = entity(sql, project, EntityKey("run", run_id))
            if parent is None:
                raise MutationError("selection_invariant_failed")
            checked_runs[run_id] = self._checked_entity(parent, "run")
        if (
            isinstance(task.pin, AssignmentPin)
            and task.pin.process != checked_runs[run_id].pin
        ):
            raise MutationError("work_pin_mismatch")
        return tuple(result)

    def _pinned_entity(
        self, sql: SqlSession, kind: EntityKind, ident: str
    ) -> ActiveWorkEntity:
        row = entity(sql, self._binding.project_id, EntityKey(kind, ident))
        if row is None:
            raise MutationError("work_pin_missing")
        item = self._checked_entity(row, kind)
        if item.pin is None:
            raise MutationError("work_pin_unavailable")
        return item

    def pinned_work(
        self, *, run_id: str, assignment_id: str, context_id: str, continuation_id: str
    ) -> PinnedWorkSnapshot:
        """Check exact v2 links without choosing a latest record or granting resume."""
        with self._database.read() as sql:
            state = self._state(sql)
            continuation = self._pinned_entity(sql, "continuation", continuation_id)
            link = continuation.pin
            if (
                not isinstance(link, WorkLink)
                or link.run_id != run_id
                or link.assignment_id != assignment_id
                or link.context_id != context_id
            ):
                raise MutationError("work_pin_mismatch")
            run = self._pinned_entity(sql, "run", run_id)
            task = self._pinned_entity(sql, "assignment", assignment_id)
            if not isinstance(task.pin, AssignmentPin) or task.pin.work != link:
                raise MutationError("work_pin_mismatch")
            return PinnedWorkSnapshot(
                self._binding,
                number(state, "catalog_revision", 1),
                run.revision,
                task.revision,
                continuation.revision,
                task.pin,
                raw_text(run.metadata["status"]),
                raw_text(task.metadata["status"]),
                continuation_id,
                raw_text(continuation.metadata["status"]),
                self._memberships(sql, task, {run_id: run}),
            )

    def _result(self, sql: SqlSession, operation: Row) -> MutationResult:
        state = one(
            sql,
            "SELECT * FROM work_operation_state WHERE project_id=? AND operation_id=?",
            (self._binding.project_id, operation["operation_id"]),
        )
        if state is None:
            raise MutationError("mutation_operation_corrupt")
        # Verify every stored immutable envelope, even if only receipt is returned.
        for version, content, hashed in (
            ("request_version", "request_body", "request_hash"),
            ("accepted_version", "accepted_body", "accepted_hash"),
            ("receipt_version", "receipt", "receipt_hash"),
        ):
            encoded = Encoded(
                string(operation, content).encode("utf-8"),
                number(operation, version, 1),
            )
            if digest(encoded) != operation[hashed]:
                raise MutationError("mutation_operation_corrupt")
        delivery = DeliveryState(
            number(state, "revision", 1),
            cast(Literal["pending", "applied", "blocked"], state["state"]),
            number(state, "pending_steps"),
            string(state, "next_due_at"),
            string(state, "last_error_code"),
        )
        if (delivery.state == "applied") != (delivery.pending_steps == 0):
            raise MutationError("mutation_operation_corrupt")
        return MutationResult(
            "replayed",
            AcceptedReceipt(
                string(operation, "operation_id"),
                number(operation, "accepted_seq", 1),
                Encoded(
                    string(operation, "receipt").encode("utf-8"),
                    number(operation, "receipt_version", 1),
                ),
            ),
            delivery,
        )

    def _request(
        self, sql: SqlSession, kind: str, key: str | None, request: Encoded
    ) -> MutationResult | None:
        if key is None:
            return None
        operation = one(
            sql,
            "SELECT * FROM work_operations WHERE project_id=? AND operation_kind=? AND client_key=?",
            (self._binding.project_id, kind, key),
        )
        if operation is None:
            return None
        # Hash equality is insufficient; compare exact version AND UTF-8 bytes.
        if (
            operation["request_version"] != request.version
            or operation["request_hash"] != digest(request)
            or string(operation, "request_body").encode("utf-8") != request.body
        ):
            raise MutationError("mutation_key_conflict")
        return self._result(sql, operation)

    def lookup_request(
        self, kind: str, key: str | None, request: Encoded
    ) -> MutationResult | None:
        """Exact replay lookup, before today's defaults or stale planning proofs."""
        text(kind, required=True)
        if key is not None:
            text(key)
        if kind != "metadata" or type(request) is not Encoded:
            raise MutationError("mutation_input_invalid")
        with self._database.read() as sql:
            self._state(sql)
            return self._request(sql, kind, key, request)

    def lookup_operation(self, operation_id: str) -> MutationResult | None:
        """Exact operation recovery; never rerun domain selection."""
        text(operation_id, required=True)
        with self._database.read() as sql:
            self._state(sql)
            operation = one(
                sql,
                "SELECT * FROM work_operations WHERE project_id=? AND operation_id=?",
                (self._binding.project_id, operation_id),
            )
            return None if operation is None else self._result(sql, operation)

    def rehearse_import(
        self, source: CatalogImport, *, restored: bool, apply: bool = False
    ) -> str | None:
        """Check or populate an isolated restore under external host admission.

        Only the maintenance owner verifies backup provenance and file identity.
        No schema installation, external callbacks or file reads occur here.
        """
        _, verified = self.rehearse_import_with_version(
            source, restored=restored, apply=apply
        )
        return verified

    def rehearse_import_with_version(
        self, source: CatalogImport, *, restored: bool, apply: bool
    ) -> tuple[int, str | None]:
        """Return the descriptor version and verification hash for this rehearsal."""
        # A committed target can only be reconciled, even on an apply retry.
        write_new = apply and restored
        operation = self._database.transaction if write_new else self._database.read
        with operation() as sql:
            checkpoint = ImportCheckpoint(sql, self._binding, source)
            version, saved = checkpoint.inspect_with_version(restored=restored)
            if saved is not None:
                self._state(sql)
                return version, saved
            if not write_new:
                return version, None
            initial = checkpoint.initialize()
            if initial is not None:
                self._apply(sql, initial, importing=True)
            insert_records(sql, self._binding, source.records)
            insert_continuations(sql, self._binding, source.continuations)
            for pair in source.handoffs:
                insert(sql, "work_handoff_records", pair.row(self._binding))
            for group in source.artifacts:
                for row in group.rows(self._binding):
                    insert(sql, "work_artifact_refs", row)
            for selection in source.selections:
                _, _, seq, _ = source.selection_hashes[selection.session_id]
                insert_selection(sql, self._binding, selection, seq)
            self._state(sql)
            return version, checkpoint.finish()

    def _check_proof(self, proof: RecordProof) -> None:
        if (
            type(proof) is not RecordProof
            or proof.binding != self._binding
            or type(proof.key) is not EntityKey
        ):
            raise MutationError("mutation_store_mismatch")

    def imported_record(self, proof: RecordProof) -> dict[str, Any]:
        """Read one sealed rehearsal record using a host-retained expectation."""
        self._check_proof(proof)
        with self._database.read() as sql:
            return proof.read(sql, self._state(sql))

    def imported_handoff(self, proof: HandoffProof) -> dict[str, Any]:
        """Read a sealed handoff and return pair without evaluating live readiness."""
        if (
            type(proof) is not HandoffProof
            or proof.binding != self._binding
            or type(proof.handoff_id) is not str
        ):
            raise MutationError("mutation_store_mismatch")
        with self._database.read() as sql:
            return proof.read(sql, self._state(sql))

    def imported_artifacts(self, proof: ArtifactProof) -> tuple[ArtifactRef, ...]:
        """Resolve an owner's historical links without accessing their contents."""
        if (
            type(proof) is not ArtifactProof
            or type(proof.owner) not in (RecordProof, HandoffProof)
            or proof.owner.binding != self._binding
        ):
            raise MutationError("mutation_store_mismatch")
        with self._database.read() as sql:
            return proof.read(sql, self._state(sql))

    def imported_selection(self, proof: SelectionProof) -> dict[str, Any]:
        """Check the archived selection and its Work links without resuming."""
        if type(proof) is not SelectionProof:
            raise MutationError("mutation_store_mismatch")
        self._check_proof(proof.record)
        with self._database.read() as sql:
            return proof.read(sql, self._state(sql))

    def _writable(self, sql: SqlSession) -> Row:
        state = self._state(sql)
        if (
            state["required_features"] != "[]"
            or state["migration_id"] is not None
            or state["plan_hash"] is not None
            or has_rehearsal(sql)
            # An archived session selection can outlive the other evidence.
            or one(sql, "SELECT 1 FROM work_bindings LIMIT 1", ()) is not None
        ):
            raise MutationError("work_import_read_only")
        return state

    def apply(self, plan: MutationPlan) -> MutationResult:
        """Accept only after commit; database ambiguity preserves recovery ID."""
        if type(plan) is not MutationPlan:
            raise MutationError("mutation_capability_unsupported")
        if plan.proof.binding is not None and plan.proof.binding != self._binding:
            raise MutationError("mutation_store_mismatch")
        try:
            with self._database.transaction() as sql:
                result = self._apply(sql, plan)
            return result
        except DatabaseError:
            # DatabaseError has no commit/rollback certainty field. Conservatively
            # recover exact identity for all driver/cleanup failures, never retry.
            try:
                with self._database.read() as sql:
                    self._writable(sql)
                    recovered = self._replay(sql, plan)
                if recovered is not None:
                    return recovered
            except (DatabaseError, MutationError):
                pass
            raise MutationError("mutation_outcome_unknown", plan.operation_id) from None

    def _replay(self, sql: SqlSession, plan: MutationPlan) -> MutationResult | None:
        keyed = self._request(sql, plan.operation_kind, plan.client_key, plan.request)
        if keyed is not None:
            return keyed
        operation = one(
            sql,
            "SELECT * FROM work_operations WHERE project_id=? AND operation_id=?",
            (self._binding.project_id, plan.operation_id),
        )
        if operation is None:
            return None
        if (
            operation["operation_kind"] != plan.operation_kind
            or operation["client_key"] != plan.client_key
            or operation["request_version"] != plan.request.version
            or operation["request_hash"] != digest(plan.request)
            or string(operation, "request_body").encode("utf-8") != plan.request.body
        ):
            raise MutationError("mutation_operation_conflict")
        return self._result(sql, operation)

    def _check_links(
        self,
        sql: SqlSession,
        plan: MutationPlan,
        pins: dict[EntityKey, Pin],
        affected: set[str],
    ) -> None:
        """Check edited continuations and both ends of each changed membership."""
        for edit in plan.entities:
            link = pins.get(edit.after.key)
            if not isinstance(link, WorkLink):
                continue
            parent = pins.get(EntityKey("assignment", link.assignment_id))
            if not isinstance(parent, AssignmentPin) or parent.work != link:
                raise MutationError("work_pin_mismatch")
            affected.add(link.assignment_id)

        runs: dict[str, ActiveWorkEntity] = {}
        for ident in affected:
            pin = pins.get(EntityKey("assignment", ident))
            if not isinstance(pin, AssignmentPin):
                continue
            if plan.proof.binding is None:
                raise MutationError("mutation_store_mismatch")
            if EntityKey("run", pin.work.run_id) not in pins:
                raise MutationError("mutation_read_set_incomplete")
            task = self._pinned_entity(sql, "assignment", ident)
            self._memberships(sql, task, runs)

    def _apply(
        self, sql: SqlSession, plan: MutationPlan, *, importing: bool = False
    ) -> MutationResult:
        # Bind every replay to the actual current store before reading receipts.
        # This gate checks storage readiness, never the stale entity/read proof.
        state = self._state(sql) if importing else self._writable(sql)
        replay = self._replay(sql, plan)
        if replay is not None:
            return replay
        p, generation = self._binding.project_id, self._binding.generation
        if plan.proof.catalog_revision != state["catalog_revision"]:
            raise MutationError("mutation_catalog_conflict")
        # This slice has no supported invariant path for these capabilities.
        # Refuse even preexisting records rather than leave their semantics stale.
        for table, column in (
            ("work_scope_reservations", "project_id"),
            ("work_health", "project_id"),
            ("work_valid_pending_edges", "p"),
        ):
            if (
                one(
                    sql,
                    f"SELECT 1 AS present FROM {table} WHERE {column}=? LIMIT 1",  # nosec B608
                    (p,),
                )
                is not None
            ):
                raise MutationError("mutation_capability_unsupported")
        before: dict[EntityKey, Row | None] = {}
        pins: dict[EntityKey, Pin] = {}
        expected = {e.key: e.revision for e in plan.proof.entities}
        for proof in plan.proof.entities:
            current = entity(sql, p, proof.key)
            if (
                (current is None) != (proof.revision is None)
                or current is not None
                and (
                    current["revision"] != proof.revision
                    or current["generation"] != generation
                )
            ):
                raise MutationError("mutation_revision_conflict")
            if current is not None:
                _, pin = checked_body(current)
                if pin is not None:
                    pins[proof.key] = pin
            before[proof.key] = current
        documents = {}
        for edit in plan.entities:
            key = edit.after.key
            data, pin = document(edit.after.payload, key.kind, key.entity_id, p)
            if key in pins:
                check_replacement(pins[key], pin)
            if pin is not None:
                if plan.proof.binding is None:
                    raise MutationError("mutation_store_mismatch")
                if edit.after.integrity != "valid":
                    raise MutationError("work_pin_invalid")
                pins[key] = pin
            documents[key] = data
        objects = {o.object_id: o for o in plan.objects}
        for obj in plan.objects:
            if obj.binding != self._binding:
                raise MutationError("mutation_store_mismatch")
        for use in plan.uses:
            use_obj = objects.get(use.object_id)
            if (
                use.binding != self._binding
                or use_obj is None
                or use.key not in {e.after.key for e in plan.entities}
                or use.revision != (expected.get(use.key) or 0) + 1
            ):
                raise MutationError("mutation_association_invalid")
        if set(objects) != {u.object_id for u in plan.uses}:
            raise MutationError("mutation_association_invalid")
        links = []
        for link_draft in plan.immutable_links:
            if link_draft.use not in plan.uses:
                raise MutationError("mutation_delivery_mismatch")
            payload = link_payload(
                link_draft, objects[link_draft.use.object_id], plan.operation_id
            )
            links.append((link_draft, payload))
        selection = SelectionUpdater(sql, p, plan)
        base = number(state, "next_change_seq", 1)
        end = integer(base + 1 + len(plan.entities) + len(plan.events), 1)
        catalog = integer(number(state, "catalog_revision", 1) + 1, 1)
        # Claim singleton allocation/CAS in the same transaction; no MAX scan.
        write(
            sql,
            "UPDATE work_state SET next_change_seq=?,catalog_revision=? WHERE singleton=1 AND project_id=? AND generation=? AND catalog_revision=? AND next_change_seq=? AND authority='sql' AND readiness='ready' AND active_coverage='complete'",
            (end, catalog, p, generation, state["catalog_revision"], base),
        )
        insert(
            sql,
            "work_operations",
            dict(
                project_id=p,
                operation_id=plan.operation_id,
                operation_kind=plan.operation_kind,
                client_key=plan.client_key,
                request_version=plan.request.version,
                request_hash=digest(plan.request),
                request_body=plan.request.body.decode("utf-8"),
                accepted_version=plan.accepted.version,
                accepted_hash=digest(plan.accepted),
                accepted_body=plan.accepted.body.decode("utf-8"),
                receipt_version=plan.receipt.version,
                receipt=plan.receipt.body.decode("utf-8"),
                receipt_hash=digest(plan.receipt),
                accepted_seq=base,
                origin="legacy_import" if importing else plan.origin,
            ),
        )
        for obj in plan.objects:
            self._object(sql, obj)
        for i, edit in enumerate(plan.entities):
            after = edit.after
            old_revision = expected[after.key]
            revision = integer((old_revision or 0) + 1, 1)
            data = documents[after.key]
            objective = raw_text(data.get("objective"))
            session = data.get("session")
            values: Row = dict(
                revision=revision,
                generation=generation,
                payload_version=after.payload.version,
                payload=after.payload.body.decode("utf-8"),
                payload_hash=digest(after.payload),
                changed_seq=base + 1 + i,
                source_order=after.source_order,
                integrity=after.integrity,
                source_ref=None,
                status_raw=raw_text(data.get("status")),
                objective_raw=objective,
                objective_normalized=normalize_objective(objective),
                created_lex=raw_text(data.get("created_at")),
                updated_lex=raw_text(data.get("updated_at")),
                process_ref=raw_text(data.get("process")),
                context_ref=raw_text(data.get("context_id")),
                session_id=raw_text(session.get("id"))
                if isinstance(session, Mapping)
                else "",
                deleted=0,
            )
            if old_revision is None:
                insert(
                    sql,
                    "work_entities",
                    dict(
                        project_id=p,
                        kind=after.key.kind,
                        entity_id=after.key.entity_id,
                        **values,
                    ),
                )
            else:
                write(
                    sql,
                    "UPDATE work_entities SET "  # nosec B608
                    + ",".join(f"{quote_identifier(key)}=?" for key in values)
                    + " WHERE project_id=? AND kind=? AND entity_id=? AND revision=? AND generation=?",
                    (
                        *values.values(),
                        p,
                        after.key.kind,
                        after.key.entity_id,
                        old_revision,
                        generation,
                    ),
                )
            history = association_history(
                edit.history, tuple(u for u in plan.uses if u.key == after.key)
            )
            insert(
                sql,
                "work_history",
                dict(
                    project_id=p,
                    seq=base + 1 + i,
                    operation_id=plan.operation_id,
                    entity_kind=after.key.kind,
                    entity_id=after.key.entity_id,
                    entity_revision=revision,
                    record_version=history.version,
                    history_kind=edit.history_kind,
                    body=history.body.decode("utf-8"),
                    body_hash=digest(history),
                    occurred_at=edit.occurred_at,
                ),
            )
            if (
                after.key.kind == "assignment"
                and after.key.entity_id == "first-assignment"
            ):
                standalone = one(
                    sql,
                    "SELECT * FROM work_standalone_selection WHERE p=? AND a='first-assignment'",
                    (p,),
                )
                if (standalone is None) != (old_revision is None):
                    raise MutationError("selection_invariant_failed")
                prior = before[after.key]
                if (
                    standalone is not None
                    and prior is not None
                    and (
                        standalone["revision"] != old_revision
                        or standalone["objective_raw"] != prior["objective_raw"]
                        or standalone["status_raw"] != prior["status_raw"]
                        or standalone["process_raw"] != prior["process_ref"]
                    )
                ):
                    raise MutationError("selection_invariant_failed")
                if standalone is None:
                    insert(
                        sql,
                        "work_standalone_selection",
                        dict(
                            p=p,
                            a="first-assignment",
                            objective_raw=objective,
                            status_raw=values["status_raw"],
                            process_raw=values["process_ref"],
                            revision=revision,
                        ),
                    )
                else:
                    write(
                        sql,
                        "UPDATE work_standalone_selection SET objective_raw=?,status_raw=?,process_raw=?,revision=? WHERE p=? AND a='first-assignment' AND revision=?",
                        (
                            objective,
                            values["status_raw"],
                            values["process_ref"],
                            revision,
                            p,
                            old_revision,
                        ),
                    )
        for use in plan.uses:
            insert(
                sql,
                "work_entity_files",
                dict(
                    project_id=p,
                    entity_kind=use.key.kind,
                    entity_id=use.key.entity_id,
                    entity_revision=use.revision,
                    object_id=use.object_id,
                    role=use.role,
                    ordinal=use.ordinal,
                ),
            )
        for change in plan.members:
            old = one(
                sql,
                "SELECT ordinal FROM work_members WHERE project_id=? AND run_id=? AND ordinal=?",
                (p, change.run_id, change.ordinal),
            )
            if change.after is None:
                if old is None:
                    raise MutationError("mutation_member_missing")
                write(
                    sql,
                    "DELETE FROM work_members WHERE project_id=? AND run_id=? AND ordinal=?",
                    (p, change.run_id, change.ordinal),
                )
            else:
                decoded = decode_canonical(change.after.body)
                ref, status = member_fields(decoded)
                if old is None:
                    insert(
                        sql,
                        "work_members",
                        dict(
                            project_id=p,
                            run_id=change.run_id,
                            ordinal=change.ordinal,
                            assignment_ref=ref,
                            member_status=status,
                            member_payload=change.after.body.decode("utf-8"),
                        ),
                    )
                else:
                    write(
                        sql,
                        "UPDATE work_members SET assignment_ref=?,member_status=?,member_payload=? WHERE project_id=? AND run_id=? AND ordinal=?",
                        (
                            ref,
                            status,
                            change.after.body.decode("utf-8"),
                            p,
                            change.run_id,
                            change.ordinal,
                        ),
                    )
        selection.apply()
        if pins:
            self._check_links(sql, plan, pins, selection.affected_assignments)
        for i, event in enumerate(plan.events):
            insert(
                sql,
                "work_events",
                dict(
                    project_id=p,
                    event_id=event.event_id,
                    operation_id=plan.operation_id,
                    ordinal=event.ordinal,
                    event_type=event.event_type,
                    event_version=event.envelope.version,
                    canonical_envelope=event.envelope.body.decode("utf-8"),
                    envelope_hash=digest(event.envelope),
                    change_seq=base + 1 + len(plan.entities) + i,
                ),
            )
        deliveries = list(plan.deliveries)
        for link, payload in links:
            # Keep the legacy inert draft variant closed; association drafts have
            # a separate typed boundary and are persisted only here.
            insert(
                sql,
                "work_outbox",
                dict(
                    project_id=p,
                    step_id=link.step_id,
                    operation_id=plan.operation_id,
                    ordinal=link.ordinal,
                    target_kind="immutable_link",
                    target_key=link.target_key,
                    target_revision=link.use.revision,
                    payload_version=payload.version,
                    payload=payload.body.decode("utf-8"),
                    payload_hash=digest(payload),
                    status="pending",
                    next_due_at=link.due_at,
                    claim_epoch=0,
                    attempt_count=0,
                    last_error_code="",
                ),
            )
        for draft in deliveries:
            insert(
                sql,
                "work_outbox",
                dict(
                    project_id=p,
                    step_id=draft.step_id,
                    operation_id=plan.operation_id,
                    ordinal=draft.ordinal,
                    target_kind=draft.target_kind,
                    target_key=draft.target_key,
                    target_revision=draft.target_revision,
                    payload_version=draft.payload.version,
                    payload=draft.payload.body.decode("utf-8"),
                    payload_hash=digest(draft.payload),
                    status="pending",
                    next_due_at=draft.due_at,
                    claim_epoch=0,
                    attempt_count=0,
                    last_error_code="",
                ),
            )
        due = min(
            [d.due_at for d in plan.deliveries]
            + [d.due_at for d in plan.immutable_links],
            default="",
        )
        pending = len(plan.deliveries) + len(plan.immutable_links)
        insert(
            sql,
            "work_operation_state",
            dict(
                project_id=p,
                operation_id=plan.operation_id,
                revision=1,
                state="pending" if pending else "applied",
                next_due_at=due,
                last_error_code="",
                pending_steps=pending,
            ),
        )
        write(
            sql,
            "UPDATE work_selection_state SET catalog_revision=? WHERE p=? AND catalog_revision=? AND coverage_complete=1",
            (catalog, p, state["catalog_revision"]),
        )
        operation = one(
            sql,
            "SELECT * FROM work_operations WHERE project_id=? AND operation_id=?",
            (p, plan.operation_id),
        )
        if operation is None:
            raise MutationError("mutation_history_corrupt")
        return replace(self._result(sql, operation), acceptance="accepted")

    def _object(self, sql: SqlSession, obj: PreparedObject) -> None:
        values: Row = dict(
            project_id=self._binding.project_id,
            object_id=obj.object_id,
            hash="sha256:" + obj.ref.digest,
            size=obj.ref.size,
            media_type="application/octet-stream",
            ref_version=1,
            relative_path=obj.relative_path,
            role="object",
            immutable=1,
        )
        existing = one(
            sql, "SELECT * FROM work_file_refs WHERE object_id=?", (obj.object_id,)
        )
        locator = one(
            sql,
            "SELECT * FROM work_file_refs WHERE project_id=? AND relative_path=?",
            (self._binding.project_id, obj.relative_path),
        )
        if existing is not None or locator is not None:
            if existing != values or locator != values:
                raise MutationError("mutation_object_conflict")
        else:
            insert(sql, "work_file_refs", values)

    def lookup_association(
        self,
        key: EntityKey,
        revision: int,
        role: str,
        ordinal: int,
    ) -> AssociationMetadata | None:
        """Exact metadata lookup; caller authorizes access, body I/O is separate."""
        if type(key) is not EntityKey:
            raise MutationError("mutation_input_invalid")
        if key.kind == "continuation":
            raise MutationError("mutation_capability_unsupported")
        integer(revision, 1)
        integer(ordinal)
        text(role, required=True)
        with self._database.read() as sql:
            self._state(sql)
            row = one(
                sql,
                "SELECT f.*,h.body AS history_body,h.body_hash AS history_hash,h.record_version "
                "FROM work_entity_files u JOIN work_file_refs f ON f.project_id=u.project_id AND f.object_id=u.object_id "
                "JOIN work_history h ON h.project_id=u.project_id AND h.entity_kind=u.entity_kind AND h.entity_id=u.entity_id AND h.entity_revision=u.entity_revision "
                "WHERE u.project_id=? AND u.entity_kind=? AND u.entity_id=? AND u.entity_revision=? AND u.role=? AND u.ordinal=?",
                (
                    self._binding.project_id,
                    key.kind,
                    key.entity_id,
                    revision,
                    role,
                    ordinal,
                ),
            )
            if row is None:
                return None
            history = Encoded(
                string(row, "history_body").encode("utf-8"),
                number(row, "record_version", 1),
            )
            if digest(history) != row["history_hash"]:
                raise MutationError("mutation_history_corrupt")
            doc = decode_canonical(history.body)
            if (
                not isinstance(doc, Mapping)
                or set(doc) != {"version", "kind", "metadata", "uses"}
                or type(doc["version"]) is not int
                or doc["version"] != 1
                or doc["kind"] != "object_associations"
                or not isinstance(doc["uses"], tuple)
            ):
                raise MutationError("mutation_history_corrupt")
            matches = [
                u
                for u in doc["uses"]
                if isinstance(u, Mapping)
                and u.get("role") == role
                and u.get("ordinal") == ordinal
            ]
            if len(matches) != 1:
                raise MutationError("mutation_history_corrupt")
            desc = matches[0]
            use = EntityFileUse(
                self._binding,
                key,
                revision,
                string(row, "object_id"),
                role,
                ordinal,
                text(desc.get("codec"), required=True),
                text(desc.get("media_type"), required=True),
                text(desc.get("logical_reference")),
                text(desc.get("evidence_status")),
            )
            if encode(desc) != use_descriptor(use):
                raise MutationError("mutation_history_corrupt")
            ref = ObjectRef(
                "sha256",
                string(row, "hash").removeprefix("sha256:"),
                number(row, "size"),
                use.media_type,
                use.codec,
            )
            from .compact_objects import object_relative_path

            path = object_relative_path(ref).as_posix()
            if (
                row["media_type"],
                row["role"],
                row["ref_version"],
                row["immutable"],
                row["relative_path"],
            ) != ("application/octet-stream", "object", 1, 1, path):
                raise MutationError("mutation_object_conflict")
            if string(row, "object_id") != digest(
                encode((self._binding.project_id, path))
            ):
                raise MutationError("mutation_object_conflict")
            return AssociationMetadata(use, ref, path)

    def history(
        self, key: EntityKey, *, after_seq: int = 0, limit: int = 100
    ) -> HistoryPage:
        """Explicit keyset read; ordinary mutation never materializes history."""
        if type(key) is not EntityKey:
            raise MutationError("mutation_input_invalid")
        integer(after_seq)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise MutationError("mutation_input_invalid")
        with self._database.read() as sql:
            self._state(sql)
            found = rows(
                sql,
                "SELECT * FROM work_history WHERE project_id=? AND entity_kind=? AND entity_id=? AND seq>? ORDER BY seq LIMIT ?",
                (
                    self._binding.project_id,
                    key.kind,
                    key.entity_id,
                    after_seq,
                    limit + 1,
                ),
            )
            records = []
            for row in found[:limit]:
                encoded = Encoded(
                    string(row, "body").encode("utf-8"),
                    number(row, "record_version", 1),
                )
                if digest(encoded) != row["body_hash"]:
                    raise MutationError("mutation_history_corrupt")
                records.append(
                    HistoryRecord(
                        number(row, "seq", 1),
                        string(row, "operation_id"),
                        key,
                        number(row, "entity_revision", 1),
                        encoded,
                        string(row, "history_kind"),
                        string(row, "occurred_at"),
                    )
                )
            return HistoryPage(
                tuple(records), records[-1].seq if len(found) > limit else None
            )
