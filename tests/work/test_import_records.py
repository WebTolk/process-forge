"""Lossless Work import values and transaction-local storage in real SQLite."""

from __future__ import annotations

import hashlib
import math
import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from processforge_core.database import (
    Database,
    DatabaseError,
    SchemaManager,
    SqlStatement,
)
from processforge_core.work.import_records import (
    FullRecord,
    insert_records,
    read_record,
    record_schema,
)
from processforge_core.work.mutation_model import EntityKey, MutationError, StoreBinding
from processforge_core.work.schema import work_schema
from tests.work.test_work_storage_schema import _P, _all, _database, _insert

_BINDING = StoreBinding(_P, "a" * 32, _P, 7)
_RUN = EntityKey("run", "same")
_TASK = EntityKey("assignment", "same")


def _hash(body: str) -> str:
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def test_preserve_exact_values_and_isolate_each_read() -> None:
    """Keep unknown fields, Unicode, numeric types and signed zero intact."""
    data: dict[str, Any] = {
        "id": "same",
        "status": "blocked",
        "extra": {
            "é": "секрет\n🌍",
            "e\u0301": "\x00",
            "values": [None, True, 1, 1.0, -0.0, 2**80 + 1, 5e-324],
        },
    }
    record = FullRecord.prepare(_TASK, data)
    assert record == FullRecord.prepare(_TASK, dict(reversed(data.items())))
    assert "секрет" in record.body and "секрет" not in repr(record)
    assert record.body_hash == _hash(record.body)
    with pytest.raises(FrozenInstanceError):
        setattr(record, "body", "{}")

    first = record.unpack()
    assert first == data
    values = first["extra"]["values"]
    kinds = [type(v) for v in values]
    assert kinds == [type(None), bool, int, float, float, int, float]
    assert math.copysign(1, values[4]) == -1
    data["extra"].clear()
    values.clear()
    assert record.unpack()["extra"] == {
        "é": "секрет\n🌍",
        "e\u0301": "\x00",
        "values": [None, True, 1, 1.0, -0.0, 2**80 + 1, 5e-324],
    }


@pytest.mark.parametrize(
    "extra",
    [
        (1, 2),
        b"bytes",
        date(2026, 1, 1),
        {1: "int", "1": "text"},
        {False: None},
        float("nan"),
        float("inf"),
        float("-inf"),
        "\ud800",
        {"\udfff": 1},
    ],
)
def test_refuse_lossy_values_without_echoing_input(extra: object) -> None:
    """Reject unsupported values even inside an unfamiliar field."""
    with pytest.raises(MutationError, match="^work_import_record_invalid$"):
        FullRecord.prepare(_RUN, {"id": "same", "private": [{"unknown": extra}]})


@pytest.mark.parametrize(
    ("key", "data"),
    [
        (_RUN, {}),
        (_RUN, {"id": "other"}),
        (EntityKey("run", "1"), {"id": 1}),
        (EntityKey("continuation", "same"), {"id": "same"}),
        (EntityKey("run", "bad/id"), {"id": "bad/id"}),
    ],
)
def test_require_exact_identity(key: EntityKey, data: dict[str, Any]) -> None:
    """Require a matching string identifier in a supported catalog document."""
    with pytest.raises(MutationError):
        FullRecord.prepare(key, data)


def test_refuse_cycles_and_excessive_nesting() -> None:
    """Reject invalid structures during preparation, before any SQL."""
    cycle: list[Any] = []
    cycle.append(cycle)
    deep: object = None
    for _ in range(128):
        deep = [deep]
    for value in (cycle, deep):
        with pytest.raises(MutationError):
            FullRecord.prepare(_TASK, {"id": "same", "extra": value})


@pytest.fixture
def store(tmp_path: Path) -> Database:
    """Seed only the parent keys needed by this independently installed namespace."""
    db = _database(tmp_path / "records.sqlite3", store=_BINDING.store_id)
    SchemaManager().initialize(db, (work_schema(), record_schema()))
    with db.transaction() as sql:
        _insert(sql, "work_state", generation=_BINDING.generation)
        for key in (_RUN, _TASK):
            _insert(
                sql,
                "work_entities",
                kind=key.kind,
                entity_id=key.entity_id,
                generation=_BINDING.generation,
            )
    return db


