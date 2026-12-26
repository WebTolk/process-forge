"""Local receipt and work_bindings invariants for offline session selection."""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.database import DatabaseError, SchemaManager, SqlStatement
from processforge_core.work.import_bindings import (
    SessionSelection,
    insert_selection,
    read_selection,
)
from processforge_core.work.mutation_model import MutationError, StoreBinding
from processforge_core.work.schema import work_schema
from tests.work.test_work_storage_schema import _P, _database, _insert

_BINDING = StoreBinding(_P, "a" * 32, _P, 7)


def _receipt() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "session_id": "explicit",
        "continuation_id": "chosen",
        "work": {
            "project_id": _P,
            "run_id": "r",
            "assignment_id": "a",
            "context_id": "c",
            "capsule_checksum": "sha256:" + "f" * 64,
        },
    }


def test_exact_session_key_and_detached_receipt() -> None:
    """Hash the untrimmed UTF-8 session and preserve extra fields and time."""
    session = " " + "я" * 255
    data = dict(_receipt(), session_id=session, selected_at="original time")
    data["extra"] = ["private", 1.0, False]
    selection = SessionSelection.prepare(data)
    assert selection.session_id == session
    assert selection.continuation_id == "chosen"
    assert selection.binding_id == hashlib.sha256(session.encode()).hexdigest()
    digest = hashlib.sha256(selection.body.encode("utf-8")).hexdigest()
    assert selection.body_hash == "sha256:" + digest
    assert "private" not in repr(selection)
    with pytest.raises(FrozenInstanceError):
        setattr(selection, "body", "{}")

    first = selection.unpack()
    assert first == data
    assert type(first["extra"][1]) is float
    first["work"].clear()
    data["extra"].clear()
    assert selection.unpack()["work"] == _receipt()["work"]
    assert selection.unpack()["extra"] == ["private", 1.0, False]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("schema_version", 1.0),
        ("schema_version", 2),
        ("session_id", ""),
        ("session_id", 1),
        ("session_id", "x" * 257),
        ("continuation_id", "bad/id"),
        ("selected_at", None),
        ("work", None),
        ("work", {}),
    ],
)
def test_invalid_receipt(field: str, value: object) -> None:
    """Reject malformed fields before the import transaction."""
    with pytest.raises(MutationError):
        SessionSelection.prepare(_receipt() | {field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("project_id", ""),
        ("run_id", "bad/id"),
        ("assignment_id", 1),
        ("context_id", None),
        ("capsule_checksum", "sha256:" + "A" * 64),
        ("capsule_checksum", ["private"]),
        ("unknown", "private"),
    ],
)
def test_closed_work_link(field: str, value: object) -> None:
    """The embedded Work link has a closed set of exact selectors."""
    data = _receipt()
    data["work"][field] = value
    with pytest.raises(MutationError, match="^continuation_binding_invalid$"):
        SessionSelection.prepare(data)


def test_row_requires_bound_project_and_positive_sequence() -> None:
    """The caller supplies the project and the compact continuation sequence."""
    selection = SessionSelection.prepare(_receipt())
    with pytest.raises(MutationError):
        selection.row(replace(_BINDING, project_id="other"), 5)
    for invalid in (True, 0, 2**63):
        with pytest.raises(MutationError):
            selection.row(_BINDING, invalid)


def test_selection_primary_key_and_mirrors(tmp_path: Path) -> None:
    """Read an older receipt without inventing time or accepting a stale mirror."""
    db = _database(tmp_path / "bindings.sqlite3", store=_BINDING.store_id)
    SchemaManager().initialize(db, (work_schema(),))
    selection = SessionSelection.prepare(_receipt())
    with db.transaction() as sql:
        generation = _BINDING.generation
        _insert(sql, "work_state", generation=generation)
        _insert(sql, "work_entities", generation=generation)
        _insert(
            sql,
            "work_entities",
            kind="assignment",
            entity_id="a",
            generation=generation,
        )
        insert_selection(sql, _BINDING, selection, 5)

    other = SessionSelection.prepare(dict(_receipt(), continuation_id="other"))
    with pytest.raises(DatabaseError, match="database_constraint_failed"):
        with db.transaction() as sql:
            insert_selection(sql, _BINDING, other, 6)

    with db.read() as sql:
        stored = sql.fetch_one(
            SqlStatement("SELECT revision,changed_seq,payload,hash FROM work_bindings")
        )
        assert stored is not None
        assert stored.values == (1, 5, selection.body, selection.body_hash)
        assert read_selection(sql, _BINDING, "explicit", 5).unpack() == _receipt()
        with pytest.raises(MutationError):
            read_selection(sql, _BINDING, "other", 5)
        with pytest.raises(MutationError):
            read_selection(sql, _BINDING, "explicit", 6)
        with patch(
            "processforge_core.work.import_bindings.decode_document",
            side_effect=AssertionError("foreign receipt was decoded"),
        ):
            for foreign in (
                replace(_BINDING, generation=8),
                replace(_BINDING, project_id="other"),
            ):
                with pytest.raises(MutationError):
                    read_selection(sql, foreign, "explicit", 5)

    with db.transaction() as sql:
        sql.execute(SqlStatement("UPDATE work_bindings SET payload=?", (other.body,)))
        with pytest.raises(MutationError):
            read_selection(sql, _BINDING, "explicit", 5)
        sql.execute(
            SqlStatement(
                "UPDATE work_bindings SET payload=?,context_id='other'",
                (selection.body,),
            )
        )
        with pytest.raises(MutationError):
            read_selection(sql, _BINDING, "explicit", 5)
