"""Prove a complete B3 projection for one isolated, host-authorized rehearsal."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from types import MappingProxyType
from typing import Any

from ..database import SqlRow, SqlSession, SqlStatement, SqlValue
from .import_artifacts import (
    ARTIFACT_MISMATCH,
    ArtifactGroup,
    ArtifactRef,
    ArtifactSeal,
    artifact_schema,
    read_artifacts,
)
from .import_bindings import SessionSelection, read_selection
from .import_continuations import (
    ContinuationRecord,
    continuation_schema,
    read_continuation,
)
from .import_handoffs import HandoffRecord, handoff_schema, linked_runs, read_handoff
from .import_records import FullRecord, read_record, record_schema
from .mutation_codec import digest, encode, raw_text
from .mutation_model import (
    Encoded,
    EntityEdit,
    EntityKey,
    ExpectedEntity,
    MemberChange,
    MutationError,
    MutationPlan,
    ReadProof,
    StoreBinding,
)
from .pinned_state import WorkLink
from .schema import work_migration_schema, work_schema
from .selection_schema import selection_schema
from .selection_update import (
    Row,
    as_row,
    checked_body,
    contribution,
    edge_facts,
    entity,
    insert,
    member_fields,
    number,
    one,
    rows,
    run_projection,
    string,
    write,
)

SCHEMAS = (
    work_schema(),
    selection_schema(),
    work_migration_schema(),
    record_schema(),
    continuation_schema(),
    handoff_schema(),
    artifact_schema(),
)
# The catalog and its operation keep their durable key. The descriptor version
# identifies the writer contract independently of the catalog layout.
REHEARSAL_ID = "work-catalog-rehearsal-v5"
LEGACY_VERSION = 5
DESCRIPTOR_VERSION = 6
REHEARSAL_FEATURES = '["work-rehearsal-read-only"]'
_DDL = frozenset(statement for schema in SCHEMAS for statement in schema.statements)
_TABLES = frozenset(
    statement.split("(", 1)[0].split()[-1]
    for statement in _DDL
    if statement.startswith("CREATE TABLE ")
)
# Other Work tables must remain empty. All sort keys below are unique.
_ORDER = {
    "work_state": "singleton",
    "work_entities": "project_id,kind,entity_id",
    "work_records": "project_id,kind,entity_id",
    "work_continuation_records": "project_id,continuation_id",
    "work_handoff_records": "project_id,handoff_id",
    "work_artifact_refs": "project_id,owner_kind,owner_id,ordinal",
    "work_bindings": "binding_id",
    "work_members": "project_id,run_id,ordinal",
    "work_history": "seq",
    "work_operations": "operation_id",
    "work_operation_state": "operation_id",
    "work_selection_state": "p",
    "work_run_selection": "p,r",
    "work_selection_edges": "p,r,ordinal",
    "work_standalone_selection": "p,a",
}


def _features(version: int) -> str:
    if type(version) is int:
        if version == DESCRIPTOR_VERSION:
            return REHEARSAL_FEATURES
        if version == LEGACY_VERSION:
            return "[]"
    raise MutationError("work_import_checkpoint_mismatch")


def _work_types(values: Iterable[SqlValue]) -> bool:
    """Work import has no REAL columns. Python otherwise treats 1.0 as 1."""
    return all(type(value) is not float for value in values)


def _same_rows(actual: tuple[Row, ...], expected: tuple[Row, ...]) -> bool:
    return actual == expected and all(_work_types(row.values()) for row in actual)


def _projection_hash(payload_hash: str, sequence: int, order: str) -> str:
    """Bind the compact payload and the ordering fields outside that payload."""
    data = json.dumps((payload_hash, sequence, order)).encode("ascii")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _current_projection(row: Row, binding: StoreBinding) -> str:
    if (
        not _work_types(row.values())
        or row["generation"] != binding.generation
        or row["revision"] != 1
        or row["integrity"] != "valid"
    ):
        raise MutationError("work_import_projection_mismatch")
    return _projection_hash(
        string(row, "payload_hash"),
        number(row, "changed_seq"),
        string(row, "source_order"),
    )


def _member_hash(ordinal: int, status: str, payload: str) -> str:
    data = json.dumps((ordinal, status, payload)).encode("ascii")
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class SelectionLink:
    """Independent expectations for a pinned assignment's only occurrence."""

    run: str
    assignment: str
    member: str

    def verify(self, sql: SqlSession, binding: StoreBinding, work: WorkLink) -> None:
        """Check exact parent projections and bound the reverse lookup to two rows."""
        for key, expected in (
            (EntityKey("run", work.run_id), self.run),
            (EntityKey("assignment", work.assignment_id), self.assignment),
        ):
            current = entity(sql, binding.project_id, key)
            if current is None or _current_projection(current, binding) != expected:
                raise MutationError("work_import_projection_mismatch")
            checked_body(current)
        members = rows(
            sql,
            "SELECT * FROM work_members INDEXED BY work_member_lookup "
            "WHERE project_id=? AND assignment_ref=? LIMIT 2",
            (binding.project_id, work.assignment_id),
        )
        if len(members) != 1 or members[0]["run_id"] != work.run_id:
            raise MutationError("work_import_membership_mismatch")
        row = members[0]
        if (
            row["run_kind"] != "run"
            or _member_hash(
                number(row, "ordinal"),
                string(row, "member_status"),
                string(row, "member_payload"),
            )
            != self.member
        ):
            raise MutationError("work_import_membership_mismatch")


