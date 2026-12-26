"""Prove a complete B3 projection for one isolated, host-authorized rehearsal."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import zip_longest
from types import MappingProxyType
from typing import Any

from ..database import SqlRow, SqlSession, SqlStatement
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

SCHEMAS = (work_schema(), selection_schema(), work_migration_schema(), record_schema())
REHEARSAL_ID = "work-catalog-rehearsal-v2"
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
    "work_members": "project_id,run_id,ordinal",
    "work_history": "seq",
    "work_operations": "operation_id",
    "work_operation_state": "operation_id",
    "work_selection_state": "p",
    "work_run_selection": "p,r",
    "work_selection_edges": "p,r,ordinal",
    "work_standalone_selection": "p,a",
}


def _projection_hash(payload_hash: str, sequence: int, order: str) -> str:
    """Bind the compact payload and the ordering fields outside that payload."""
    data = json.dumps((payload_hash, sequence, order)).encode("ascii")
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class CatalogImport:
    """Hold the complete records and their derived edits, with no executable grant."""

    descriptor: str
    manifest: str
    entities: tuple[EntityEdit, ...] = field(repr=False)
    members: tuple[MemberChange, ...] = field(repr=False)
    records: tuple[FullRecord, ...] = field(repr=False)
    record_hashes: Mapping[EntityKey, tuple[str, str]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Bind each complete record to the corresponding compact projection."""
        records = iter(self.records)
        result: dict[EntityKey, tuple[str, str]] = {}
        for seq, edit in enumerate(self.entities, start=2):
            after = edit.after
            if after.key.kind == "continuation":
                continue
            record = next(records, None)
            if record is None or after.key != record.key or after.key in result:
                raise MutationError("work_import_incomplete")
            projection = _projection_hash(
                digest(after.payload), seq, after.source_order
            )
            result[after.key] = (record.body_hash, projection)
        if next(records, None) is not None:
            raise MutationError("work_import_incomplete")
        object.__setattr__(self, "record_hashes", MappingProxyType(result))

    def operation_payloads(self) -> tuple[Encoded, Encoded]:
        """Bind the import request and its receipt to this exact catalog."""
        return (
            encode({"descriptor": self.descriptor, "manifest": self.manifest}),
            encode({"entities": len(self.entities), "members": len(self.members)}),
        )


def has_rehearsal(sql: SqlSession) -> bool:
    """Fence a damaged restore while any independent rehearsal marker remains."""
    # The operation primary key survives losing even the checkpoint and bodies.
    # An ordinary client can reuse the ID, but cannot claim the import origin.
    if (
        one(
            sql,
            "SELECT 1 FROM work_operations WHERE operation_id IN (?,?) "
            "AND origin='legacy_import' LIMIT 1",
            ("work-catalog-rehearsal-v1", REHEARSAL_ID),
        )
        is not None
    ):
        return True
    # Ordinary B3 stores can omit both namespaces. Any legacy receipt or
    # surviving full record keeps the compact-only writer out of this store.
    tables = {
        row["name"]
        for row in rows(
            sql,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('work_migrations','work_records')",
            (),
        )
    }
    return (
        "work_migrations" in tables
        and one(sql, "SELECT 1 FROM work_migrations LIMIT 1", ()) is not None
    ) or (
        "work_records" in tables
        and one(sql, "SELECT 1 FROM work_records LIMIT 1", ()) is not None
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
    if row is None or as_row(row) != expected:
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
        if row != {"version": definition.version, "checksum": definition.checksum}:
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
) -> Row:
    return dict(
        project_id=binding.project_id,
        migration_id=REHEARSAL_ID,
        descriptor_version=2,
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


def _state(binding: StoreBinding, descriptor: str, entities: int) -> Row:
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
        required_features="[]",
        migration_id=REHEARSAL_ID,
        plan_hash=descriptor,
    )


