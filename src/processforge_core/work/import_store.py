"""Prove a complete B3 projection for one isolated, host-authorized rehearsal."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from itertools import zip_longest

from ..database import SqlSession, SqlStatement
from .mutation_codec import digest, encode
from .mutation_model import (
    EntityEdit,
    ExpectedEntity,
    MemberChange,
    MutationError,
    MutationPlan,
    ReadProof,
    StoreBinding,
)
from .schema import work_migration_schema, work_schema
from .selection_schema import selection_schema
from .selection_update import Row, as_row, checked_body, insert, one, rows, write

SCHEMAS = (work_schema(), selection_schema(), work_migration_schema())
REHEARSAL_ID = "work-catalog-rehearsal-v1"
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
    "work_members": "project_id,run_id,ordinal",
    "work_history": "seq",
    "work_operations": "operation_id",
    "work_operation_state": "operation_id",
    "work_selection_state": "p",
    "work_run_selection": "p,r",
    "work_selection_edges": "p,r,ordinal",
    "work_standalone_selection": "p,a",
}


@dataclass(frozen=True)
class CatalogImport:
    """Hold only prepared metadata and ordered edits, with no executable grant."""

    descriptor: str
    manifest: str
    entities: tuple[EntityEdit, ...] = field(repr=False)
    members: tuple[MemberChange, ...] = field(repr=False)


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
        write(
            self.sql,
            "INSERT INTO work_state VALUES(?,1,'sql','ready',?,1,1,'complete',1,'[]',?,?)",
            (binding.project_id, binding.generation, REHEARSAL_ID, source.descriptor),
        )
        write(
            self.sql,
            "INSERT INTO work_selection_state VALUES(?,1,1)",
            (binding.project_id,),
        )
        if not source.entities:
            return None
        request = encode({"descriptor": source.descriptor, "manifest": source.manifest})
        return MutationPlan(
            REHEARSAL_ID,
            None,
            request,
            request,
            encode({"entities": len(source.entities), "members": len(source.members)}),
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
        return dict(
            project_id=self.binding.project_id,
            migration_id=REHEARSAL_ID,
            descriptor_version=1,
            descriptor_hash=self.source.descriptor,
            source_manifest_hash=self.source.manifest,
            source_generation=self.binding.generation,
            target_namespace_version=SCHEMAS[0].version,
            phase="verified",
            cursor="complete",
            imported_units=len(self.source.entities),
            high_water=str(len(self.source.members)),
            verification_hash=fingerprint,
            revision=1,
            last_error_code="",
        )

    def _verify(self) -> str:
        """Compare every primary value with the prepared input before sealing."""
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
                    or event["entity_kind"] != edit.after.key.kind
                    or event["entity_id"] != edit.after.key.entity_id
                    or event["body_hash"] != digest(edit.history)
                    or event["body"] != edit.history.body.decode("utf-8")
                ):
                    raise MutationError("work_import_projection_mismatch")
        members = SqlStatement(
            "SELECT project_id,run_id,ordinal,member_payload FROM work_members "
            "ORDER BY project_id,run_id,ordinal"
        )
        with self.sql.stream(members) as stored:
            for member, position in zip_longest(self.source.members, stored):
                if (
                    member is None
                    or member.after is None
                    or position is None
                    or position["project_id"] != self.binding.project_id
                    or position["run_id"] != member.run_id
                    or position["ordinal"] != member.ordinal
                    or position["member_payload"] != member.after.body.decode("utf-8")
                ):
                    raise MutationError("work_import_membership_mismatch")
        return _fingerprint(self.sql)
