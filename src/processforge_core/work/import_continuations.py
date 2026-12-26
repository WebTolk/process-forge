"""Full continuation values for the offline Work import transaction."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..database import SchemaDefinition, SqlSession
from .continuation_contract import ContinuationContractPolicy
from .import_records import _DocumentRecord
from .mutation_model import EntityKey, MutationError, StoreBinding
from .schema import _definition
from .selection_update import Row, insert, number, one, string
from .start_intent import valid_identifier

_CONTRACT = ContinuationContractPolicy(error=lambda: MutationError)
_TABLE = """CREATE TABLE work_continuation_records(
        project_id TEXT NOT NULL,
        continuation_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
        schema_version INTEGER NOT NULL
            CHECK(typeof(schema_version)='integer' AND schema_version IN(1,2)),
        kind TEXT,
        body TEXT NOT NULL CHECK(typeof(body)='text'),
        body_hash TEXT NOT NULL CHECK(typeof(body_hash)='text' AND length(body_hash)=71
            AND length(CAST(body_hash AS BLOB))=71 AND substr(body_hash,1,7)='sha256:'
            AND substr(body_hash,8) NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(project_id,continuation_id),
        CHECK((schema_version=1 AND kind IS NULL)
            OR (schema_version=2 AND kind IS 'continuation')),
        FOREIGN KEY(project_id) REFERENCES work_state(project_id),
        FOREIGN KEY(project_id,kind,continuation_id)
            REFERENCES work_entities(project_id,kind,entity_id)
    ) WITHOUT ROWID"""


def continuation_schema() -> SchemaDefinition:
    """Describe work_continuation_records@1 without opening a store."""
    return _definition("work_continuation_records", (_TABLE,))


def _check_key(key: EntityKey) -> None:
    if type(key) is not EntityKey or not valid_identifier(key.entity_id):
        raise MutationError("mutation_input_invalid")
    if key.kind != "continuation":
        raise MutationError("mutation_capability_unsupported")


@dataclass(frozen=True, slots=True)
class ContinuationRecord(_DocumentRecord):
    """Preserve a legacy wait or an exact Work reference without resuming it."""

    schema_version: int = field(init=False)
    _project_id: str | None = field(init=False, repr=False)

    def _bind(self, data: dict[str, Any]) -> None:
        _check_key(self.key)
        if type(data.get("status")) is not str:
            raise MutationError("continuation_not_resumable")
        _CONTRACT.validate_record(data, self.key.entity_id)
        version = data["schema_version"]
        project = None
        if version == 1:
            if "work" in data:
                raise MutationError("continuation_binding_invalid")
        else:
            work = data["work"]
            for name in ("run_id", "assignment_id", "context_id"):
                if not valid_identifier(work[name]):
                    raise MutationError("continuation_binding_invalid")
            project = work["project_id"]
        object.__setattr__(self, "schema_version", version)
        object.__setattr__(self, "_project_id", project)

    def row(self, binding: StoreBinding) -> Row:
        """Require a compact parent only for a v2 continuation of this project."""
        if type(binding) is not StoreBinding:
            raise MutationError("mutation_input_invalid")
        if self.schema_version == 2 and self._project_id != binding.project_id:
            raise MutationError("continuation_binding_invalid")
        return dict(
            project_id=binding.project_id,
            continuation_id=self.key.entity_id,
            generation=binding.generation,
            schema_version=self.schema_version,
            kind=self.key.kind if self.schema_version == 2 else None,
            body=self.body,
            body_hash=self.body_hash,
        )


def insert_continuations(
    sql: SqlSession, binding: StoreBinding, records: tuple[ContinuationRecord, ...]
) -> None:
    """Insert complete documents after any projections in the caller's transaction."""
    if (
        type(binding) is not StoreBinding
        or type(records) is not tuple
        or any(type(record) is not ContinuationRecord for record in records)
    ):
        raise MutationError("mutation_input_invalid")
    if len({record.key for record in records}) != len(records):
        raise MutationError("mutation_duplicate_identity")
    for record in records:
        insert(sql, "work_continuation_records", record.row(binding))


def read_continuation(
    sql: SqlSession, binding: StoreBinding, key: EntityKey
) -> ContinuationRecord:
    """Reconcile one complete row before checking the host's external proof."""
    if type(binding) is not StoreBinding:
        raise MutationError("mutation_input_invalid")
    _check_key(key)
    row = one(
        sql,
        "SELECT * FROM work_continuation_records "
        "WHERE project_id=? AND continuation_id=?",
        (binding.project_id, key.entity_id),
    )
    if row is None:
        raise MutationError("work_import_incomplete")
    if number(row, "generation") != binding.generation or number(
        row, "schema_version"
    ) not in (1, 2):
        raise MutationError("work_import_record_mismatch")
    record = ContinuationRecord(key, string(row, "body"))
    if row != record.row(binding):
        raise MutationError("work_import_record_mismatch")
    return record
