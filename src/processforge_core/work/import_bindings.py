"""Explicit continuation selections for the offline Work import transaction."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from ..database import SqlSession
from .import_records import decode_document, document_hash, encode_document
from .mutation_model import MutationError, StoreBinding, integer
from .pinned_state import WorkLink
from .selection_update import Row, insert, one, string
from .start_intent import valid_identifier

_WORK_IDS = frozenset(("project_id", "run_id", "assignment_id", "context_id"))


def _binding_id(session_id: object) -> str:
    """Match the file owner's selection key without normalizing the session."""
    if type(session_id) is not str or not 0 < len(session_id) <= 256:
        raise MutationError("invalid_session")
    try:
        return hashlib.sha256(session_id.encode()).hexdigest()
    except UnicodeEncodeError:
        raise MutationError("invalid_session") from None


def _work_link(work: object) -> WorkLink:
    if (
        type(work) is not dict
        or work.keys() != _WORK_IDS | {"capsule_checksum"}
        or not all(valid_identifier(work[key]) for key in _WORK_IDS)
        or type(work["capsule_checksum"]) is not str
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", work["capsule_checksum"])
    ):
        raise MutationError("continuation_binding_invalid")
    return WorkLink(**work)


@dataclass(frozen=True, slots=True)
class SessionSelection:
    """Derive the immutable lookup key and SQL mirrors from one full receipt."""

    body: str = field(repr=False)
    session_id: str = field(init=False, repr=False)
    continuation_id: str = field(init=False, repr=False)
    binding_id: str = field(init=False)
    body_hash: str = field(init=False)
    work: WorkLink = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Apply the same checks to prepared and stored receipts."""
        data = self.unpack()
        if (
            type(data.get("schema_version")) is not int
            or data["schema_version"] != 1
            or not valid_identifier(data.get("continuation_id"))
            or ("selected_at" in data and type(data["selected_at"]) is not str)
        ):
            raise MutationError("selection_invalid")
        object.__setattr__(self, "binding_id", _binding_id(data.get("session_id")))
        object.__setattr__(self, "session_id", data["session_id"])
        object.__setattr__(self, "continuation_id", data["continuation_id"])
        object.__setattr__(self, "work", _work_link(data.get("work")))
        object.__setattr__(self, "body_hash", document_hash(self.body))

    @classmethod
    def prepare(cls, data: dict[str, Any]) -> SessionSelection:
        """Keep all parsed fields, including any original selection timestamp."""
        return cls(encode_document(data))

    def unpack(self) -> dict[str, Any]:
        """Return a fresh receipt without sharing mutable data between reads."""
        return decode_document(self.body)

    def row(self, binding: StoreBinding, sequence: int) -> Row:
        """Project the receipt at the selected continuation's change sequence."""
        if type(binding) is not StoreBinding:
            raise MutationError("mutation_input_invalid")
        if self.work.project_id != binding.project_id:
            raise MutationError("work_project_mismatch")
        return dict(
            project_id=binding.project_id,
            binding_id=self.binding_id,
            run_id=self.work.run_id,
            assignment_id=self.work.assignment_id,
            context_id=self.work.context_id,
            session_id=self.session_id,
            run_kind="run",
            assignment_kind="assignment",
            revision=1,
            generation=binding.generation,
            payload=self.body,
            hash=self.body_hash,
            changed_seq=integer(sequence, 1),
        )


def insert_selection(
    sql: SqlSession, binding: StoreBinding, selection: SessionSelection, sequence: int
) -> None:
    """Insert one explicit session choice in the caller's import transaction."""
    if type(selection) is not SessionSelection:
        raise MutationError("mutation_input_invalid")
    insert(sql, "work_bindings", selection.row(binding, sequence))


def read_selection(
    sql: SqlSession, binding: StoreBinding, session_id: str, sequence: int
) -> SessionSelection:
    """Check the exact receipt and all mirrors before external proof validation."""
    if type(binding) is not StoreBinding:
        raise MutationError("mutation_input_invalid")
    row = one(
        sql,
        "SELECT * FROM work_bindings WHERE binding_id=? AND project_id=? AND generation=?",
        (_binding_id(session_id), binding.project_id, binding.generation),
    )
    if row is None:
        raise MutationError("work_import_incomplete")
    selection = SessionSelection(string(row, "payload"))
    expected = selection.row(binding, sequence)
    if (
        selection.session_id != session_id
        or row != expected
        or any(type(row[key]) is not type(value) for key, value in expected.items())
    ):
        raise MutationError("work_import_selection_mismatch")
    return selection
