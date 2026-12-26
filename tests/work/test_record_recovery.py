"""Verify complete Work records across rollback, reopen and host recovery."""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from processforge_core.database import DatabaseFactory, SqlSession, SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_import import ProjectWorkImport
from processforge_core.work.import_store import REHEARSAL_ID, ImportCheckpoint
from processforge_core.work.mutation_codec import digest, encode
from processforge_core.work.mutation_model import MutationError
from tests.work.test_catalog_import import (
    _TASK,
    _blocked_after_reopen,
    _change,
    _copies,
    _database,
    _disconnect_sources,
    _kit,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import (
    _RUN_KEY,
    _TASK_KEY,
    _extend,
    _reopen,
)
from tests.work.test_work_attempt import _attempt, _host, _records
from tests.work.test_work_repository import ObservedDriver


def _replace_body(sql: SqlSession) -> None:
    """Change only an unprojected value and supply a matching local checksum."""
    row = sql.fetch_one(
        SqlStatement(
            "SELECT body FROM work_records WHERE kind='assignment' AND entity_id='task'"
        )
    )
    assert row is not None
    original = row["body"]
    assert isinstance(original, str) and "original" in original
    body = original.replace("original", "modified")
    result = sql.execute(
        SqlStatement(
            "UPDATE work_records SET body=?,body_hash=? "
            "WHERE kind='assignment' AND entity_id='task'",
            (body, "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()),
        )
    )
    assert result.affected_rows == 1


def test_rehashed_body_before_seal_rolls_back_both_representations(
    tmp_path: Path,
) -> None:
    permit = _kit(tmp_path)
    task = _extend(permit, _TASK, future={"note": "original"})
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    verify = ImportCheckpoint._verify

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        _replace_body(checkpoint.sql)
        return verify(checkpoint)

    with patch.object(ImportCheckpoint, "_verify", corrupt):
        with pytest.raises(MaintenanceError, match="^work_import_record_mismatch$"):
            job.apply(plan)
    with _database(_path(permit), permit.binding).read() as sql:
        remaining = sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM work_records UNION ALL SELECT 1 FROM work_entities "
                "UNION ALL SELECT 1 FROM work_history "
                "UNION ALL SELECT 1 FROM work_state "
                "UNION ALL SELECT 1 FROM work_migrations LIMIT 1"
            )
        )
        assert remaining is None
    receipt = job.apply(plan)
    _disconnect_sources(permit)
    assert _reopen(permit).imported_record(receipt.proof(_TASK_KEY)) == task


@pytest.mark.parametrize("damage", ["missing", "rehashed"])
def test_damage_denies_recovery_and_saved_proof(tmp_path: Path, damage: str) -> None:
    permit = _kit(tmp_path)
    _extend(permit, _TASK, future={"note": "original"})
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    receipt = attempt.start(plan)
    proof = receipt.proof(_TASK_KEY)
    confirmed = _records(attempt.host)
    with _database(_path(permit), permit.binding).transaction() as sql:
        if damage == "missing":
            removed = sql.execute(
                SqlStatement(
                    "DELETE FROM work_records "
                    "WHERE kind='assignment' AND entity_id='task'"
                )
            )
            assert removed.affected_rows == 1
        else:
            _replace_body(sql)

    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        with pytest.raises(MaintenanceError, match="^work_import_record_mismatch$"):
            attempt.recover(plan)
    assert _records(attempt.host) == confirmed
    _disconnect_sources(permit)
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_record(proof)


