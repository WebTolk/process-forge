"""Exact Work links in the existing transactional project repository."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from processforge_core.work.mutation_codec import digest, encode
from processforge_core.work.mutation_model import EntityKey, MutationError, MutationPlan
from processforge_core.work.repository import PinnedWorkSnapshot, SqlWorkRepository
from tests.work.test_work_repository import DELETE, Harness, P

PROCESS = {
    "process_id": "development",
    "process_version": "1.2.1",
    "process_fingerprint": "sha256:" + "a" * 64,
    "snapshot_id": "snapshot-1",
    "snapshot_checksum": "sha256:" + "b" * 64,
}
RUN = {"id": "run", "status": "open", "process": "development", "pin": PROCESS}
LINK = {
    "project_id": P,
    "run_id": "run",
    "assignment_id": "task",
    "context_id": "context",
    "capsule_checksum": "sha256:" + "c" * 64,
}
PIN = {
    **PROCESS,
    "stage": "implementation",
    "stage_status": "in_progress",
    "capsule_checksum": LINK["capsule_checksum"],
}
TASK = {
    "id": "task",
    "run_id": "run",
    "status": "in_progress",
    "context_id": "context",
    "process": "development",
    "pin": PIN,
}
FIRST = {"id": "first", "schema_version": 2, "status": "waiting", "work": LINK}
SECOND = {**FIRST, "id": "second", "status": "resumed"}


def _plan(h: Harness, edits: list, **options: Any) -> MutationPlan:
    plan: MutationPlan = h.plan(edits, **options)
    return replace(
        plan, proof=replace(plan.proof, binding=h.repo.active_work().binding)
    )


def _read(repo: SqlWorkRepository, name: str = "first") -> PinnedWorkSnapshot:
    return repo.pinned_work(
        run_id="run", assignment_id="task", context_id="context", continuation_id=name
    )


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    """Seed one exact Work, repeated references and two independent v2 records."""
    h = Harness(tmp_path)
    h.repo.apply(
        _plan(
            h,
            [
                ("run", "run", RUN),
                ("assignment", "task", TASK),
                ("continuation", "first", FIRST),
                ("continuation", "second", SECOND),
            ],
            members=(
                ("run", 5, {"id": "task", "status": "open"}),
                ("run", 2, {"id": "task", "status": "review"}),
            ),
        )
    )
    return h


def test_exact_snapshot_after_reopen_and_replay(h: Harness) -> None:
    """Keep distinct states, replay receipts and revisions across stage changes."""
    binding = h.repo.active_work().binding
    repo = SqlWorkRepository(h.db, binding)
    h.reset()
    before = _read(repo)
    assert before.continuation_status == "waiting"
    assert before.pin.process.snapshot_checksum == PROCESS["snapshot_checksum"]
    assert before.pin.work.capsule_checksum == LINK["capsule_checksum"]
    assert [(m.ordinal, m.payload["status"]) for m in before.memberships] == [
        (2, "review"),
        (5, "open"),
    ]
    assert h.driver.write_count == 0
    assert not any("work_history" in s for s in h.driver.statements)
    assert _read(repo, "second").continuation_status == "resumed"
    changed = {**TASK, "pin": {**PIN, "stage": "code-assurance"}}
    plan = _plan(h, [("assignment", "task", changed)])
    receipt = repo.apply(plan).receipt
    update = _plan(h, [("continuation", "first", {**FIRST, "status": "ready"})])
    repo.apply(update)
    replay = repo.apply(plan)
    assert replay.acceptance == "replayed" and replay.receipt == receipt
    after = _read(repo)
    assert after.pin == replace(before.pin, stage="code-assurance")
    assert after.catalog_revision == before.catalog_revision + 2
    assert (
        after.run_revision,
        after.assignment_revision,
        after.continuation_revision,
    ) == (1, 2, 2)
    assert after.continuation_status == "ready"
    assert _read(repo, "second").continuation_revision == 1
    key = EntityKey("continuation", "first")
    assert [r.entity_revision for r in repo.history(key).records] == [1, 2]
    with pytest.raises(MutationError, match="mutation_capability_unsupported"):
        repo.lookup_association(key, 1, "input", 0)
    with pytest.raises(MutationError, match="mutation_catalog_conflict"):
        repo.apply(replace(plan, operation_id="stale"))
    with pytest.raises(MutationError, match="mutation_operation_conflict"):
        repo.apply(replace(plan, request=encode({"request": "different"})))


def test_separate_assignment_capsules_and_required_membership(h: Harness) -> None:
    """Each assignment owns its own capsule even with a shared process."""
    other = {
        **TASK,
        "id": "other",
        "context_id": "other-context",
        "pin": {**PIN, "capsule_checksum": "sha256:" + "d" * 64},
    }
    edits = [("run", "run", RUN), ("assignment", "other", other)]
    h.repo.apply(_plan(h, edits, members=(("run", 2, {"id": "other"}),)))
    assert [m.ordinal for m in _read(h.repo).memberships] == [5]
    assert len(h.repo.active_work().assignments) == 2
    saved = h.dump()
    for change in (DELETE, {"id": "other"}, {"id": "task", "run_id": "wrong"}):
        plan = _plan(h, [("run", "run", RUN)], members=(("run", 5, change),))
        with pytest.raises(MutationError):
            h.repo.apply(plan)
        assert h.dump() == saved


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("run", {**RUN, "pin": {**PROCESS, "process_version": "2.0.0"}}),
        ("run", {**RUN, "pin": {**PROCESS, "snapshot_checksum": "invalid"}}),
        ("assignment", {**TASK, "pin": {**PIN, "extra": True}}),
        (
            "assignment",
            {**TASK, "pin": {**PIN, "capsule_checksum": "sha256:" + "d" * 64}},
        ),
        ("assignment", {**TASK, "run_id": "another"}),
        ("assignment", {"id": "task", "run_id": "run", "status": "done"}),
        ("continuation", {**FIRST, "schema_version": 1}),
        ("continuation", {**FIRST, "work": {**LINK, "project_id": "foreign"}}),
        ("continuation", {**FIRST, "work": {**LINK, "context_id": "different"}}),
    ],
)
def test_incompatible_edits_roll_back(h: Harness, kind: str, value: dict) -> None:
    """Protect pins from malformed, legacy and reparenting updates."""
    saved = h.dump()
    with pytest.raises(MutationError):
        h.repo.apply(_plan(h, [(kind, value["id"], value)]))
    assert h.dump() == saved


def test_store_and_parent_proofs_are_required(h: Harness) -> None:
    """Refuse matching revision numbers from a foreign store and incomplete proofs."""
    plan = _plan(h, [("continuation", "first", FIRST)])
    proof = plan.proof
    assert proof.binding is not None
    for binding in (
        None,
        replace(proof.binding, generation=3),
        replace(proof.binding, store_id="d" * 32),
    ):
        with pytest.raises(MutationError, match="mutation_store_mismatch"):
            h.repo.apply(replace(plan, proof=replace(proof, binding=binding)))
    partial = tuple(e for e in proof.entities if e.key.kind != "run")
    with pytest.raises(MutationError, match="mutation_read_set_incomplete"):
        h.repo.apply(replace(plan, proof=replace(proof, entities=partial)))
    with pytest.raises(MutationError, match="work_pin_missing"):
        _read(h.repo, "missing")
    with pytest.raises(MutationError, match="work_pin_mismatch"):
        h.repo.pinned_work(
            run_id="run",
            assignment_id="task",
            context_id="other",
            continuation_id="first",
        )


def test_read_validates_stored_links_even_with_a_matching_hash(h: Harness) -> None:
    """Check all identities even when a corrupt link is valid canonical JSON."""
    wrong = encode(
        {**FIRST, "work": {**LINK, "capsule_checksum": "sha256:" + "d" * 64}}
    )
    h.execute(
        "UPDATE work_entities SET payload=?,payload_hash=? WHERE kind='continuation' AND entity_id='first'",
        (wrong.body.decode(), digest(wrong)),
    )
    with pytest.raises(MutationError, match="work_pin_mismatch"):
        _read(h.repo)
    assert _read(h.repo, "second").continuation_status == "resumed"
