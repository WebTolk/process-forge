"""Rehearse formal handoffs without creating work or relying on the source trees."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from processforge_core.database import Database, SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportPlan,
    WorkImportReceipt,
)
from processforge_core.work.mutation_model import EntityKey, MutationError
from processforge_core.work.repository import SqlWorkRepository
from tests.work.test_catalog_import import (
    _STORE,
    _blocked_after_reopen,
    _change,
    _copies,
    _database,
    _disconnect_sources,
    _kit,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import _extend, _reopen
from tests.work.test_work_repository import ObservedDriver

_FOLDER = ".pf/handoffs/transfer"
_HANDOFF = f"{_FOLDER}/handoff.yaml"
_PACKAGE = f"{_FOLDER}/return-package.yaml"
_RETURNED_AT = "2026-01-02T10:00:00Z"
_RESULTS = ("reports/z.md", "reports/a.md", "reports/z.md")


def _publish(
    permit: WorkImportPermit,
    status: str,
    artifacts: list[str] | None,
    **fields: object,
) -> dict[str, Any]:
    """Write all four v1 documents. None means no return, [] an empty return."""
    handoff: dict[str, Any] = {
        "schema_version": 1,
        "id": "transfer",
        "status": status,
        "route_id": "review",
        "from": {"run_id": "origin", "process": "source"},
        "to": {"process": "target"},
        "input_artifacts": [".pf/artifacts/b.md", ".pf/artifacts/a.md"] * 2,
        "expected_results": ["report.md", "notes.md", "report.md"],
        "return_to": {"process": "source", "run_id": "origin"},
        **fields,
    }
    package: dict[str, Any] = {
        "schema_version": 1,
        "handoff_id": "transfer",
        "status": "pending",
        "artifacts": [],
    }
    if artifacts is not None:
        handoff.update(returned_at=_RETURNED_AT, return_artifacts=artifacts)
        package.update(
            status="returned", returned_at=_RETURNED_AT, artifacts=list(artifacts)
        )
    for root in (permit.project, permit.backup):
        _write(root / _HANDOFF, **handoff)
        _write(root / _PACKAGE, **package)
        _write(
            root / _FOLDER / "input-manifest.yaml",
            handoff_id="transfer",
            artifacts=handoff["input_artifacts"],
        )
        _write(
            root / _FOLDER / "expected-output.yaml",
            handoff_id="transfer",
            expected_results=handoff["expected_results"],
        )
    return {"handoff": handoff, "return_package": package}


def handoff_permit(base: Path) -> WorkImportPermit:
    """Keep the ordinary Run and task fixtures alongside one untargeted return."""
    permit = _kit(base)
    _publish(permit, "returned", list(_RESULTS))
    return permit


def _files(root: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _rehearse(permit: WorkImportPermit) -> WorkImportReceipt:
    original = _files(permit.project)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert type(plan.handoffs) is int and plan.handoffs == 1
    assert _path(permit).read_bytes() == original[Path(_STORE)]
    receipt = job.apply(plan)
    assert _files(permit.project) == _files(permit.backup) == original
    _disconnect_sources(permit)
    return receipt


@pytest.mark.parametrize("artifacts", [None, []], ids=["pending", "empty-return"])
def test_finalized_handoff_alone(tmp_path: Path, artifacts: list[str] | None) -> None:
    permit = _kit(tmp_path, empty=True)
    expected = _publish(
        permit, "finalized", artifacts, finalized_at="2026-01-02T10:01:00Z"
    )
    receipt = _rehearse(permit)
    plan = receipt.plan
    assert plan.entities == plan.members == plan.continuations == plan.selections == 0
    repo = _reopen(permit)
    assert repo.imported_handoff(receipt.handoff_proof("transfer")) == expected
    with pytest.raises(MutationError):
        receipt.proof(EntityKey("run", "origin"))
    with pytest.raises(MutationError):
        receipt.handoff_proof("missing")
    with _database(_path(permit), permit.binding).read() as sql:
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_entities")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_operations")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_history")) is None
    _blocked_after_reopen(permit)
    # Even the pair alone must fence the ordinary writer on a damaged copy.
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    _change(permit, "DELETE FROM work_migrations")
    _blocked_after_reopen(permit)


@pytest.mark.parametrize("linked", ["closed", "empty"])
def test_offline_pair_checks_both_run_records(tmp_path: Path, linked: str) -> None:
    permit = handoff_permit(tmp_path)
    _extend(permit, ".pf/runs/closed/run.yaml", process="source")
    _extend(permit, ".pf/runs/empty/run.yaml", process="target")
    handoff = _extend(
        permit,
        _HANDOFF,
        **{"from": {"run_id": "closed", "process": "source"}},
        target={"run_id": "empty"},
        return_to={"run_id": "closed", "process": "source"},
    )
    proof = _rehearse(permit).handoff_proof("transfer")
    assert _reopen(permit).imported_handoff(proof)["handoff"] == handoff
    with _database(_path(permit), permit.binding).transaction() as sql:
        sql.execute(
            SqlStatement(
                "DELETE FROM work_records WHERE kind='run' AND entity_id=?", (linked,)
            )
        )
    with pytest.raises(MutationError):
        _reopen(permit).imported_handoff(proof)


def test_offline_return_to_a_distinct_run(tmp_path: Path) -> None:
    permit = handoff_permit(tmp_path)
    _extend(permit, ".pf/runs/closed/run.yaml", process="source")
    handoff = _extend(
        permit, _HANDOFF, return_to={"run_id": "closed", "process": "source"}
    )
    proof = _rehearse(permit).handoff_proof("transfer")
    assert _reopen(permit).imported_handoff(proof)["handoff"] == handoff
    _change(permit, "DELETE FROM work_records WHERE kind='run' AND entity_id='closed'")
    with pytest.raises(MutationError):
        _reopen(permit).imported_handoff(proof)


def test_case_changed_handoff_still_fences_writes(tmp_path: Path) -> None:
    permit = _kit(tmp_path, empty=True)
    _publish(permit, "waiting_for_agent", None)
    _rehearse(permit)
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    _change(permit, "DELETE FROM work_migrations")
    _change(permit, "ALTER TABLE work_handoff_records RENAME TO interlude")
    _change(permit, "ALTER TABLE interlude RENAME TO WORK_HANDOFF_RECORDS")
    before = _path(permit).read_bytes()
    _blocked_after_reopen(permit)
    assert _path(permit).read_bytes() == before


@pytest.mark.parametrize("target", [None, "empty"])
def test_accepted_again_keeps_the_return_and_only_explicit_target(
    tmp_path: Path, target: str | None
) -> None:
    permit = handoff_permit(tmp_path)
    run = _extend(permit, ".pf/runs/empty/run.yaml", process="target")
    handoff = _extend(
        permit,
        _HANDOFF,
        status="accepted",
        assigned_agent={"agent_id": "a", "session_id": "s1", "lease_id": "lease"},
        accepted_by={
            "agent_id": "b",
            "session_id": "s2",
            "accepted_at": "2026-01-02T10:02:00Z",
        },
        future={"values": [True, 1, 1.0, None, "001", "итог"]},
        **({"target": {"run_id": target}} if target is not None else {}),
    )
    package = _extend(permit, _PACKAGE, future=[{"weight": 0.125, "note": "β"}])
    expected = {"handoff": handoff, "return_package": package}
    receipt = _rehearse(permit)
    assert (receipt.plan.entities, receipt.plan.members) == (4, 2)
    proof = receipt.handoff_proof("transfer")
    driver = ObservedDriver()
    db = _database(_path(permit), permit.binding)
    repo = SqlWorkRepository(Database(driver, db.target), permit.binding)
    restored = repo.imported_handoff(proof)
    assert restored == expected
    flag, count, ratio, *_ = restored["handoff"]["future"]["values"]
    assert flag is True and type(count) is int and type(ratio) is float
    restored["handoff"]["return_artifacts"].clear()
    restored["return_package"]["future"][0].clear()
    assert repo.imported_handoff(proof) == expected
    assert driver.write_count == 0
    assert repo.imported_record(receipt.proof(EntityKey("run", "empty"))) == run
    with db.read() as sql:
        row = sql.fetch_one(
            SqlStatement(
                "SELECT source_run_id,target_run_id,status,return_status "
                "FROM work_handoff_records WHERE handoff_id='transfer'"
            )
        )
        assert row is not None
        assert row.values == ("origin", target, "accepted", "returned")
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_bindings")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_events")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_outbox")) is None


def _assert_rejected(permit: WorkImportPermit, previous: WorkImportPlan) -> None:
    """Reject the catalog itself as well as an attempt with a formerly valid plan."""
    original = _files(permit.project)
    assert _files(permit.backup) == original
    job = ProjectWorkImport(lambda: permit)
    with pytest.raises(MaintenanceError):
        job.plan()
    with pytest.raises(MaintenanceError):
        job.apply(previous)
    assert _path(permit).read_bytes() == original[Path(_STORE)]
    assert _files(permit.project) == _files(permit.backup) == original
    with _database(_path(permit), permit.binding).read() as sql:
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_state")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_migrations")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_entities")) is None
        assert sql.fetch_one(SqlStatement("SELECT 1 FROM work_handoff_records")) is None


@pytest.mark.parametrize("target", ["missing", "closed"])
def test_wrong_target_cannot_fall_back_to_matching_process(
    tmp_path: Path, target: str
) -> None:
    permit = handoff_permit(tmp_path)
    _extend(permit, ".pf/runs/empty/run.yaml", process="target")
    _extend(permit, ".pf/runs/closed/run.yaml", process="other")
    _extend(permit, _HANDOFF, target={"run_id": "empty"})
    plan = ProjectWorkImport(lambda: permit).plan()
    _extend(permit, _HANDOFF, target={"run_id": target})
    _assert_rejected(permit, plan)


@pytest.mark.parametrize("previous", [None, list(_RESULTS)], ids=["first", "repeat"])
def test_finalization_cannot_hide_interrupted_return(
    tmp_path: Path, previous: list[str] | None
) -> None:
    permit = _kit(tmp_path)
    _publish(permit, "finalized", previous, finalized_at="2026-01-02T10:01:00Z")
    plan = ProjectWorkImport(lambda: permit).plan()
    # The package still says pending or has the same timestamp and multiset.
    updated = [] if previous is None else sorted(previous)
    _extend(permit, _HANDOFF, returned_at=_RETURNED_AT, return_artifacts=updated)
    _assert_rejected(permit, plan)


@pytest.mark.parametrize(
    "name",
    [
        "handoff.yaml",
        "return-package.yaml",
        "input-manifest.yaml",
        "expected-output.yaml",
    ],
)
def test_plan_pins_exact_bytes_of_each_document(tmp_path: Path, name: str) -> None:
    permit = handoff_permit(tmp_path)
    plan = ProjectWorkImport(lambda: permit).plan()
    path = permit.project / _FOLDER / name
    path.write_bytes(path.read_bytes() + b"\n")
    refreshed = _copies(tmp_path / "refreshed", permit.project, permit.binding)
    current = ProjectWorkImport(lambda: refreshed).plan()
    assert current.handoffs == plan.handoffs == 1
    assert current.manifest != plan.manifest
