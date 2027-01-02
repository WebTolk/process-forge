"""An approved Work import binds exact counts on both offline entry paths."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.database import SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPlan,
    WorkImportReceipt,
)
from processforge_core.work.import_records import document_hash, encode_document
from processforge_core.work.mutation_model import MutationError
from tests.work.test_catalog_import import (
    _BINDING,
    _TASK,
    _database,
    _kit,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import _extend
from tests.work.test_work_attempt import _attempt, _host, _records


@pytest.mark.parametrize(
    "field",
    ["entities", "members", "continuations", "selections", "handoffs", "artifacts"],
)
def test_equal_numeric_value_does_not_authorize_import(
    tmp_path: Path, field: str
) -> None:
    """Reject bool and float even for counts absent from the V1 host row."""
    permit = _kit(tmp_path, empty=True)
    for root in (permit.project, permit.backup):
        _write(root / ".pf/runs/one/run.yaml", id="one", status="draft", tasks=[])
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    count = getattr(plan, field)
    assert type(count) is int and count == (1 if field == "entities" else 0)
    before = _path(permit).read_bytes()
    variants = []
    for value in (bool(count), float(count)):
        assert value == count and type(value) is not int
        changes: dict[str, Any] = {field: value}
        supplied = replace(plan, **changes)
        variants.append(supplied)
        for operation in (project.inspect, project.apply, attempt.start):
            with pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"):
                operation(supplied)
    assert not _records(attempt.host)
    assert _path(permit).read_bytes() == before
    assert project.inspect(plan) is None

    receipt = attempt.start(plan)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    saved = _records(reopened.host)
    assert len(saved) == 1 and saved[0][-1] == receipt.verification_hash
    for supplied in variants:
        with pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"):
            reopened.recover(supplied)
    assert _records(reopened.host) == saved
    assert reopened.recover(replace(plan)) == receipt


@pytest.mark.parametrize("generation", [True, float(_BINDING.generation)])
def test_binding_generation_is_checked_by_its_owner(generation: Any) -> None:
    with pytest.raises(MutationError, match="^mutation_input_invalid$"):
        replace(_BINDING, generation=generation)


def test_changed_source_after_reservation_stops_before_write(tmp_path: Path) -> None:
    """Matching copies and unchanged counts do not authorize a new input."""
    permit = _kit(tmp_path)
    original = _extend(permit, _TASK, future={"flag": 1})
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    before = _path(permit).read_bytes()
    apply = ProjectWorkImport.apply

    def drift(job: ProjectWorkImport, approved: WorkImportPlan) -> WorkImportReceipt:
        changed = _extend(permit, _TASK, future={"flag": 1.0})
        assert changed == original
        return apply(job, approved)

    with (
        patch.object(ProjectWorkImport, "apply", drift),
        pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"),
    ):
        attempt.start(plan)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    (pending,) = _records(reopened.host)
    assert pending[-1] is None
    with pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"):
        reopened.recover(plan)
    assert _records(reopened.host) == [pending]
    assert _path(permit).read_bytes() == before
    current = project.plan()
    assert current.manifest != plan.manifest
    assert project.inspect(current) is None


def test_primary_type_change_blocks_host_confirmation(tmp_path: Path) -> None:
    """A committed project with an inconsistent full record must stay pending."""
    permit = _kit(tmp_path)
    task = _extend(permit, _TASK, future={"flag": True})
    changed = dict(task, future={"flag": 1})
    body = encode_document(changed)
    assert changed == task and body != encode_document(task)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    apply = ProjectWorkImport.apply
    database = _database(_path(permit), permit.binding)

    def drift(job: ProjectWorkImport, approved: WorkImportPlan) -> WorkImportReceipt:
        receipt = apply(job, approved)
        # Between project commit and host readback, even the local hash agrees.
        with database.transaction() as sql:
            result = sql.execute(
                SqlStatement(
                    "UPDATE work_records SET body=?,body_hash=? "
                    "WHERE kind='assignment' AND entity_id='task'",
                    (body, document_hash(body)),
                )
            )
            assert result.affected_rows == 1
        return receipt

    with (
        patch.object(ProjectWorkImport, "apply", drift),
        pytest.raises(MaintenanceError, match="^work_import_record_mismatch$"),
    ):
        attempt.start(plan)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    (pending,) = _records(reopened.host)
    assert pending[-1] is None
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        pytest.raises(MaintenanceError, match="^work_import_record_mismatch$"),
    ):
        reopened.recover(plan)
    assert _records(reopened.host) == [pending]
    with database.read() as sql:
        row = sql.fetch_one(SqlStatement("SELECT count(*) FROM work_operations"))
        assert row is not None and row.values == (1,)
        stored = sql.fetch_one(
            SqlStatement(
                "SELECT body FROM work_records "
                "WHERE kind='assignment' AND entity_id='task'"
            )
        )
        assert stored is not None and stored["body"] == body
