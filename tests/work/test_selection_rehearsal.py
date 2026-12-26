"""Read archived continuations and explicit session choices after a Work rehearsal."""

from __future__ import annotations

import json
import shutil
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from processforge_core.database import Database, SchemaManager, SqlStatement
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
)
from processforge_core.work.import_store import SCHEMAS
from processforge_core.work.mutation_model import EntityKey, MutationError, StoreBinding
from processforge_core.work.repository import SqlWorkRepository
from tests.work.test_catalog_import import (
    _STORE,
    _blocked_after_reopen,
    _copies,
    _database,
    _disconnect_sources,
    _kit,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import _reopen
from tests.work.test_work_repository import ObservedDriver

_CONTINUATIONS = Path(".pf/continuations")
_SELECTED = EntityKey("continuation", "selected-one")
_WAITING = EntityKey("continuation", "waiting-two")
_SESSION = "explicit-session"
_ORIGIN = "origin-session"


def published_permit(base: Path) -> WorkImportPermit:
    """Return a closed, independent kit with one selection and one pending wait."""
    return _publish(base, reselect=False)


def _publish(base: Path, *, reselect: bool) -> WorkImportPermit:
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.continuation import ContinuationService

    project = base / "source"
    with fixture() as (workplace, original, _):
        events = ProcessEventRecorder()
        execution = bind_process_events(
            ProcessExecutionService(original, workplace, core), events
        )
        started = execution.start(
            objective="Archive a published continuation",
            session_id=_ORIGIN,
            scope_intent={
                "schema_version": 1,
                "assignment": {
                    "allowed_actions": ["read", "write_product", "write_artifact"],
                    "allowed_files": ["docs/**"],
                    "allowed_read_files": ["notes/**"],
                    "ownership": {
                        "owner_id": "author",
                        "writer": True,
                        "role": "developer",
                    },
                },
            },
        )
        assert started["action"] == "created_new"
        selectors = dict(
            run_id=started["run_id"],
            assignment_id=started["assignment_id"],
            context_id=started["context"]["id"],
        )
        service = ContinuationService(original, workplace, core, events=events)
        service.create(
            continuation_id=_SELECTED.entity_id,
            instruction="Сверить итог.\nСохранить ответ.",
            **selectors,
            apply=True,
        )
        service.create(
            continuation_id=_WAITING.entity_id,
            expected_artifacts=["docs/z.md", "docs/a.md", "docs/z.md"],
            handoff_id="pending-review",
            instruction="Дождаться рецензии.",
            **selectors,
            apply=True,
        )
        service.resume(continuation_id=_SELECTED.entity_id, session_id=_SESSION)
        if reselect:
            service.resume(continuation_id=_SELECTED.entity_id, session_id="other")
            service.create(continuation_id="replacement", **selectors, apply=True)
            service.resume(continuation_id="replacement", session_id=_SESSION)
        shutil.copytree(original, project)

    source = json.loads((project / ".pf/data/execution-storage.json").read_bytes())
    owner = source["project_id"]
    binding = StoreBinding(owner, source["store_id"], owner, 2)
    SchemaManager().apply(_database(project / _STORE, binding), SCHEMAS)
    return _copies(base, project, binding)


def _extend_document(permit: WorkImportPermit, path: Path) -> dict[str, Any]:
    """Exercise fields outside the compact projection in both frozen trees."""
    data = yaml.safe_load(path.read_bytes())
    data["future"] = {"values": [True, 1, 1.0, None, "001", "µ", 2**53 + 1]}
    for root in (permit.project, permit.backup):
        _write(root / path.relative_to(permit.project), **data)
    return data


def _assert_document(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    """Mapping equality alone cannot distinguish True, 1 and 1.0."""
    assert actual == expected
    flag, count, ratio, *_ = actual["future"]["values"]
    assert flag is True and type(count) is int and type(ratio) is float


def test_offline_selection_and_pending_wait(tmp_path: Path) -> None:
    permit = published_permit(tmp_path)
    folder = permit.project / _CONTINUATIONS
    (choice,) = (folder / "selections").glob("*.yaml")
    selection = _extend_document(permit, choice)
    selected = _extend_document(permit, folder / "selected-one.yaml")
    waiting = _extend_document(permit, folder / "waiting-two.yaml")
    assert selection["work"] == selected["work"] == waiting["work"]
    assert selection["session_id"] == _SESSION
    assert selection["continuation_id"] == selected["id"]
    assert selection["selected_at"] and selected["resumed_at"]
    assert selected["status"] == "resumed" and waiting["status"] == "waiting"

    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    proof = receipt.selection_proof(_SESSION)
    assert proof.session_id == _SESSION
    assert proof.record == receipt.proof(_SELECTED)
    with pytest.raises(MutationError):
        receipt.selection_proof(_ORIGIN)
    with pytest.raises(MutationError):
        receipt.proof(EntityKey("continuation", "missing"))

    _disconnect_sources(permit)
    driver = ObservedDriver()
    target = _database(_path(permit), permit.binding).target
    repo = SqlWorkRepository(Database(driver, target), permit.binding)
    assignment = EntityKey("assignment", selected["work"]["assignment_id"])
    assert repo.imported_record(receipt.proof(assignment))["session"]["id"] == _ORIGIN
    restored = repo.imported_selection(proof)
    _assert_document(restored, selection)
    restored["work"].clear()
    assert repo.imported_selection(proof) == selection
    for key, expected in ((_SELECTED, selected), (_WAITING, waiting)):
        record = receipt.proof(key)
        value = repo.imported_record(record)
        _assert_document(value, expected)
        value["waiting_for"]["expected_artifacts"].clear()
        assert repo.imported_record(record) == expected
    assert driver.write_count == 0
    assert not any("work_history" in sql.lower() for sql in driver.statements)
    (event,) = repo.history(_SELECTED).records
    assert proof.sequence == event.seq

    with pytest.raises(FrozenInstanceError):
        setattr(proof, "session_id", _ORIGIN)
    for invalid in (
        replace(proof, session_id=_ORIGIN),
        replace(proof, record=receipt.proof(_WAITING)),
        replace(proof, record=replace(proof.record, body_hash=proof.body_hash)),
        replace(proof, body_hash=proof.record.body_hash),
        replace(proof, sequence=proof.sequence + 1),
    ):
        with pytest.raises(MutationError):
            repo.imported_selection(invalid)
    _blocked_after_reopen(permit)


def test_replacing_one_session_keeps_the_other_choice(tmp_path: Path) -> None:
    permit = _publish(tmp_path, reselect=True)
    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    _disconnect_sources(permit)
    repo = _reopen(permit)
    current = receipt.selection_proof(_SESSION)
    other = receipt.selection_proof("other")
    assert current.record == receipt.proof(EntityKey("continuation", "replacement"))
    assert other.record == receipt.proof(_SELECTED)
    assert repo.imported_selection(current)["continuation_id"] == "replacement"
    assert repo.imported_selection(other)["continuation_id"] == "selected-one"
    with pytest.raises(MutationError):
        repo.imported_selection(replace(other, session_id=_SESSION))
    with pytest.raises(MutationError):
        repo.imported_selection(replace(current, record=other.record))


@pytest.mark.parametrize("empty", [True, False])
def test_legacy_wait_never_binds_work(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    key = EntityKey("continuation", "legacy")
    expected = {
        "schema_version": 1,
        "id": key.entity_id,
        "agent_id": "reviewer",
        "previous_session_id": "previous",
        "status": "resumed",
        "created_at": "2026-01-01T10:00:00Z",
        "resumed_at": "2026-01-02T10:00:00Z",
        "waiting_for": {"handoff_id": "", "expected_artifacts": ["b.md", "a.md"]},
        "resume": {
            "run_id": "absent",
            "process": "review",
            "stage": "read",
            "instruction": "Проверить документы.",
        },
        "future": {"ratio": 0.125},
    }
    for root in (permit.project, permit.backup):
        _write(root / _CONTINUATIONS / "legacy.yaml", **expected)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert plan.entities == (0 if empty else 4)
    receipt = job.apply(plan)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    assert repo.imported_record(receipt.proof(key)) == expected
    assert not repo.history(key).records
    with pytest.raises(MutationError):
        receipt.proof(EntityKey("run", "absent"))
    with pytest.raises(MutationError):
        receipt.selection_proof("previous")
    with _database(_path(permit), permit.binding).read() as sql:
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_bindings")) is None
        pins = SqlStatement("SELECT 1 FROM work_entities WHERE kind='continuation'")
        assert sql.fetch_one(pins) is None
        if empty:
            assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_entities")) is None
            assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_operations")) is None
    _blocked_after_reopen(permit)
