"""Indexed Inspector metadata on disposable Work stores and YAML documents."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from processforge_core.common.yaml_dump import dump_yaml
from processforge_core.database import Database, DatabaseError, SqlSession
from processforge_core.work.consistency import RunTaskInputReader
from processforge_core.work.mutation_model import MutationError, MutationPlan
from processforge_core.work.repository import SqlWorkRepository
from processforge_core.work.selection_update import Row
from tests.work.test_work_repository import Harness


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    """Prepare only the disposable project store."""
    return Harness(tmp_path)


def test_empty_and_unavailable(h: Harness) -> None:
    """Distinguish a verified empty catalog from a failed read."""
    snapshot = h.repo.active_work()
    assert snapshot.catalog_revision == 1
    assert snapshot.runs == snapshot.assignments == ()
    assert h.driver.write_count == 0
    h.driver.fail_reads = True
    with pytest.raises(DatabaseError):
        h.repo.active_work()


def test_foreign_physical_store(h: Harness) -> None:
    """Fail before reading active metadata from a replaced database."""
    h.seed()
    binding = replace(h.repo.active_work().binding, store_id="b" * 32)
    identity = replace(h.db.target.identity, store_id=binding.store_id)
    db = Database(h.driver, replace(h.db.target, identity=identity), timeout_ms=1000)
    repo = SqlWorkRepository(db, binding)
    h.reset()
    with pytest.raises(DatabaseError, match="^database_foreign$"):
        repo.active_work()
    assert h.driver.write_count == 0


def test_independent_selection_and_metadata(h: Harness) -> None:
    """Keep empty Runs, terminal-only Runs, standalone tasks and repeated links."""
    metadata = {
        "id": "z",
        "run_id": "closed",
        "status": "ready_for_review",
        "process": "development",
        "context_id": "context-z",
        "objective": "Check change",
        "created_at": "2026-12-19",
        "updated_at": "2026-12-21",
        "session": {"id": "session-z"},
    }
    plan: MutationPlan = h.plan(
        [
            ("run", "empty", {"id": "empty", "status": "draft"}),
            ("run", "only", {"id": "only", "status": "review"}),
            ("run", "closed", {"id": "closed", "status": "completed"}),
            ("assignment", "done", {"id": "done", "status": "done", "run_id": "only"}),
            ("assignment", "z", metadata),
            ("assignment", "b", {"id": "b", "status": "debugging"}),
            ("assignment", "a", {"id": "a", "status": "pending"}),
        ],
        members=(
            ("only", 0, {"id": "done", "status": "open"}),
            ("closed", 7, {"id": "z", "status": "review", "order": 1}),
            ("closed", 2, {"id": "z", "status": "open", "order": 5}),
        ),
    )
    orders = ("2", "1", "3", "0", "1", "2", "2")
    edits = tuple(
        replace(edit, after=replace(edit.after, source_order=order))
        for edit, order in zip(plan.entities, orders, strict=True)
    )
    h.repo.apply(replace(plan, entities=edits))
    h.reset()
    snapshot = h.repo.active_work()
    assert h.driver.write_count == 0
    assert snapshot.catalog_revision == 2
    assert snapshot.binding.generation == 2
    assert [(r.key.entity_id, r.source_order) for r in snapshot.runs] == [
        ("only", "1"),
        ("empty", "2"),
    ]
    linked, first, second = snapshot.assignments
    assert (first.key.entity_id, second.key.entity_id) == ("a", "b")
    assert first.memberships == second.memberships == ()
    assert (linked.key.entity_id, linked.revision, linked.source_order) == ("z", 1, "1")
    assert linked.metadata == metadata
    assert [(m.run_id, m.ordinal, m.payload) for m in linked.memberships] == [
        ("closed", 2, {"id": "z", "status": "open", "order": 5}),
        ("closed", 7, {"id": "z", "status": "review", "order": 1}),
    ]


@pytest.mark.parametrize(
    "extra",
    [{"stage": "implementation"}, {"process_execution": {"version": "1.2.1"}}],
)
def test_unsupported_write_preserves_snapshot(h: Harness, extra: dict) -> None:
    """Reject each unsupported document through a fresh non-replay operation."""
    h.seed()
    before = h.repo.active_work()
    task = dict(before.assignments[0].metadata, **extra)
    plan = h.plan([("assignment", "a", task)])
    assert h.repo.lookup_operation(plan.operation_id) is None
    with pytest.raises(MutationError, match="mutation_capability_unsupported"):
        h.repo.apply(plan)
    assert h.repo.active_work() == before
    assert h.repo.lookup_operation(plan.operation_id) is None


def test_yaml_parity(h: Harness, tmp_path: Path) -> None:
    """Compare actual Run and assignment readers on recognized statuses."""
    reader = RunTaskInputReader()
    root = reader.run_directory(tmp_path)
    assignments = root.parent / "assignments"
    assignments.mkdir(parents=True)
    edits = []
    members = []
    for run_id, run_status, task_status in (
        ("r1", "in_progress", "blocked"),
        ("r2", "completed", "done"),
    ):
        task_id = f"task-{run_id}"
        run = {"id": run_id, "status": run_status}
        task = {"id": task_id, "status": task_status, "run_id": run_id}
        member = {"id": task_id, "status": task_status}
        edits.extend([("run", run_id, run), ("assignment", task_id, task)])
        members.append((run_id, 0, member))
        path = root / run_id / "run.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(dump_yaml({**run, "tasks": [member]}), encoding="utf-8")
        (assignments / f"{task_id}.yaml").write_text(dump_yaml(task), encoding="utf-8")

    h.repo.apply(h.plan(edits, members=members))
    snapshot = h.repo.active_work()
    observed = [reader.read_run_activity(p) for p in sorted(root.glob("*/run.yaml"))]
    runs = [(key, status) for status, key in observed if key is not None]
    tasks = [(t["id"], t["status"]) for t in reader.active_tasks(tmp_path)]
    assert runs == [("r1", "in_progress")]
    assert tasks == [("task-r1", "blocked")]
    assert [(r.key.entity_id, r.metadata["status"]) for r in snapshot.runs] == runs
    selected = [(a.key.entity_id, a.metadata["status"]) for a in snapshot.assignments]
    assert selected == tasks


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_state SET readiness='blocked'",
        "UPDATE work_state SET generation=3",
        "UPDATE work_state SET active_coverage='unknown'",
        "UPDATE work_selection_state SET catalog_revision=1",
        "UPDATE work_entities SET integrity='orphan' WHERE kind='assignment'",
        "UPDATE work_entities SET generation=3 WHERE kind='run'",
        "UPDATE work_entities SET payload_version=2 WHERE kind='run'",
        "UPDATE work_entities SET payload_hash='sha256:' || lower(hex(zeroblob(32))) "
        "WHERE kind='assignment'",
        "UPDATE work_entities SET status_raw='review' WHERE kind='assignment'",
        "DELETE FROM work_members",
        "UPDATE work_members SET member_status='open'",
        """UPDATE work_members SET member_payload='{"id":"other"}'""",
        "UPDATE work_members SET member_payload='bad'",
    ],
)
def test_selected_damage_is_not_empty(h: Harness, damage: str) -> None:
    """Refuse inconsistent storage and selected rows without repairing them."""
    h.seed()
    h.execute(damage)
    h.reset()
    with pytest.raises(MutationError):
        h.repo.active_work()
    assert h.driver.write_count == 0


@pytest.mark.parametrize(
    "fields",
    [{"id": "other", "run_id": "r"}, {"run_id": "other"}, {"run_id": None}, {}],
)
def test_identity_mismatch(h: Harness, fields: dict) -> None:
    """Reject misbound metadata even when the writer computed a valid hash."""
    h.seed()
    task = {"id": "a", "status": "ready", **fields}
    h.repo.apply(h.plan([("assignment", "a", task)]))
    with pytest.raises(MutationError, match="selection_invariant_failed"):
        h.repo.active_work()


def test_conflicting_occurrence(h: Harness) -> None:
    """Do not hide a second parent by filtering on the expected Run."""
    h.seed()
    h.repo.apply(
        h.plan(
            [("run", "other", {"id": "other", "status": "completed"})],
            members=(("other", 0, {"id": "a"}),),
        )
    )
    with pytest.raises(MutationError, match="selection_invariant_failed"):
        h.repo.active_work()


def test_snapshot_across_commit(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Commit through a second connection after the reader acquired its snapshot."""
    h.seed()
    before = h.repo.active_work()
    writer = SqlWorkRepository(h.db, before.binding)
    plan = h.plan([("assignment", "a", {"id": "a", "run_id": "r", "status": "done"})])
    read_state = h.repo._state

    def commit_after_state(sql: SqlSession) -> Row:
        """Advance the writer while the reader still holds its catalog revision."""
        state = read_state(sql)
        writer.apply(plan)
        return state

    with monkeypatch.context() as patch:
        patch.setattr(h.repo, "_state", commit_after_state)
        assert h.repo.active_work() == before
    after = h.repo.active_work()
    assert after.catalog_revision == before.catalog_revision + 1
    assert after.assignments == ()
    assert after.runs == before.runs


def test_terminal_rows_do_not_drive_read_cost(h: Harness) -> None:
    """Measure only the read, excluding proof construction and ordinary writes."""
    h.seed()
    h.reset()
    before = h.repo.active_work()
    baseline = h.driver.steps
    edits = [("run", "r", {"id": "r", "status": "open", "objective": "Run"})]
    members = []
    for i in range(1, 65):
        run_id, task_id = f"closed-{i}", f"done-{i}"
        edits.append(("run", run_id, {"id": run_id, "status": "completed"}))
        task = {"id": task_id, "run_id": "r", "status": "done"}
        edits.append(("assignment", task_id, task))
        members.append(("r", i, {"id": task_id, "status": "done"}))
    h.repo.apply(h.plan(edits, members=members))
    h.reset()
    after = h.repo.active_work()
    assert after.assignments == before.assignments
    assert after.runs == (replace(before.runs[0], revision=2),)
    assert 0 < h.driver.steps < 2 * baseline
    assert h.driver.write_count == 0
