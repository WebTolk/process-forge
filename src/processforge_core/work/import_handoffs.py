"""Archive a handoff and its return together, without publishing any authority."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Self

from ..database import SchemaDefinition, SqlSession
from .handoff_contract import validate_handoff
from .import_records import decode_document, document_hash, encode_document
from .mutation_model import MutationError, StoreBinding
from .schema import _definition
from .selection_update import Row, one, string

_TABLE = """CREATE TABLE work_handoff_records(
        project_id TEXT NOT NULL,
        handoff_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
        source_run_id TEXT NOT NULL,
        target_run_id TEXT,
        status TEXT NOT NULL,
        return_status TEXT NOT NULL CHECK(return_status IN('pending','returned')),
        body TEXT NOT NULL CHECK(typeof(body)='text'),
        body_hash TEXT NOT NULL CHECK(typeof(body_hash)='text' AND length(body_hash)=71
            AND length(CAST(body_hash AS BLOB))=71 AND substr(body_hash,1,7)='sha256:'
            AND substr(body_hash,8) NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(project_id,handoff_id),
        FOREIGN KEY(project_id) REFERENCES work_state(project_id)
    ) WITHOUT ROWID"""


def handoff_schema() -> SchemaDefinition:
    """Keep archived pairs outside the live entity and selection protocols."""
    return _definition("work_handoff_records", (_TABLE,))


def linked_runs(handoff: dict[str, Any]) -> tuple[str, ...]:
    """Keep distinct source, target and return Run IDs in document order."""
    links = (handoff["from"], handoff.get("target", {}), handoff["return_to"])
    return tuple(dict.fromkeys(link["run_id"] for link in links if "run_id" in link))


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    """Freeze both documents so the summary always describes the same return."""

    handoff_id: str
    body: str = field(repr=False)
    source_run_id: str = field(init=False)
    target_run_id: str | None = field(init=False)
    status: str = field(init=False)
    return_status: str = field(init=False)
    body_hash: str = field(init=False)
    run_ids: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        """Derive every queryable value from the canonical pair."""
        self._bind(decode_document(self.body))

    def _bind(self, data: dict[str, Any]) -> None:
        validate_handoff(self.handoff_id, data)
        handoff = data["handoff"]
        object.__setattr__(self, "run_ids", linked_runs(handoff))
        object.__setattr__(self, "source_run_id", handoff["from"]["run_id"])
        object.__setattr__(
            self, "target_run_id", handoff.get("target", {}).get("run_id")
        )
        object.__setattr__(self, "status", handoff["status"])
        object.__setattr__(self, "return_status", data["return_package"]["status"])
        object.__setattr__(self, "body_hash", document_hash(self.body))

    @classmethod
    def prepare(cls, handoff_id: str, data: dict[str, Any]) -> Self:
        """Retain unknown fields and ordered artifact references, never file bytes."""
        return cls(handoff_id, encode_document(data))

    @classmethod
    def restore(cls, handoff_id: str, body: str) -> tuple[Self, dict[str, Any]]:
        """Validate SQL text once and retain the decoded result for the reader."""
        data = decode_document(body)
        record = cls.__new__(cls)
        object.__setattr__(record, "handoff_id", handoff_id)
        object.__setattr__(record, "body", body)
        record._bind(data)
        return record, data

    def row(self, binding: StoreBinding) -> Row:
        """Produce the exact expected row for insert and recovery."""
        return dict(
            project_id=binding.project_id,
            handoff_id=self.handoff_id,
            generation=binding.generation,
            source_run_id=self.source_run_id,
            target_run_id=self.target_run_id,
            status=self.status,
            return_status=self.return_status,
            body=self.body,
            body_hash=self.body_hash,
        )


def read_handoff(
    sql: SqlSession, binding: StoreBinding, handoff_id: str, expected_hash: str
) -> dict[str, Any]:
    """Check the host expectation and every local projection before returning data."""
    row = one(
        sql,
        "SELECT * FROM work_handoff_records WHERE project_id=? AND handoff_id=?",
        (binding.project_id, handoff_id),
    )
    if row is None:
        raise MutationError("work_import_incomplete")
    record, data = HandoffRecord.restore(handoff_id, string(row, "body"))
    if (
        record.body_hash != expected_hash
        or type(row["generation"]) is not int
        or row != record.row(binding)
    ):
        raise MutationError("work_import_record_mismatch")
    return data