def test_proof_is_specific_to_one_receipt_and_store(tmp_path: Path) -> None:
    """Even byte-identical sources cannot transfer proof to a second restore."""
    permit = _kit(tmp_path)
    other = _copies(tmp_path / "second", permit.project, permit.binding)
    first = ProjectWorkImport(lambda: permit)
    second = ProjectWorkImport(lambda: other)
    receipt = first.apply(first.plan())
    previous = receipt.proof(_TASK_KEY)
    current = second.apply(second.plan()).proof(_TASK_KEY)
    assert previous.binding == current.binding
    assert previous.manifest == current.manifest
    assert previous.body_hash == current.body_hash
    assert previous.projection_hash == current.projection_hash
    assert previous.descriptor != current.descriptor
    _disconnect_sources(permit, other.backup)
    repo = _reopen(other)
    assert repo.imported_record(current)["id"] == "task"
    with pytest.raises(FrozenInstanceError):
        setattr(current, "key", _RUN_KEY)
    foreign = replace(current.binding, store_id="c" * 32)
    for invalid in (
        previous,
        replace(current, binding=foreign),
        replace(current, key=_RUN_KEY),
        replace(current, descriptor=previous.descriptor),
        replace(current, manifest=current.descriptor),
        replace(current, verification_hash=current.manifest),
        replace(current, body_hash=current.manifest),
        replace(current, projection_hash=current.manifest),
    ):
        with pytest.raises(MutationError):
            repo.imported_record(invalid)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_state SET readiness='blocked'",
        "UPDATE work_entities SET changed_seq=99 WHERE entity_id='task'",
        "UPDATE work_entities SET source_order='other' WHERE entity_id='task'",
        "UPDATE work_migrations SET verification_hash=source_manifest_hash",
        "DELETE FROM work_migrations",
    ],
)
def test_saved_proof_requires_verified_state(tmp_path: Path, damage: str) -> None:
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    proof = job.apply(job.plan()).proof(_TASK_KEY)
    _disconnect_sources(permit)
    _change(permit, damage)
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_record(proof)


@pytest.mark.parametrize(
    "legacy", ["work-catalog-rehearsal-v1", "work-catalog-rehearsal-v2"]
)
def test_old_checkpoint_alone_keeps_writes_closed(tmp_path: Path, legacy: str) -> None:
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    proof = job.apply(job.plan()).proof(_TASK_KEY)
    _disconnect_sources(permit)
    with _database(_path(permit), permit.binding).transaction() as sql:
        changed = sql.execute(
            SqlStatement(
                "UPDATE work_migrations SET migration_id=? WHERE migration_id=?",
                (legacy, REHEARSAL_ID),
            )
        )
        assert changed.affected_rows == 1
        sql.execute(SqlStatement("UPDATE work_state SET migration_id=?", (legacy,)))
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_record(proof)
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    _blocked_after_reopen(permit)


def test_only_unbound_wait_still_fences_normal_writers(tmp_path: Path) -> None:
    """A surviving v1 body fences even a catalog with no import operation."""
    permit = _kit(tmp_path, empty=True)
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/continuations/legacy.yaml",
            schema_version=1,
            id="legacy",
            status="waiting",
        )
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert (plan.entities, plan.continuations, plan.selections) == (0, 1, 0)
    job.apply(plan)
    _disconnect_sources(permit)
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    _change(permit, "DELETE FROM work_migrations")
    _blocked_after_reopen(permit)


def test_rehashed_projection_cannot_replace_the_proven_one(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    proof = job.apply(job.plan()).proof(_TASK_KEY)
    _disconnect_sources(permit)
    changed = encode({"id": "task", "run_id": "closed", "status": "blocked"})
    with _database(_path(permit), permit.binding).transaction() as sql:
        result = sql.execute(
            SqlStatement(
                "UPDATE work_entities SET payload=?,payload_hash=?,"
                "status_raw='blocked' "
                "WHERE kind='assignment' AND entity_id='task'",
                (changed.body.decode("utf-8"), digest(changed)),
            )
        )
        assert result.affected_rows == 1
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_record(proof)


def test_lost_commit_reply_recovers_proof_without_reimport(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    task = _extend(permit, _TASK, future={"recovery": ["один", "два"]})
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    # The host already has its own driver. Fail after the project commit only.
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
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    (pending,) = _records(reopened.host)
    assert pending[-1] is None
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        receipt = reopened.recover(plan)
    assert _records(reopened.host) == [(*pending[:-1], receipt.verification_hash)]
    _disconnect_sources(permit)
    repo = _reopen(permit)
    assert repo.imported_record(receipt.proof(_TASK_KEY)) == task
    assert len(repo.history(_TASK_KEY).records) == 1