def test_address_one_kind_and_project_after_commit(store: Database) -> None:
    """Distinguish equal IDs and round-trip one string beyond the CJ1 limit."""
    schema = record_schema()
    assert (schema.namespace, schema.version) == ("work_records", 1)
    run = FullRecord.prepare(_RUN, {"id": "same", "tasks": [{"id": "same"}]})
    # A single-quoted YAML scalar fits the inventory even though JSON escaping
    # makes this body exceed the source file limit.
    extra = "\\" * (4 * 1024**2 + 1)
    task = FullRecord.prepare(_TASK, {"id": "same", "extra": extra})
    assert len(task.body.encode("utf-8")) > 8 * 1024**2
    with store.transaction() as sql:
        insert_records(sql, _BINDING, ())
        insert_records(sql, _BINDING, (run, task))
        assert read_record(sql, _BINDING, _RUN) == run

    with store.read() as sql:
        assert read_record(sql, _BINDING, _TASK).unpack()["extra"] == extra
        assert read_record(sql, _BINDING, _RUN) == run
        with pytest.raises(MutationError):
            read_record(sql, _BINDING, EntityKey("run", "missing"))
        with pytest.raises(MutationError):
            read_record(sql, replace(_BINDING, project_id="other"), _TASK)
        with pytest.raises(MutationError):
            read_record(sql, replace(_BINDING, generation=8), _TASK)


def test_duplicate_keys_and_missing_parent_roll_back(store: Database) -> None:
    """Enforce uniqueness before writing and roll back on a later FK failure."""
    run = FullRecord.prepare(_RUN, {"id": "same"})
    orphan = FullRecord.prepare(EntityKey("run", "orphan"), {"id": "orphan"})
    with store.transaction() as sql:
        with pytest.raises(MutationError, match="mutation_duplicate_identity"):
            insert_records(sql, _BINDING, (run, run))
    assert _all(store, "SELECT 1 FROM work_records") == []
    with pytest.raises(DatabaseError, match="database_constraint_failed"):
        with store.transaction() as sql:
            insert_records(sql, _BINDING, (run, orphan))
    assert _all(store, "SELECT 1 FROM work_records") == []


@pytest.fixture
def populated(store: Database) -> Database:
    """Commit a valid row before simulating storage damage."""
    record = FullRecord.prepare(_RUN, {"id": "same"})
    with store.transaction() as sql:
        insert_records(sql, _BINDING, (record,))
    return store


def test_continuation_is_excluded_even_with_a_parent(populated: Database) -> None:
    """Isolate the child kind constraint from its composite foreign key."""
    with populated.transaction() as sql:
        _insert(
            sql,
            "work_entities",
            kind="continuation",
            entity_id="same",
            generation=_BINDING.generation,
        )
        with pytest.raises(DatabaseError, match="database_constraint_failed"):
            sql.execute(SqlStatement("UPDATE work_records SET kind='continuation'"))
        with pytest.raises(MutationError, match="mutation_capability_unsupported"):
            read_record(sql, _BINDING, EntityKey("continuation", "same"))


@pytest.mark.parametrize(
    "body",
    [
        "{",
        "[]",
        '{"id":"other"}',
        '{"extra":{"k":1,"k":2},"id":"same"}',
        '{"extra":NaN,"id":"same"}',
        '{"extra":1e999,"id":"same"}',
        '{"extra":1.00000000000000001,"id":"same"}',
        '{"extra":"\\ud800","id":"same"}',
        pytest.param(
            '{"extra":' + "[" * 1500 + "]" * 1500 + ',"id":"same"}',
            id="excessive-nesting",
        ),
    ],
)
def test_invalid_content_with_fresh_hash(populated: Database, body: str) -> None:
    """A matching checksum alone cannot admit invalid or ambiguous JSON."""
    with populated.transaction() as sql:
        sql.execute(
            SqlStatement(
                "UPDATE work_records SET body=?,body_hash=?", (body, _hash(body))
            )
        )
    with populated.read() as sql:
        with pytest.raises(MutationError, match="^work_import_record_invalid$"):
            read_record(sql, _BINDING, _RUN)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_records SET record_version=2",
        "UPDATE work_records SET generation=7.5",
        "UPDATE work_records SET body=CAST(body AS BLOB)",
        "UPDATE work_records SET body_hash=upper(body_hash)",
    ],
)
def test_constraints_and_independent_read_validation(
    populated: Database, damage: str
) -> None:
    """Refuse the same corruption at the SQL boundary and after forced damage."""
    with pytest.raises(DatabaseError, match="database_constraint_failed"):
        with populated.transaction() as sql:
            sql.execute(SqlStatement(damage))
    with closing(sqlite3.connect(populated.target.path)) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(damage)
    with populated.read() as sql:
        with pytest.raises(MutationError):
            read_record(sql, _BINDING, _RUN)


def test_wrong_hash_and_overwrite_are_rejected(populated: Database) -> None:
    """Preserve the original row on duplicate insert and detect a stale hash."""
    other = FullRecord.prepare(_RUN, {"id": "same", "extra": "changed"})
    with pytest.raises(DatabaseError, match="database_constraint_failed"):
        with populated.transaction() as sql:
            insert_records(sql, _BINDING, (other,))
    with populated.transaction() as sql:
        assert read_record(sql, _BINDING, _RUN).unpack() == {"id": "same"}
        sql.execute(SqlStatement("UPDATE work_records SET body=?", (other.body,)))
    with populated.read() as sql:
        with pytest.raises(MutationError, match="^work_import_record_mismatch$"):
            read_record(sql, _BINDING, _RUN)