def _selection_members(
    selections: tuple[SessionSelection, ...], members: tuple[MemberChange, ...]
) -> dict[str, str]:
    """Ordinary B3 positions can repeat. Explicit selections require pinned Work."""
    wanted = {selection.work.assignment_id for selection in selections}
    hashes: dict[str, str] = {}
    if not wanted:
        return hashes
    for member in members:
        if member.after is None:
            raise MutationError("work_import_membership_mismatch")
        task, status = member_fields(_prepared(member.after))
        if task not in wanted:
            continue
        if task in hashes:
            raise MutationError("work_import_membership_mismatch")
        hashes[task] = _member_hash(
            member.ordinal, status, member.after.body.decode("utf-8")
        )
    return hashes


@dataclass(frozen=True)
class CatalogImport:
    """Hold the complete records and their derived edits, with no executable grant."""

    descriptor: str
    manifest: str
    entities: tuple[EntityEdit, ...] = field(repr=False)
    members: tuple[MemberChange, ...] = field(repr=False)
    records: tuple[FullRecord, ...] = field(repr=False)
    continuations: tuple[ContinuationRecord, ...] = field(repr=False)
    selections: tuple[SessionSelection, ...] = field(repr=False)
    handoffs: tuple[HandoffRecord, ...] = field(repr=False)
    artifacts: tuple[ArtifactGroup, ...] = field(repr=False)
    protected_descriptor: str = field(init=False)
    artifact_seals: Mapping[tuple[str, str], ArtifactSeal] = field(
        init=False, repr=False, compare=False
    )
    handoff_hashes: Mapping[str, tuple[str, tuple[str, ...]]] = field(
        init=False, repr=False, compare=False
    )
    record_hashes: Mapping[EntityKey, tuple[str, str | None]] = field(
        init=False, repr=False, compare=False
    )
    selection_hashes: Mapping[str, tuple[EntityKey, str, int, SelectionLink]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Bind each document to its projection, except explicitly unbound v1."""
        complete = {record.key: record.body_hash for record in self.records}
        result: dict[EntityKey, tuple[str, str | None]] = {}
        sequences: dict[str, int] = {}
        for record in self.continuations:
            if record.schema_version == 1:
                result[record.key] = (record.body_hash, None)
            else:
                complete[record.key] = record.body_hash
        for seq, edit in enumerate(self.entities, start=2):
            after = edit.after
            body = complete.pop(after.key, None)
            if body is None or after.key in result:
                raise MutationError("work_import_incomplete")
            projection = _projection_hash(
                digest(after.payload), seq, after.source_order
            )
            result[after.key] = (body, projection)
            if after.key.kind == "continuation":
                sequences[after.key.entity_id] = seq
        if complete or len(result) != len(self.records) + len(self.continuations):
            raise MutationError("work_import_incomplete")
        selections: dict[str, tuple[EntityKey, str, int, SelectionLink]] = {}
        occurrences = _selection_members(self.selections, self.members)
        for selection in self.selections:
            ident = selection.continuation_id
            if ident not in sequences or selection.session_id in selections:
                raise MutationError("work_import_selection_mismatch")
            work = selection.work
            run_hash = result[EntityKey("run", work.run_id)][1]
            task_hash = result[EntityKey("assignment", work.assignment_id)][1]
            if (
                run_hash is None
                or task_hash is None
                or work.assignment_id not in occurrences
            ):
                raise MutationError("work_import_membership_mismatch")
            selections[selection.session_id] = (
                EntityKey("continuation", ident),
                selection.body_hash,
                sequences[ident],
                SelectionLink(run_hash, task_hash, occurrences[work.assignment_id]),
            )
        handoffs = {}
        for pair in self.handoffs:
            target = pair.target_run_id
            if pair.handoff_id in handoffs or (
                target is not None and EntityKey("run", target) not in result
            ):
                raise MutationError("work_import_handoff_invalid")
            handoffs[pair.handoff_id] = (pair.body_hash, pair.run_ids)
        owners: dict[tuple[str, str], str] = {
            (key.kind, key.entity_id): value[0]
            for key, value in result.items()
            if key.kind != "continuation"
        }
        owners.update({("handoff", key): value[0] for key, value in handoffs.items()})
        seals = {}
        for group in self.artifacts:
            identity = (group.kind, group.owner_id)
            if owners.pop(identity, None) != group.owner_hash:
                raise MutationError(ARTIFACT_MISMATCH)
            seals[identity] = group.seal()
        if owners:
            raise MutationError(ARTIFACT_MISMATCH)
        object.__setattr__(self, "artifact_seals", MappingProxyType(seals))
        object.__setattr__(self, "handoff_hashes", MappingProxyType(handoffs))
        object.__setattr__(self, "record_hashes", MappingProxyType(result))
        object.__setattr__(self, "selection_hashes", MappingProxyType(selections))
        # Pin the writer contract once, outside the target transaction. The
        # original descriptor still identifies the same kit for v5 readback.
        protected = encode(
            {
                "descriptor": self.descriptor,
                "version": DESCRIPTOR_VERSION,
                "required_features": REHEARSAL_FEATURES,
            }
        )
        object.__setattr__(self, "protected_descriptor", digest(protected))

    @property
    def artifact_count(self) -> int:
        """Count occurrences, including repeats, without counting empty owners."""
        return sum(seal.count for seal in self.artifact_seals.values())

    def operation_payloads(self) -> tuple[Encoded, Encoded]:
        """Bind the import request and its receipt to this exact catalog."""
        return self._payloads(self.protected_descriptor)

    def _payloads(self, descriptor: str) -> tuple[Encoded, Encoded]:
        return (
            encode({"descriptor": descriptor, "manifest": self.manifest}),
            encode(
                {
                    "entities": len(self.entities),
                    "members": len(self.members),
                    "continuations": len(self.continuations),
                    "selections": len(self.selections),
                    "handoffs": len(self.handoffs),
                    "artifacts": self.artifact_count,
                }
            ),
        )


def has_rehearsal(sql: SqlSession) -> bool:
    """Fence a damaged restore while any independent rehearsal marker remains."""
    # The operation primary key survives losing even the checkpoint and bodies.
    # An ordinary client can reuse the ID, but cannot claim the import origin.
    # Keep both storage classes searchable by the unmodified primary key.
    keys = (
        "work-catalog-rehearsal-v1",
        "work-catalog-rehearsal-v2",
        "work-catalog-rehearsal-v3",
        "work-catalog-rehearsal-v4",
        REHEARSAL_ID,
    )
    if (
        one(
            sql,
            "SELECT 1 FROM work_operations WHERE operation_id IN (?,?,?,?,?,"
            "CAST(? AS BLOB),CAST(? AS BLOB),CAST(? AS BLOB),"
            "CAST(? AS BLOB),CAST(? AS BLOB)) "
            "AND origin='legacy_import' LIMIT 1",
            keys + keys,
        )
        is not None
    ):
        return True
    # Ordinary B3 stores can omit the import namespaces. Any legacy receipt or
    # surviving full record keeps the compact-only writer out of this store.
    tables = (
        "work_migrations",
        "work_records",
        "work_continuation_records",
        "work_handoff_records",
        "work_artifact_refs",
    )
    existing = {
        row["name"]
        for row in rows(
            sql,
            "SELECT lower(name) AS name FROM sqlite_master "
            "WHERE type='table' AND name COLLATE NOCASE IN (?,?,?,?,?)",
            tables,
        )
    }
    return any(
        name in existing and one(sql, f"SELECT 1 FROM {name} LIMIT 1", ()) is not None  # nosec B608
        for name in tables
    )


def _prepared(value: Encoded) -> dict[str, Any]:
    """Read an immutable input already validated as CJ1 by Encoded.__post_init__.

    Never use this for files or database rows. Stored entities still pass
    checked_body and member payloads must match the prepared bytes exactly.
    """
    data = json.loads(value.body)
    if not isinstance(data, dict):
        raise MutationError("work_import_projection_mismatch")
    return data


def _expect_row(
    stored: Iterator[SqlRow],
    expected: Row,
    *,
    mismatch: str = "work_import_selection_mismatch",
) -> None:
    row = next(stored, None)
    if row is None or not _work_types(row.values) or as_row(row) != expected:
        raise MutationError(mismatch)


def _require_empty(sql: SqlSession, tables: set[str] | frozenset[str]) -> None:
    for name in sorted(tables):
        # Names come exclusively from the compiled Work definitions.
        if one(sql, f"SELECT 1 FROM {name} LIMIT 1", ()) is not None:  # nosec B608
            raise MutationError("work_import_target_occupied")


def _schema(sql: SqlSession) -> None:
    for definition in SCHEMAS:
        row = one(
            sql,
            "SELECT version,checksum FROM pf_schema_versions WHERE namespace=?",
            (definition.namespace,),
        )
        if (
            row is None
            or not _work_types(row.values())
            or row != {"version": definition.version, "checksum": definition.checksum}
        ):
            raise MutationError("mutation_schema_unsupported")
    objects = rows(
        sql,
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND "
        "(lower(tbl_name) GLOB 'work_*' OR lower(name) GLOB 'work_*')",
        (),
    )
    if {row["sql"] for row in objects} != _DDL:
        raise MutationError("mutation_schema_unsupported")


def _fingerprint(sql: SqlSession) -> str:
    """Cover every stored value, including derived selection and receipt state."""
    _require_empty(sql, _TABLES.difference(_ORDER, {"work_migrations"}))
    result = hashlib.sha256()
    for name, key in _ORDER.items():
        result.update(name.encode("ascii") + b"\n")
        statement = SqlStatement(f"SELECT * FROM {name} ORDER BY {key}")  # nosec B608
        with sql.stream(statement) as stream:
            for row in stream:
                result.update(json.dumps(row.values, allow_nan=False).encode("ascii"))
                result.update(b"\n")
    return "sha256:" + result.hexdigest()


def _receipt(
    binding: StoreBinding,
    descriptor: str,
    manifest: str,
    entities: int,
    members: int,
    fingerprint: str,
    version: int,
) -> Row:
    return dict(
        project_id=binding.project_id,
        migration_id=REHEARSAL_ID,
        descriptor_version=version,
        descriptor_hash=descriptor,
        source_manifest_hash=manifest,
        source_generation=binding.generation,
        target_namespace_version=SCHEMAS[0].version,
        phase="verified",
        cursor="complete",
        imported_units=entities,
        high_water=str(members),
        verification_hash=fingerprint,
        revision=1,
        last_error_code="",
    )


def _state(binding: StoreBinding, descriptor: str, entities: int, version: int) -> Row:
    populated = bool(entities)
    return dict(
        project_id=binding.project_id,
        singleton=1,
        authority="sql",
        readiness="ready",
        generation=binding.generation,
        catalog_revision=2 if populated else 1,
        next_change_seq=entities + 2 if populated else 1,
        active_coverage="complete",
        protocol_version=1,
        required_features=_features(version),
        migration_id=REHEARSAL_ID,
        plan_hash=descriptor,
    )


def _check_seal(sql: SqlSession, state: Row, proof: RecordProof | HandoffProof) -> None:
    """Compare the local checkpoint with the host's independently retained seal."""
    _schema(sql)
    expected = _receipt(
        proof.binding,
        proof.descriptor,
        proof.manifest,
        proof.entities,
        proof.members,
        proof.verification_hash,
        proof.descriptor_version,
    )
    expected_state = _state(
        proof.binding, proof.descriptor, proof.entities, proof.descriptor_version
    )
    if not _same_rows((state,), (expected_state,)) or not _same_rows(
        rows(sql, "SELECT * FROM work_migrations LIMIT 2", ()), (expected,)
    ):
        raise MutationError("work_import_checkpoint_mismatch")


@dataclass(frozen=True)
class RecordProof:
    """Host-retained expectations for one read. No authority or document bytes."""

    binding: StoreBinding
    key: EntityKey
    descriptor: str
    manifest: str
    verification_hash: str
    body_hash: str
    projection_hash: str | None
    entities: int
    members: int
    descriptor_version: int = LEGACY_VERSION

    def read(
        self, sql: SqlSession, state: Row, *, sequence: int | None = None
    ) -> dict[str, Any]:
        """Check the local seal and the requested pair, not the entire history."""
        _check_seal(sql, state, self)
        if self.key.kind not in ("run", "assignment", "continuation"):
            raise MutationError("work_import_checkpoint_mismatch")
        current = entity(sql, self.binding.project_id, self.key)
        record: FullRecord | ContinuationRecord
        if self.key.kind == "continuation":
            record = read_continuation(sql, self.binding, self.key)
        else:
            record = read_record(sql, self.binding, self.key)
        if record.body_hash != self.body_hash:
            raise MutationError("work_import_record_mismatch")
        data = record.unpack()
        if isinstance(record, ContinuationRecord) and record.schema_version == 1:
            if (
                current is not None
                or self.projection_hash is not None
                or sequence is not None
            ):
                raise MutationError("work_import_projection_mismatch")
            return data
        if (
            current is None
            or (sequence is not None and current["changed_seq"] != sequence)
            or _current_projection(current, self.binding) != self.projection_hash
        ):
            raise MutationError("work_import_projection_mismatch")
        projection, _ = checked_body(current)
        if self.key.kind == "continuation" and any(
            data.get(key) != value for key, value in projection.items()
        ):
            raise MutationError("work_import_projection_mismatch")
        return data


@dataclass(frozen=True)
class HandoffProof:
    """Pin one pair, including the Run records that existed at import."""

    binding: StoreBinding
    handoff_id: str
    descriptor: str
    manifest: str
    verification_hash: str
    entities: int
    members: int
    body_hash: str
    runs: tuple[tuple[str, RecordProof | None], ...]
    descriptor_version: int = LEGACY_VERSION

    def read(self, sql: SqlSession, state: Row) -> dict[str, Any]:
        """Resolve explicit links under the same snapshot, without issuing a lease."""
        _check_seal(sql, state, self)
        pair = read_handoff(sql, self.binding, self.handoff_id, self.body_hash)
        handoff = pair["handoff"]
        target = handoff.get("target", {}).get("run_id")
        if tuple(key for key, _ in self.runs) != linked_runs(handoff):
            raise MutationError("work_import_record_mismatch")
        for run_id, proof in self.runs:
            key = EntityKey("run", run_id)
            if proof is None:
                if (
                    run_id == target
                    or entity(sql, self.binding.project_id, key) is not None
                    or one(
                        sql,
                        "SELECT 1 FROM work_records WHERE project_id=? "
                        "AND kind='run' AND entity_id=?",
                        (self.binding.project_id, run_id),
                    )
                    is not None
                ):
                    raise MutationError("work_import_record_mismatch")
                continue
            if (
                type(proof) is not RecordProof
                or proof.binding != self.binding
                or proof.key != key
            ):
                raise MutationError("work_import_record_mismatch")
            proof.read(sql, state)
        return pair


@dataclass(frozen=True)
class ArtifactProof:
    """Bind the host's ordered artifact seal to one specific document proof."""

    owner: RecordProof | HandoffProof
    seal: ArtifactSeal

    def read(self, sql: SqlSession, state: Row) -> tuple[ArtifactRef, ...]:
        """Verify the owner and all of its positions under one read snapshot."""
        owner = self.owner
        if type(owner) is HandoffProof:
            kind, identifier = "handoff", owner.handoff_id
        elif (
            type(owner) is RecordProof
            and type(owner.key) is EntityKey
            and owner.key.kind in ("run", "assignment")
        ):
            kind, identifier = owner.key.kind, owner.key.entity_id
        else:
            raise MutationError(ARTIFACT_MISMATCH)
        if (
            type(identifier) is not str
            or type(self.seal) is not ArtifactSeal
            or type(self.seal.count) is not int
            or self.seal.count < 0
        ):
            raise MutationError(ARTIFACT_MISMATCH)
        owner.read(sql, state)
        return read_artifacts(
            sql, owner.binding, kind, identifier, owner.body_hash, self.seal
        )


@dataclass(frozen=True)
class SelectionProof:
    """Pin one explicit session selection to the resumed record it selected."""

    session_id: str = field(repr=False)
    record: RecordProof
    body_hash: str
    sequence: int
    link: SelectionLink

    def read(self, sql: SqlSession, state: Row) -> dict[str, Any]:
        """Verify both halves of the original resume in one SQL snapshot."""
        if (
            self.record.key.kind != "continuation"
            or type(self.sequence) is not int
            or type(self.link) is not SelectionLink
        ):
            raise MutationError("work_import_selection_mismatch")
        target = self.record.read(sql, state, sequence=self.sequence)
        stored = read_selection(
            sql, self.record.binding, self.session_id, self.sequence
        )
        selection = stored.unpack()
        if (
            stored.body_hash != self.body_hash
            or stored.continuation_id != target["id"]
            or target["status"] != "resumed"
            or selection["work"] != target["work"]
        ):
            raise MutationError("work_import_selection_mismatch")
        self.link.verify(sql, self.record.binding, stored.work)
        return selection


@dataclass(frozen=True)
class ImportCheckpoint:
    """Pair one transaction's catalog projection with its durable verification."""

    sql: SqlSession
    binding: StoreBinding
    source: CatalogImport
    descriptor_version: int = DESCRIPTOR_VERSION

    @property
    def _descriptor(self) -> str:
        if self.descriptor_version == LEGACY_VERSION:
            return self.source.descriptor
        return self.source.protected_descriptor

    def inspect(self, *, restored: bool) -> str | None:
        """Require a byte-verified fresh restore or one exact completed import."""
        _, verified = self.inspect_with_version(restored=restored)
        return verified

    def inspect_with_version(self, *, restored: bool) -> tuple[int, str | None]:
        """Resolve the descriptor version and verification hash in one snapshot."""
        _schema(self.sql)
        saved = rows(self.sql, "SELECT * FROM work_migrations LIMIT 2", ())
        if not saved:
            _require_empty(self.sql, _TABLES)
            if not restored:
                raise MutationError("work_import_restore_mismatch")
            return DESCRIPTOR_VERSION, None
        # A version selects the expected values, never permission to write.
        version = saved[0]["descriptor_version"]
        if len(saved) != 1 or type(version) is not int:
            raise MutationError("work_import_checkpoint_mismatch")
        checkpoint = replace(self, descriptor_version=version)
        fingerprint = checkpoint._verify()
        if not _same_rows(saved, (checkpoint._receipt(fingerprint),)):
            raise MutationError("work_import_checkpoint_mismatch")
        return version, fingerprint

    def initialize(self) -> MutationPlan | None:
        """Seed the isolated catalog, including the valid empty catalog case."""
        if (
            type(self.descriptor_version) is not int
            or self.descriptor_version != DESCRIPTOR_VERSION
        ):
            raise MutationError("work_import_plan_mismatch")
        binding, source = self.binding, self.source
        insert(
            self.sql,
            "work_state",
            _state(binding, self._descriptor, 0, self.descriptor_version),
        )
        write(
            self.sql,
            "INSERT INTO work_selection_state VALUES(?,1,1)",
            (binding.project_id,),
        )
        if not source.entities:
            return None
        request, receipt = source.operation_payloads()
        return MutationPlan(
            REHEARSAL_ID,
            None,
            request,
            request,
            receipt,
            ReadProof(
                1,
                tuple(ExpectedEntity(edit.after.key, None) for edit in source.entities),
                binding,
            ),
            source.entities,
            source.members,
        )

    def finish(self) -> str:
        """Seal the verified rows in their original transaction."""
        fingerprint = self._verify()
        insert(self.sql, "work_migrations", self._receipt(fingerprint))
        return fingerprint

    def _receipt(self, fingerprint: str) -> Row:
        return _receipt(
            self.binding,
            self._descriptor,
            self.source.manifest,
            len(self.source.entities),
            len(self.source.members),
            fingerprint,
            self.descriptor_version,
        )

    def _verify_operation(self) -> None:
        """Check the sequence, read-only markers and single applied import."""
        populated = bool(self.source.entities)
        expected = _state(
            self.binding,
            self._descriptor,
            len(self.source.entities),
            self.descriptor_version,
        )
        if not _same_rows(
            rows(self.sql, "SELECT * FROM work_state LIMIT 2", ()), (expected,)
        ):
            raise MutationError("work_import_checkpoint_mismatch")
        if not populated:
            _require_empty(self.sql, {"work_operations", "work_operation_state"})
            return
        request, receipt = self.source._payloads(self._descriptor)
        request_hash = digest(request)
        request_body = request.body.decode("utf-8")
        operation: Row = dict(
            project_id=self.binding.project_id,
            operation_id=REHEARSAL_ID,
            operation_kind="metadata",
            client_key=None,
            request_version=request.version,
            request_hash=request_hash,
            request_body=request_body,
            accepted_version=request.version,
            accepted_hash=request_hash,
            accepted_body=request_body,
            receipt_version=receipt.version,
            receipt=receipt.body.decode("utf-8"),
            receipt_hash=digest(receipt),
            accepted_seq=1,
            origin="legacy_import",
        )
        state: Row = dict(
            project_id=self.binding.project_id,
            operation_id=REHEARSAL_ID,
            revision=1,
            state="applied",
            next_due_at="",
            last_error_code="",
            pending_steps=0,
        )
        operations = rows(self.sql, "SELECT * FROM work_operations LIMIT 2", ())
        states = rows(self.sql, "SELECT * FROM work_operation_state LIMIT 2", ())
        if not _same_rows(operations, (operation,)) or not _same_rows(states, (state,)):
            raise MutationError("work_import_checkpoint_mismatch")

    def _verify(self) -> str:
        """Compare every primary value with the prepared input before sealing."""
        self._verify_operation()
        edits = self.source.entities
        current = SqlStatement("SELECT * FROM work_entities ORDER BY changed_seq")
        with self.sql.stream(current) as entities:
            for seq, (edit, row) in enumerate(zip_longest(edits, entities), start=2):
                if edit is None or row is None:
                    raise MutationError("work_import_incomplete")
                entity = as_row(row)
                after = edit.after
                if (
                    not _work_types(row.values)
                    or entity["project_id"] != self.binding.project_id
                    or entity["generation"] != self.binding.generation
                    or entity["changed_seq"] != seq
                    or entity["revision"] != 1
                    or entity["integrity"] != after.integrity
                    or entity["payload_version"] != after.payload.version
                    or entity["kind"] != after.key.kind
                    or entity["entity_id"] != after.key.entity_id
                    or entity["source_order"] != after.source_order
                    or entity["payload"] != after.payload.body.decode("utf-8")
                ):
                    raise MutationError("work_import_projection_mismatch")
                checked_body(entity)
        history = SqlStatement("SELECT * FROM work_history ORDER BY seq")
        with self.sql.stream(history) as events:
            for seq, (edit, event) in enumerate(zip_longest(edits, events), start=2):
                if edit is None or event is None:
                    raise MutationError("work_import_incomplete")
                if (
                    not _work_types(event.values)
                    or event["project_id"] != self.binding.project_id
                    or event["seq"] != seq
                    or event["operation_id"] != REHEARSAL_ID
                    or event["entity_revision"] != 1
                    or event["record_version"] != edit.history.version
                    or event["history_kind"] != edit.history_kind
                    or event["occurred_at"] != edit.occurred_at
                    or event["entity_kind"] != edit.after.key.kind
                    or event["entity_id"] != edit.after.key.entity_id
                    or event["body_hash"] != digest(edit.history)
                    or event["body"] != edit.history.body.decode("utf-8")
                ):
                    raise MutationError("work_import_projection_mismatch")
        self._verify_records()
        self._verify_artifacts()
        self._verify_selection()
        return _fingerprint(self.sql)

    def _verify_artifacts(self) -> None:
        """Compare every occurrence to frozen inputs, even after a lost reply."""
        statement = SqlStatement(
            "SELECT * FROM work_artifact_refs "
            "ORDER BY project_id,owner_kind,owner_id,ordinal"
        )
        with self.sql.stream(statement) as stored:
            for group in sorted(
                self.source.artifacts, key=lambda group: (group.kind, group.owner_id)
            ):
                for row in group.rows(self.binding):
                    _expect_row(stored, row, mismatch=ARTIFACT_MISMATCH)
            if next(stored, None) is not None:
                raise MutationError(ARTIFACT_MISMATCH)

    def _verify_records(self) -> None:
        """Compare every full body in bounded reads, including unexpected rows."""
        statement = SqlStatement(
            "SELECT * FROM work_records ORDER BY project_id,kind,entity_id"
        )
        ordered = sorted(
            self.source.records,
            key=lambda record: (record.key.kind, record.key.entity_id),
        )
        with self.sql.stream(statement) as stored:
            for record in ordered:
                _expect_row(
                    stored,
                    dict(
                        project_id=self.binding.project_id,
                        kind=record.key.kind,
                        entity_id=record.key.entity_id,
                        generation=self.binding.generation,
                        record_version=1,
                        body=record.body,
                        body_hash=record.body_hash,
                    ),
                    mismatch="work_import_record_mismatch",
                )
            if next(stored, None) is not None:
                raise MutationError("work_import_record_mismatch")

        continuations = SqlStatement(
            "SELECT * FROM work_continuation_records ORDER BY project_id,continuation_id"
        )
        with self.sql.stream(continuations) as stored:
            for continuation in sorted(
                self.source.continuations, key=lambda item: item.key.entity_id
            ):
                _expect_row(
                    stored,
                    continuation.row(self.binding),
                    mismatch="work_import_record_mismatch",
                )
            if next(stored, None) is not None:
                raise MutationError("work_import_record_mismatch")
        handoffs = SqlStatement(
            "SELECT * FROM work_handoff_records ORDER BY project_id,handoff_id"
        )
        with self.sql.stream(handoffs) as stored:
            for pair in sorted(self.source.handoffs, key=lambda item: item.handoff_id):
                _expect_row(
                    stored,
                    pair.row(self.binding),
                    mismatch="work_import_record_mismatch",
                )
            if next(stored, None) is not None:
                raise MutationError("work_import_record_mismatch")
        bindings = SqlStatement("SELECT * FROM work_bindings ORDER BY binding_id")
        with self.sql.stream(bindings) as stored:
            for selection in sorted(
                self.source.selections, key=lambda item: item.binding_id
            ):
                _, _, seq, _ = self.source.selection_hashes[selection.session_id]
                _expect_row(stored, selection.row(self.binding, seq))
            if next(stored, None) is not None:
                raise MutationError("work_import_selection_mismatch")

    def _member(
        self, member: MemberChange, position: SqlRow | None
    ) -> tuple[str, dict[str, Any]]:
        if member.after is None or position is None:
            raise MutationError("work_import_membership_mismatch")
        raw = _prepared(member.after)
        ref, status = member_fields(raw)
        if (
            not _work_types(position.values)
            or position["project_id"] != self.binding.project_id
            or position["run_kind"] != "run"
            or position["assignment_ref"] != ref
            or position["member_status"] != status
            or position["run_id"] != member.run_id
            or position["ordinal"] != member.ordinal
            or position["member_payload"] != member.after.body.decode("utf-8")
        ):
            raise MutationError("work_import_membership_mismatch")
        return ref, raw

    def _verify_selection(self) -> None:
        """Rebuild expected selection rows from the prepared input, one Run at a time."""
        p = self.binding.project_id
        revision = 2 if self.source.entities else 1
        if not _same_rows(
            rows(self.sql, "SELECT * FROM work_selection_state LIMIT 2", ()),
            (dict(p=p, catalog_revision=revision, coverage_complete=1),),
        ):
            raise MutationError("work_import_selection_mismatch")
        # Index references to the original bytes, not a second decoded catalog.
        tasks = {
            edit.after.key.entity_id: edit.after.payload
            for edit in self.source.entities
            if edit.after.key.kind == "assignment"
        }
        installer = tasks.get("first-assignment")
        standalone: tuple[Row, ...] = ()
        if installer is not None:
            data = _prepared(installer)
            standalone = (
                dict(
                    p=p,
                    a="first-assignment",
                    objective_raw=raw_text(data.get("objective")),
                    status_raw=raw_text(data.get("status")),
                    process_raw=raw_text(data.get("process")),
                    revision=1,
                ),
            )
        if not _same_rows(
            rows(self.sql, "SELECT * FROM work_standalone_selection LIMIT 2", ()),
            standalone,
        ):
            raise MutationError("work_import_selection_mismatch")

        occurrences = SqlStatement(
            "SELECT * FROM work_members ORDER BY project_id,run_id,ordinal"
        )
        summaries = SqlStatement("SELECT * FROM work_run_selection ORDER BY p,r")
        positions = SqlStatement(
            "SELECT * FROM work_selection_edges ORDER BY p,r,ordinal"
        )
        # WorkCatalog emits Runs and their occurrences in primary-key order.
        members = iter(self.source.members)
        member = next(members, None)
        with (
            self.sql.stream(occurrences) as stored,
            self.sql.stream(summaries) as runs,
            self.sql.stream(positions) as edges,
        ):
            for edit in self.source.entities:
                run = edit.after
                if run.key.kind != "run":
                    continue
                r = run.key.entity_id
                counts = list(contribution(None))
                if member is None or member.run_id != r:
                    empty = edge_facts(p, r, -1, None, {})
                    _expect_row(edges, dict(empty, revision=1))
                    counts = list(contribution(empty))
                while member is not None and member.run_id == r:
                    ref, raw = self._member(member, next(stored, None))
                    task = _prepared(tasks[ref])
                    edge = edge_facts(p, r, member.ordinal, raw, task)
                    _expect_row(edges, dict(edge, revision=1))
                    for i, count in enumerate(contribution(edge)):
                        counts[i] += count
                    member = next(members, None)
                facts = run_projection(_prepared(run.payload), run.source_order, counts)
                _expect_row(runs, dict(p=p, r=r, **facts))
            if member is not None or next(stored, None) is not None:
                raise MutationError("work_import_membership_mismatch")
            if next(runs, None) is not None or next(edges, None) is not None:
                raise MutationError("work_import_selection_mismatch")
