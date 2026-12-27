"""Lossless import documents and full Run and assignment records."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Self

from ..database import SchemaDefinition, SqlSession
from .mutation_model import EntityKey, MutationError, StoreBinding
from .schema import _definition
from .selection_update import insert, number, one, string
from .start_intent import MAX_START_BYTES, valid_identifier

# Inventory bounds the source files. JSON can expand a character to \uXXXX.
_MAX_BODY_BYTES = 6 * MAX_START_BYTES
_MAX_NESTING = 64
_RECORD_TABLE = """CREATE TABLE work_records(
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN('run','assignment')),
        entity_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
        record_version INTEGER NOT NULL
            CHECK(typeof(record_version)='integer' AND record_version=1),
        body TEXT NOT NULL CHECK(typeof(body)='text'),
        body_hash TEXT NOT NULL CHECK(typeof(body_hash)='text' AND length(body_hash)=71
            AND length(CAST(body_hash AS BLOB))=71 AND substr(body_hash,1,7)='sha256:'
            AND substr(body_hash,8) NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(project_id,kind,entity_id),
        FOREIGN KEY(project_id,kind,entity_id)
            REFERENCES work_entities(project_id,kind,entity_id)
    ) WITHOUT ROWID"""


def record_schema() -> SchemaDefinition:
    """Describe work_records@1 without opening or changing a store."""
    return _definition("work_records", (_RECORD_TABLE,))


def _check_key(key: EntityKey) -> None:
    if type(key) is not EntityKey or not valid_identifier(key.entity_id):
        raise MutationError("mutation_input_invalid")
    if key.kind not in ("run", "assignment"):
        raise MutationError("mutation_capability_unsupported")


def _check_value(value: object, depth: int, seen: set[int]) -> None:
    """Require the alias-free JSON tree produced by the catalog reader."""
    if value is None or type(value) in (str, bool, int, float):
        return
    if depth >= _MAX_NESTING or id(value) in seen:
        raise MutationError("work_import_record_invalid")
    seen.add(id(value))
    if type(value) is dict:
        for name, child in value.items():
            if type(name) is not str:
                raise MutationError("work_import_record_invalid")
            _check_value(child, depth + 1, seen)
    elif type(value) is list:
        for child in value:
            _check_value(child, depth + 1, seen)
    else:
        raise MutationError("work_import_record_invalid")


def _encode(data: dict[str, Any]) -> str:
    # Check before encoding. The standard encoder accepts tuples, scalar keys
    # and subclasses that would come back with different types or collide.
    if type(data) is not dict:
        raise MutationError("work_import_record_invalid")
    _check_value(data, 0, set())
    try:
        return json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise MutationError("work_import_record_invalid") from None


def _body_bytes(body: str) -> bytes:
    if type(body) is not str or len(body) > _MAX_BODY_BYTES:
        raise MutationError("work_import_record_invalid")
    try:
        raw = body.encode("utf-8")
    except UnicodeEncodeError:
        raise MutationError("work_import_record_invalid") from None
    if len(raw) > _MAX_BODY_BYTES:
        raise MutationError("work_import_record_invalid")
    return raw


def encode_document(data: dict[str, Any]) -> str:
    """Freeze a parsed, alias-free JSON object within the import byte limit."""
    body = _encode(data)
    _body_bytes(body)
    return body


def _unpack(body: str) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except (ValueError, OverflowError, RecursionError):
        raise MutationError("work_import_record_invalid") from None
    if type(data) is not dict:
        raise MutationError("work_import_record_invalid")
    return data


def decode_document(body: str) -> dict[str, Any]:
    """Reject duplicate keys, rounded numbers and alternate spellings on input."""
    _body_bytes(body)
    data = _unpack(body)
    if _encode(data) != body:
        raise MutationError("work_import_record_invalid")
    return data


def document_hash(body: str) -> str:
    """Hash the exact stored UTF-8 text independently of the source YAML."""
    return "sha256:" + hashlib.sha256(_body_bytes(body)).hexdigest()


@dataclass(frozen=True, slots=True)
class _DocumentRecord(ABC):
    """Keep canonical text and immutable identifiers, never the source tree."""

    key: EntityKey
    body: str = field(repr=False)

    def __post_init__(self) -> None:
        """Check untrusted text on construction, including reads from SQL."""
        self._bind(decode_document(self.body))

    @abstractmethod
    def _bind(self, data: dict[str, Any]) -> None:
        """Validate the key and retain any record-specific scalar fields."""

    @classmethod
    def prepare(cls, key: EntityKey, data: dict[str, Any]) -> Self:
        """Validate a parsed document without decoding and re-encoding it."""
        body = encode_document(data)
        record = cls.__new__(cls)
        object.__setattr__(record, "key", key)
        object.__setattr__(record, "body", body)
        record._bind(data)
        return record

    @property
    def body_hash(self) -> str:
        """Hash the exact stored UTF-8 text independently of the source YAML."""
        return document_hash(self.body)

    def unpack(self) -> dict[str, Any]:
        """Parse the already validated, immutable text into a fresh object."""
        return _unpack(self.body)


@dataclass(frozen=True, slots=True)
class FullRecord(_DocumentRecord):
    """Keep the complete value of one Run or assignment."""

    def _bind(self, data: dict[str, Any]) -> None:
        _check_key(self.key)
        if data.get("id") != self.key.entity_id:
            raise MutationError("work_import_record_invalid")


def insert_records(
    sql: SqlSession, binding: StoreBinding, records: tuple[FullRecord, ...]
) -> None:
    """Insert prepared children after their projections in the caller's transaction."""
    if (
        type(binding) is not StoreBinding
        or type(records) is not tuple
        or any(type(record) is not FullRecord for record in records)
    ):
        raise MutationError("mutation_input_invalid")
    if len({record.key for record in records}) != len(records):
        raise MutationError("mutation_duplicate_identity")
    for record in records:
        insert(
            sql,
            "work_records",
            dict(
                project_id=binding.project_id,
                kind=record.key.kind,
                entity_id=record.key.entity_id,
                generation=binding.generation,
                record_version=1,
                body=record.body,
                body_hash=record.body_hash,
            ),
        )


def read_record(sql: SqlSession, binding: StoreBinding, key: EntityKey) -> FullRecord:
    """Validate one exact row before the repository checks its external proof."""
    if type(binding) is not StoreBinding:
        raise MutationError("mutation_input_invalid")
    _check_key(key)
    row = one(
        sql,
        "SELECT generation,record_version,body,body_hash FROM work_records "
        "WHERE project_id=? AND kind=? AND entity_id=?",
        (binding.project_id, key.kind, key.entity_id),
    )
    if row is None:
        raise MutationError("work_import_incomplete")
    if (
        number(row, "record_version") != 1
        or number(row, "generation") != binding.generation
    ):
        raise MutationError("work_import_record_mismatch")
    record = FullRecord(key, string(row, "body"))
    if record.body_hash != string(row, "body_hash"):
        raise MutationError("work_import_record_mismatch")
    return record
