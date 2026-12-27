"""Check handoff integrity across rollback, a lost commit reply and offline reads."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from processforge_core.database import DatabaseFactory, SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_attempt import WorkImportAttempt
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportPlan,
)
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work.import_records import document_hash, encode_document
from processforge_core.work.import_store import ImportCheckpoint, _fingerprint
from processforge_core.work.mutation_model import MutationError
from tests.work.test_catalog_import import (
    _copies,
    _database,
    _disconnect_sources,
    _path,
)
from tests.work.test_full_rehearsal import _reopen
from tests.work.test_handoff_rehearsal import handoff_permit
from tests.work.test_work_attempt import _attempt, _host, _records
from tests.work.test_work_repository import ObservedDriver

_CHECKPOINT = "work-catalog-rehearsal-v4"
_DRIFT = {
    "generation": "UPDATE work_handoff_records SET generation=generation+1",
    "source": "UPDATE work_handoff_records SET source_run_id='other'",
    "target": "UPDATE work_handoff_records SET target_run_id='closed'",
    "status": "UPDATE work_handoff_records SET status='finalized'",
    "return_status": "UPDATE work_handoff_records SET return_status='pending'",
    "hash": (
        "UPDATE work_handoff_records SET body_hash="
        "(SELECT verification_hash FROM work_migrations)"
    ),
    "legacy": "UPDATE work_migrations SET migration_id='work-catalog-rehearsal-v3'",
}


def _original(permit: WorkImportPermit) -> dict[str, Any]:
    folder = permit.backup / ".pf/handoffs/transfer"
    return {
        "handoff": yaml.safe_load((folder / "handoff.yaml").read_bytes()),
        "return_package": yaml.safe_load((folder / "return-package.yaml").read_bytes()),
    }


def _damage(permit: WorkImportPermit, damage: str) -> SqlStatement:
    if damage in _DRIFT:
        return SqlStatement(_DRIFT[damage])
    if damage == "missing":
        return SqlStatement(
            "DELETE FROM work_handoff_records WHERE handoff_id='transfer'"
        )
    pair = _original(permit)
    handoff, package = pair["handoff"], pair["return_package"]
    if damage == "extra":
        # A valid extra pair sorts after the expected row.
        handoff["id"] = package["handoff_id"] = "unexpected"
        body = encode_document(pair)
        return SqlStatement(
            "INSERT INTO work_handoff_records "
            "(project_id,handoff_id,generation,source_run_id,target_run_id,"
            "status,return_status,body,body_hash) "
            "SELECT project_id,'unexpected',generation,source_run_id,target_run_id,"
            "status,return_status,?,? FROM work_handoff_records "
            "WHERE handoff_id='transfer'",
            (body, document_hash(body)),
        )

    # Keep every indexed value. Only the torn return disagrees with its handoff.
    assert damage in {"rehashed", "torn"}
    artifact = package["artifacts"][0]
    package["artifacts"].append(artifact)
    if damage == "rehashed":
        handoff["return_artifacts"].append(artifact)
    body = encode_document(pair)
    return SqlStatement(
        "UPDATE work_handoff_records SET body=?,body_hash=? "
        "WHERE handoff_id='transfer'",
        (body, document_hash(body)),
    )


@pytest.mark.parametrize("damage", ["missing", "rehashed", "extra"])
def test_handoff_damage_before_seal_rolls_back(tmp_path: Path, damage: str) -> None:
    permit = handoff_permit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert plan.handoffs == 1 and plan.entities > 0
    before = _path(permit).read_bytes()
    change = _damage(permit, damage)
    verify = ImportCheckpoint._verify
    injected = False

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        nonlocal injected
        result = checkpoint.sql.execute(change)
        assert result.affected_rows == 1
        injected = True
        return verify(checkpoint)

    with patch.object(ImportCheckpoint, "_verify", corrupt):
        with pytest.raises(MaintenanceError):
            job.apply(plan)
    assert injected
    assert _path(permit).read_bytes() == before
    assert job.inspect(plan) is None
    proof = job.apply(plan).handoff_proof("transfer")
    assert _reopen(permit).imported_handoff(proof) == _original(permit)


def _lose_reply(
    base: Path, permit: WorkImportPermit
) -> tuple[WorkImportAttempt, WorkImportPlan]:
    attempt = _attempt(base, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    # The host already has its own driver. Lose only the project commit reply.
    observed = ObservedDriver()
    observed.native_commit_failure = True
    driver = DatabaseFactory.resolve_driver()
    with (
        patch.object(driver, "_connect", observed._connect),
        patch.object(DatabaseFactory, "resolve_driver", return_value=driver),
        pytest.raises(MaintenanceError, match="work_import_database_unconfirmed"),
    ):
        attempt.start(plan)
    assert not observed.native_commit_failure
    return replace(attempt, host=_host(base / "office")), plan


def _assert_committed_pair(permit: WorkImportPermit, expected: dict[str, Any]) -> None:
    statement = SqlStatement(
        "SELECT project_id,handoff_id,generation,source_run_id,target_run_id,"
        "status,return_status,body,body_hash FROM work_handoff_records"
    )
    with _database(_path(permit), permit.binding).read() as sql:
        with sql.stream(statement) as rows:
            (stored,) = rows
    body = encode_document(expected)
    assert stored.values == (
        permit.binding.project_id,
        "transfer",
        permit.binding.generation,
        "origin",
        None,
        "returned",
        "returned",
        body,
        document_hash(body),
    )


def test_only_reserved_attempt_can_confirm_lost_handoff_reply(tmp_path: Path) -> None:
    permit = handoff_permit(tmp_path)
    expected = _original(permit)
    attempt, plan = _lose_reply(tmp_path, permit)
    _assert_committed_pair(permit, expected)
    committed = _path(permit).read_bytes()
    (pending,) = _records(attempt.host)
    assert pending[-1] is None

    observed = ObservedDriver()
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        patch.object(DatabaseFactory, "resolve_driver", return_value=observed),
    ):
        with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
            replace(attempt, attempt_id="1" * 32).recover(plan)
        assert _records(attempt.host) == [pending]
        receipt = attempt.recover(plan)
        assert attempt.recover(plan) == receipt
    assert observed.write_count == 0
    assert _records(attempt.host) == [(*pending[:-1], receipt.verification_hash)]
    assert _path(permit).read_bytes() == committed

    proof = receipt.handoff_proof("transfer")
    _disconnect_sources(permit)
    assert _reopen(permit).imported_handoff(proof) == expected


def _reject_recovery(attempt: WorkImportAttempt, plan: WorkImportPlan) -> None:
    permit = attempt.verify()
    damaged = _path(permit).read_bytes()
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        with pytest.raises(MaintenanceError):
            ProjectWorkImport(attempt.verify).inspect(plan)
        with pytest.raises(MaintenanceError):
            attempt.recover(plan)
    assert _path(permit).read_bytes() == damaged
    for root in (permit.project, permit.backup):
        assert inventory(root).fingerprint == plan.manifest


@pytest.mark.parametrize("damage", ["missing", "rehashed", "extra"])
def test_local_reseal_cannot_confirm_a_changed_catalog(
    tmp_path: Path, damage: str
) -> None:
    permit = handoff_permit(tmp_path)
    attempt, plan = _lose_reply(tmp_path, permit)
    (pending,) = _records(attempt.host)
    assert pending[-1] is None
    original = ProjectWorkImport(attempt.verify).inspect(plan)
    assert original is not None
    proof = original.handoff_proof("transfer")

    # With no hash yet on the host, recovery must compare the original catalog.
    change = _damage(permit, damage)
    with _database(_path(permit), permit.binding).transaction() as sql:
        result = sql.execute(change)
        assert result.affected_rows == 1
        changed = _fingerprint(sql)
        assert changed != original.verification_hash
        reseal = SqlStatement(
            "UPDATE work_migrations SET verification_hash=? "
            "WHERE migration_id=? AND verification_hash=?",
            (changed, _CHECKPOINT, original.verification_hash),
        )
        result = sql.execute(reseal)
        assert result.affected_rows == 1

    _reject_recovery(attempt, plan)
    assert _records(attempt.host) == [pending]
    _disconnect_sources(permit)
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_handoff(proof)


@pytest.mark.parametrize("damage", ["missing", "rehashed", "torn", *_DRIFT])
def test_damage_denies_recovery_and_saved_handoff_proof(
    tmp_path: Path, damage: str
) -> None:
    permit = handoff_permit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    receipt = attempt.start(plan)
    proof = receipt.handoff_proof("transfer")
    (confirmed,) = _records(attempt.host)
    assert confirmed[-1] == receipt.verification_hash

    # Simulate external damage. Leave the verification hash matching the saved proof.
    change = _damage(permit, damage)
    with closing(sqlite3.connect(_path(permit))) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        result = db.execute(change.text, change.params)
        assert result.rowcount == 1

    reopened = replace(attempt, host=_host(tmp_path / "office"))
    _reject_recovery(reopened, plan)
    assert _records(reopened.host) == [confirmed]
    _disconnect_sources(permit)
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_handoff(proof)


def test_handoff_proof_is_specific_to_one_restore(tmp_path: Path) -> None:
    permit = handoff_permit(tmp_path)
    other = _copies(tmp_path / "second", permit.project, permit.binding)
    expected = _original(permit)
    first = ProjectWorkImport(lambda: permit)
    second = ProjectWorkImport(lambda: other)
    previous = first.apply(first.plan())
    current = second.apply(second.plan())
    assert previous.plan.binding == current.plan.binding
    assert previous.plan.manifest == current.plan.manifest
    assert previous.plan.descriptor != current.plan.descriptor

    old_proof = previous.handoff_proof("transfer")
    _disconnect_sources(permit, other.backup)
    repo = _reopen(other)
    assert repo.imported_handoff(current.handoff_proof("transfer")) == expected
    with pytest.raises(MutationError):
        repo.imported_handoff(old_proof)