@dataclass(frozen=True)
class RecordProof:
    """Host-retained expectations for one read. No authority or document bytes."""

    binding: StoreBinding
    key: EntityKey
    descriptor: str
    manifest: str
    verification_hash: str
    body_hash: str
    projection_hash: str
    entities: int
    members: int

    def read(self, sql: SqlSession, state: Row) -> dict[str, Any]:
        """Check the local seal and the requested pair, not the entire history."""
        _schema(sql)
        expected = _receipt(
            self.binding,
            self.descriptor,
            self.manifest,
            self.entities,
            self.members,
            self.verification_hash,
        )
        if (
            self.key.kind not in ("run", "assignment")
            or state != _state(self.binding, self.descriptor, self.entities)
            or rows(sql, "SELECT * FROM work_migrations LIMIT 2", ()) != (expected,)
        ):
            raise MutationError("work_import_checkpoint_mismatch")
        current = entity(sql, self.binding.project_id, self.key)
        if (
            current is None
            or current["generation"] != self.binding.generation
            or current["revision"] != 1
            or current["integrity"] != "valid"
            or _projection_hash(
                string(current, "payload_hash"),
                number(current, "changed_seq"),
                string(current, "source_order"),
            )
            != self.projection_hash
        ):
            raise MutationError("work_import_projection_mismatch")
        checked_body(current)
        record = read_record(sql, self.binding, self.key)
        if record.body_hash != self.body_hash:
            raise MutationError("work_import_record_mismatch")
        return record.unpack()


@dataclass(frozen=True)
class ImportCheckpoint:
    """Pair one transaction's catalog projection with its durable verification."""

    sql: SqlSession
    binding: StoreBinding
    source: CatalogImport

    def inspect(self, *, restored: bool) -> str | None:
        """Require a byte-verified fresh restore or one exact completed import."""
        _schema(self.sql)
        saved = rows(self.sql, "SELECT * FROM work_migrations LIMIT 2", ())
        if not saved:
            _require_empty(self.sql, _TABLES)
            if not restored:
                raise MutationError("work_import_restore_mismatch")
            return None
        fingerprint = self._verify()
        if saved != (self._receipt(fingerprint),):
            raise MutationError("work_import_checkpoint_mismatch")
        return fingerprint

    def initialize(self) -> MutationPlan | None:
        """Seed the isolated catalog, including the valid empty catalog case."""
        binding, source = self.binding, self.source
        insert(self.sql, "work_state", _state(binding, source.descriptor, 0))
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
            self.source.descriptor,
            self.source.manifest,
            len(self.source.entities),
            len(self.source.members),
            fingerprint,
        )

    def _verify_operation(self) -> None:
        """Check the sequence, read-only markers and single applied import."""
        populated = bool(self.source.entities)
        expected = _state(
            self.binding, self.source.descriptor, len(self.source.entities)
        )
        if one(self.sql, "SELECT * FROM work_state", ()) != expected:
            raise MutationError("work_import_checkpoint_mismatch")
        if not populated:
            _require_empty(self.sql, {"work_operations", "work_operation_state"})
            return
        request, receipt = self.source.operation_payloads()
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
        if operations != (operation,) or states != (state,):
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
                checked_body(entity)
                after = edit.after
                if (
                    entity["project_id"] != self.binding.project_id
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
        history = SqlStatement("SELECT * FROM work_history ORDER BY seq")
        with self.sql.stream(history) as events:
            for seq, (edit, event) in enumerate(zip_longest(edits, events), start=2):
                if edit is None or event is None:
                    raise MutationError("work_import_incomplete")
                if (
                    event["project_id"] != self.binding.project_id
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
        self._verify_selection()
        return _fingerprint(self.sql)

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

    def _member(
        self, member: MemberChange, position: SqlRow | None
    ) -> tuple[str, dict[str, Any]]:
        if member.after is None or position is None:
            raise MutationError("work_import_membership_mismatch")
        raw = _prepared(member.after)
        ref, status = member_fields(raw)
        if (
            position["project_id"] != self.binding.project_id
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
        if rows(self.sql, "SELECT * FROM work_selection_state LIMIT 2", ()) != (
            dict(p=p, catalog_revision=revision, coverage_complete=1),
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
        if (
            rows(self.sql, "SELECT * FROM work_standalone_selection LIMIT 2", ())
            != standalone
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
