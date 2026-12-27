"""Local codec and SQL constraints for complete continuation documents."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from processforge_core.database import DatabaseError, SchemaManager, SqlStatement
from processforge_core.work import import_records
from processforge_core.work.import_continuations import (
    ContinuationRecord,
    continuation_schema,
    insert_continuations,
    read_continuation,
)
from processforge_core.work.mutation_model import EntityKey, MutationError, StoreBinding
from processforge_core.work.schema import work_schema
from tests.work.test_work_storage_schema import _H, _P, _database, _insert

_BINDING = StoreBinding(_P, "a" * 32, _P, 7)
_KEY = EntityKey("continuation", "next")
_WAIT = {"id": "next", "schema_version": 1, "status": "waiting"}
_WORK = {
    "project_id": _P,
    "run_id": "run",
    "assignment_id": "task",
    "context_id": "context",
    "capsule_checksum": _H,
}


def test_document_without_entity_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the same UTF-8 byte limit in both directions, including receipts."""
    body = '{"x":"я"}'
    raw = body.encode()
    monkeypatch.setattr(import_records, "_MAX_BODY_BYTES", len(raw))
    assert import_records.encode_document({"x": "я"}) == body
    assert import_records.decode_document(body) == {"x": "я"}
    expected_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
    assert import_records.document_hash(body) == expected_hash
    with pytest.raises(MutationError):
        import_records.encode_document({"x": "界"})
    with pytest.raises(MutationError):
        import_records.decode_document('{"x":"界"}')


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": True},
        {"schema_version": 3},
        {"id": "other"},
        {"status": []},
        {"work": None},
        {"schema_version": 2},
        {"schema_version": 2, "work": {**_WORK, "context_id": "bad/id"}},
    ],
)
def test_invalid_continuation(changes: dict[str, Any]) -> None:
    """Reject malformed waits and references before any SQL."""
    with pytest.raises(MutationError):
        ContinuationRecord.prepare(_KEY, {**_WAIT, **changes})


def test_bound_document_is_immutable_and_project_local() -> None:
    """Retain unknown values and detach each unpacked tree from its source."""
    data: dict[str, Any] = {
        **_WAIT,
        "schema_version": 2,
        "work": dict(_WORK),
        "waiting_for": {"expected_artifacts": ["b", "a"]},
        "extra": ["личное", 1.0, False],
    }
    record = ContinuationRecord.prepare(_KEY, data)
    assert record.unpack() == data
    assert "личное" not in repr(record)
    data["work"].clear()
    record.unpack()["extra"].clear()
    assert record.unpack()["work"] == _WORK
    assert record.unpack()["extra"] == data["extra"]
    with pytest.raises(MutationError):
        record.row(replace(_BINDING, project_id="other"))


def test_only_v2_requires_a_projection(tmp_path: Path) -> None:
    """Enforce the nullable FK and independently verify the stored version."""
    schema = continuation_schema()
    assert (schema.namespace, schema.version) == ("work_continuation_records", 1)
    db = _database(tmp_path / "continuations.sqlite3")
    SchemaManager().initialize(db, (work_schema(), schema))
    wait = ContinuationRecord.prepare(_KEY, _WAIT)
    bound = ContinuationRecord.prepare(
        EntityKey("continuation", "bound"),
        {**_WAIT, "id": "bound", "schema_version": 2, "work": _WORK},
    )
    with db.transaction() as sql:
        with pytest.raises(DatabaseError, match="database_constraint_failed"):
            insert_continuations(sql, _BINDING, (wait,))
        _insert(sql, "work_state", generation=_BINDING.generation)
        insert_continuations(sql, _BINDING, (wait,))
        assert read_continuation(sql, _BINDING, _KEY) == wait
        with pytest.raises(DatabaseError, match="database_constraint_failed"):
            sql.execute(
                SqlStatement("UPDATE work_continuation_records SET schema_version=2")
            )
        with pytest.raises(DatabaseError, match="database_constraint_failed"):
            insert_continuations(sql, _BINDING, (bound,))
        _insert(
            sql,
            "work_entities",
            kind="continuation",
            entity_id="bound",
            generation=_BINDING.generation,
        )
        insert_continuations(sql, _BINDING, (bound,))
        assert read_continuation(sql, _BINDING, bound.key) == bound
        with pytest.raises(MutationError):
            read_continuation(sql, replace(_BINDING, generation=8), _KEY)
        sql.execute(
            SqlStatement(
                "UPDATE work_continuation_records SET body_hash=? WHERE kind IS NULL",
                (_H,),
            )
        )
        with pytest.raises(MutationError):
            read_continuation(sql, _BINDING, _KEY)
        sql.execute(
            SqlStatement(
                "UPDATE work_continuation_records SET schema_version=1,kind=NULL "
                "WHERE continuation_id='bound'"
            )
        )
        with pytest.raises(MutationError):
            read_continuation(sql, _BINDING, bound.key)
