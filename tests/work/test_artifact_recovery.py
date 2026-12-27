"""Check atomic publication and recovery of historical Work artifact references."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from processforge_core.database import DatabaseFactory, SqlSession, SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_attempt import WorkImportAttempt
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportPlan,
    WorkImportReceipt,
)
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.import_store import ImportCheckpoint, _fingerprint
from processforge_core.work.mutation_model import MutationError
from tests.work.test_catalog_import import (
    _TASK,
    _blocked_after_reopen,
    _change,
    _database,
    _disconnect_sources,
    _kit,
    _path,
)
from tests.work.test_full_rehearsal import _extend, _reopen
from tests.work.test_handoff_recovery import _lose_reply
from tests.work.test_handoff_rehearsal import _publish
from tests.work.test_work_attempt import _attempt, _records
from tests.work.test_work_repository import ObservedDriver

_CHECKPOINT = "work-catalog-rehearsal-v5"
_MISMATCH = "^work_import_artifact_mismatch$"
_PATH = "reports/result.md"
_SCOPE = "/coordination_requirements/scope_handoff"
_EVIDENCE = "/stage_execution/evidence/0"
_HANDOFF_HASH = "sha256:" + "a" * 64
_EVIDENCE_HASH = "sha256:" + "b" * 64
_OWNER = " WHERE owner_kind='assignment' AND owner_id='task'"
_POSITION = _OWNER + " AND ordinal=?"


@pytest.fixture(name="permit")
def _artifact_permit(tmp_path: Path) -> WorkImportPermit:
    kit = _kit(tmp_path)
    _extend(kit, ".pf/assignments/first-assignment.yaml", expected_artifacts=[_PATH])
    _extend(
        kit,
        _TASK,
        expected_artifacts=[_PATH],
        coordination_requirements={
            "scope_handoff": {"path": _PATH, "checksum": _HANDOFF_HASH}
        },
        stage_execution={
            "evidence": [
                {
                    "kind": "artifact",
                    "artifact_id": "result",
                    "path": _PATH,
                    "sha256": _EVIDENCE_HASH,
                }
            ]
        },
    )
    return kit


def _check_recovered(permit: WorkImportPermit, receipt: WorkImportReceipt) -> None:
    proof = receipt.artifact_proof("assignment", "task")
    _disconnect_sources(permit)
    refs = _reopen(permit).imported_artifacts(proof)
    assert tuple(ref for ref in refs if ref.slot in {_SCOPE, _EVIDENCE}) == (
        ArtifactRef(_SCOPE, _PATH, version="handoff", checksum=_HANDOFF_HASH),
        ArtifactRef(_EVIDENCE, _PATH, "result", "evidence", _EVIDENCE_HASH),
    )


def _damage(sql: SqlSession, damage: str) -> None:
    """Change one group without changing the owner or its stored proof."""
    statement = SqlStatement(
        "SELECT slot,ordinal FROM work_artifact_refs" + _OWNER + " ORDER BY ordinal"
    )
    positions: dict[str, int] = {}
    with sql.stream(statement) as rows:
        for row in rows:
            slot, ordinal = row["slot"], row["ordinal"]
            assert isinstance(slot, str) and slot not in positions
            assert type(ordinal) is int and ordinal == len(positions)
            positions[slot] = ordinal
    scope, evidence = positions[_SCOPE], positions[_EVIDENCE]
    spare = max(positions.values()) + 1
    if damage == "order":
        # Swap complete occurrences without a transient primary key collision.
        move = "UPDATE work_artifact_refs SET ordinal=?" + _POSITION
        for pair in ((spare, scope), (scope, evidence), (evidence, spare)):
            assert sql.execute(SqlStatement(move, pair)).affected_rows == 1
        return

    changes = {
        "missing": SqlStatement(
            "DELETE FROM work_artifact_refs" + _POSITION, (evidence,)
        ),
        "extra": SqlStatement(
            "INSERT INTO work_artifact_refs "
            "(project_id,owner_kind,owner_id,ordinal,generation,owner_hash,"
            "slot,path,artifact_id,version,checksum,size,reason) "
            "SELECT project_id,owner_kind,owner_id,?,generation,owner_hash,"
            "'/stage_execution/evidence/1',path,artifact_id,version,checksum,"
            "size,reason FROM work_artifact_refs" + _POSITION,
            (spare, evidence),
        ),
        "version": SqlStatement(
            "UPDATE work_artifact_refs SET version='declared'" + _POSITION, (scope,)
        ),
        "checksum": SqlStatement(
            "UPDATE work_artifact_refs SET checksum=?" + _POSITION,
            (_HANDOFF_HASH, evidence),
        ),
        "path": SqlStatement(
            "UPDATE work_artifact_refs SET path='other.md'" + _POSITION, (scope,)
        ),
        "slot": SqlStatement(
            "UPDATE work_artifact_refs SET slot=?" + _POSITION,
            ("/stage_execution/evidence/1", evidence),
        ),
        "artifact_id": SqlStatement(
            "UPDATE work_artifact_refs SET artifact_id='other'" + _POSITION,
            (evidence,),
        ),
        "owner_hash": SqlStatement(
            "UPDATE work_artifact_refs SET owner_hash=?" + _POSITION,
            (_EVIDENCE_HASH, scope),
        ),
        "generation": SqlStatement(
            "UPDATE work_artifact_refs SET generation=generation+1" + _POSITION,
            (evidence,),
        ),
    }
    assert sql.execute(changes[damage]).affected_rows == 1


@pytest.mark.parametrize("damage", ["missing", "extra", "order", "checksum"])
def test_artifact_damage_before_seal_rolls_back(
    permit: WorkImportPermit, damage: str
) -> None:
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    before = _path(permit).read_bytes()
    verify = ImportCheckpoint._verify
    injected = False

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        nonlocal injected
        _damage(checkpoint.sql, damage)
        injected = True
        return verify(checkpoint)

    with (
        patch.object(ImportCheckpoint, "_verify", corrupt),
        pytest.raises(MaintenanceError, match=_MISMATCH),
    ):
        job.apply(plan)
    assert injected
    assert _path(permit).read_bytes() == before
    assert job.inspect(plan) is None
    _check_recovered(permit, job.apply(plan))


def _reject_recovery(attempt: WorkImportAttempt, plan: WorkImportPlan) -> None:
    permit = attempt.verify()
    damaged = _path(permit).read_bytes()
    saved = _records(attempt.host)
    job = ProjectWorkImport(attempt.verify)
    with pytest.raises(MaintenanceError, match=_MISMATCH):
        job.apply(plan)
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        with pytest.raises(MaintenanceError, match=_MISMATCH):
            job.inspect(plan)
        with pytest.raises(MaintenanceError, match=_MISMATCH):
            attempt.recover(plan)
    assert _records(attempt.host) == saved
    assert _path(permit).read_bytes() == damaged
    for root in (permit.project, permit.backup):
        assert inventory(root).fingerprint == plan.manifest


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "extra",
        "order",
        "version",
        "checksum",
        "path",
        "slot",
        "artifact_id",
        "owner_hash",
        "generation",
    ],
)
def test_damage_blocks_retry_but_spares_other_owners(
    tmp_path: Path, permit: WorkImportPermit, damage: str
) -> None:
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    receipt = attempt.start(plan)
    proof = receipt.artifact_proof("assignment", "task")
    other = receipt.artifact_proof("assignment", "first-assignment")
    with _database(_path(permit), permit.binding).transaction() as sql:
        _damage(sql, damage)

    _reject_recovery(attempt, plan)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    # The checkpoint still agrees with the host. Check the requested group itself.
    with pytest.raises(MutationError, match=_MISMATCH):
        repo.imported_artifacts(proof)
    assert ArtifactRef("/expected_artifacts/0", _PATH) in repo.imported_artifacts(other)


def test_lost_reply_recovers_only_the_reserved_attempt(
    tmp_path: Path, permit: WorkImportPermit
) -> None:
    attempt, plan = _lose_reply(tmp_path, permit)
    committed = _path(permit).read_bytes()
    (pending,) = _records(attempt.host)
    assert pending[-1] is None
    observed = ObservedDriver()
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        patch.object(DatabaseFactory, "resolve_driver", return_value=observed),
    ):
        with pytest.raises(MaintenanceError, match="^work_attempt_conflict$"):
            replace(attempt, attempt_id="1" * 32).recover(plan)
        assert _records(attempt.host) == [pending]
        receipt = attempt.recover(plan)
        assert attempt.recover(plan) == receipt
    assert observed.write_count == 0
    assert _path(permit).read_bytes() == committed
    assert _records(attempt.host) == [(*pending[:-1], receipt.verification_hash)]
    _check_recovered(permit, receipt)


@pytest.mark.parametrize("damage", ["version", "checksum", "order"])
def test_local_reseal_cannot_confirm_changed_artifacts(
    tmp_path: Path, permit: WorkImportPermit, damage: str
) -> None:
    attempt, plan = _lose_reply(tmp_path, permit)
    (pending,) = _records(attempt.host)
    assert pending[-1] is None
    original = ProjectWorkImport(attempt.verify).inspect(plan)
    assert original is not None
    proof = original.artifact_proof("assignment", "task")
    with _database(_path(permit), permit.binding).transaction() as sql:
        _damage(sql, damage)
        changed = _fingerprint(sql)
        assert changed != original.verification_hash
        reseal = SqlStatement(
            "UPDATE work_migrations SET verification_hash=? "
            "WHERE migration_id=? AND verification_hash=?",
            (changed, _CHECKPOINT, original.verification_hash),
        )
        assert sql.execute(reseal).affected_rows == 1

    _reject_recovery(attempt, plan)
    assert _records(attempt.host) == [pending]
    _disconnect_sources(permit)
    # The saved proof rejects the changed checkpoint before reading any group.
    with pytest.raises(MutationError, match="^work_import_checkpoint_mismatch$"):
        _reopen(permit).imported_artifacts(proof)


@pytest.mark.parametrize(
    ("damage", "retry_code", "read_code"),
    [
        (
            "DELETE FROM pf_schema_versions WHERE namespace='work_artifact_refs'",
            "work_import_schema_unsupported",
            "mutation_schema_unsupported",
        ),
        (
            "DROP TABLE work_artifact_refs",
            "mutation_schema_unsupported",
            "mutation_schema_unsupported",
        ),
        (
            "DELETE FROM work_records WHERE kind='assignment' AND entity_id='task'",
            "work_import_record_mismatch",
            "work_import_incomplete",
        ),
        (
            "UPDATE work_entities SET source_order='other' "
            "WHERE kind='assignment' AND entity_id='task'",
            "work_import_projection_mismatch",
            "work_import_projection_mismatch",
        ),
        (
            "UPDATE work_migrations SET migration_id='work-catalog-rehearsal-v4',"
            "descriptor_version=4",
            "work_import_checkpoint_mismatch",
            "work_import_checkpoint_mismatch",
        ),
    ],
)
def test_artifact_checks_preserve_schema_and_owner_failures(
    permit: WorkImportPermit, damage: str, retry_code: str, read_code: str
) -> None:
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    proof = job.apply(plan).artifact_proof("assignment", "task")
    _change(permit, damage)
    with pytest.raises(MaintenanceError, match=f"^{retry_code}$"):
        job.inspect(plan)
    _disconnect_sources(permit)
    with pytest.raises(MutationError, match=f"^{read_code}$"):
        _reopen(permit).imported_artifacts(proof)


def test_case_changed_artifact_table_alone_blocks_writes(tmp_path: Path) -> None:
    # A handoff without physical Runs creates no compact import operation.
    kit = _kit(tmp_path, empty=True)
    _publish(kit, "waiting_for_agent", None)
    job = ProjectWorkImport(lambda: kit)
    plan = job.plan()
    assert plan.entities == 0 and plan.artifacts > 0
    job.apply(plan)
    _disconnect_sources(kit)
    path = _path(kit)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE work_state SET migration_id=NULL,plan_hash=NULL")
        db.execute("DELETE FROM work_migrations")
        db.execute("DELETE FROM work_handoff_records")
        db.execute("ALTER TABLE work_artifact_refs RENAME TO interlude")
        db.execute("ALTER TABLE interlude RENAME TO WORK_ARTIFACT_REFS")
        assert db.execute("SELECT 1 FROM work_operations").fetchone() is None
        count = db.execute("SELECT COUNT(*) FROM WORK_ARTIFACT_REFS").fetchone()
        assert count == (plan.artifacts,)
    before = path.read_bytes()
    _blocked_after_reopen(kit)
    assert path.read_bytes() == before
