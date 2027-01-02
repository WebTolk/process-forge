"""Gate old SQL writers on new Work rehearsals and preserve sealed v5 copies."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.database import DatabaseError, DatabaseFactory, SqlStatement
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_attempt import WorkImportAttempt
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPlan,
)
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.import_store import (
    REHEARSAL_ID,
    ImportCheckpoint,
    _fingerprint,
)
from processforge_core.work.mutation_codec import digest, encode
from processforge_core.work.mutation_model import MutationError
from processforge_core.work.schema import work_migration_schema
from tests.work.test_catalog_import import (
    _TASK,
    _blocked_after_reopen,
    _change,
    _database,
    _disconnect_sources,
    _kit,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import _TASK_KEY, _extend, _reopen
from tests.work.test_handoff_rehearsal import _publish
from tests.work.test_selection_rehearsal import _SESSION, published_permit
from tests.work.test_work_attempt import _attempt, _host, _records
from tests.work.test_work_attempt_recovery import _without_integer_affinity
from tests.work.test_work_repository import Harness, ObservedDriver

_FEATURES = '["work-rehearsal-read-only"]'
_MISMATCH = "^work_import_checkpoint_mismatch$"
_PLAN = "^work_import_plan_mismatch$"
_NOT_READY = "^mutation_state_not_ready$"


def _stores(attempt: WorkImportAttempt) -> dict[Path, bytes]:
    """Compare durable bytes, excluding SQLite's transient shared memory."""
    return {
        path: path.read_bytes()
        for db in (_path(attempt.verify()), attempt.host.target.path)
        for path in (db, Path(str(db) + "-wal"), Path(str(db) + "-journal"))
        if path.exists() and path.stat().st_size
    }


def _plans(job: ProjectWorkImport) -> tuple[WorkImportPlan, WorkImportPlan]:
    current, catalog, _, restored = job._prepare(None)
    assert restored and job.plan() == current
    assert current.descriptor != catalog.descriptor
    return current, replace(current, descriptor=catalog.descriptor)


@pytest.mark.parametrize("empty", [True, False])
def test_old_approval_cannot_create_a_catalog(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan, old = _plans(job)
    cold = _stores(attempt)
    for operation in (job.inspect, job.apply, attempt.start, attempt.recover):
        with pytest.raises(MaintenanceError, match=_PLAN):
            operation(old)
        assert _records(attempt.host) == []
        assert _stores(attempt) == cold

    assert job.inspect(plan) is None
    receipt = attempt.start(plan)
    with closing(sqlite3.connect(_path(permit))) as sql:
        row = sql.execute(
            "SELECT s.protocol_version,s.required_features,s.plan_hash,"
            "m.descriptor_version,m.descriptor_hash,m.verification_hash "
            "FROM work_state s JOIN work_migrations m USING(migration_id)"
        ).fetchall()
        descriptor = plan.descriptor
        assert row == [
            (1, _FEATURES, descriptor, 6, descriptor, receipt.verification_hash)
        ]
    sealed = _stores(attempt)
    for operation in (job.inspect, job.apply, attempt.recover):
        with pytest.raises(MaintenanceError, match=_PLAN):
            operation(old)
    assert job.plan() == plan
    assert job.inspect(plan) == job.apply(plan) == receipt
    _blocked_after_reopen(permit)
    assert attempt.recover(plan) == attempt.recover(plan) == receipt
    assert _stores(attempt) == sealed


def _confirmed_v5(attempt: WorkImportAttempt, old: WorkImportPlan) -> str:
    """Recreate only the differing persisted values in an isolated fixture."""
    permit = attempt.verify()
    with _database(_path(permit), permit.binding).transaction() as sql:
        sql.execute(
            SqlStatement(
                "UPDATE work_state SET required_features='[]',plan_hash=?",
                (old.descriptor,),
            )
        )
        if old.entities:
            request = encode({"descriptor": old.descriptor, "manifest": old.manifest})
            values = (request.body.decode("utf-8"), digest(request))
            sql.execute(
                SqlStatement(
                    "UPDATE work_operations SET request_body=?,request_hash=?,"
                    "accepted_body=?,accepted_hash=?",
                    values + values,
                )
            )
        saved = _fingerprint(sql)
        sql.execute(
            SqlStatement(
                "UPDATE work_migrations SET descriptor_version=5,"
                "descriptor_hash=?,verification_hash=?",
                (old.descriptor, saved),
            )
        )
    with attempt.host.transaction() as sql:
        sql.execute(
            SqlStatement(
                "UPDATE host_work_attempts SET descriptor=?,verification_hash=?",
                (old.descriptor, saved),
            )
        )
    return saved


@pytest.mark.parametrize("empty", [True, False])
def test_previous_receipt_is_read_only(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    if not empty:
        _extend(permit, _TASK, expected_artifacts=["notes/report.md"])
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan, old = _plans(job)
    current = attempt.start(plan)
    saved = _confirmed_v5(attempt, old)
    assert saved != current.verification_hash
    before = _stores(attempt)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    observed = ObservedDriver()
    with patch.object(DatabaseFactory, "resolve_driver", return_value=observed):
        assert job.plan() == old
        receipt = job.inspect(old)
        assert receipt is not None and receipt.verification_hash == saved
        assert job.inspect(old) == job.apply(old) == receipt
        assert reopened.recover(old) == reopened.recover(old) == receipt
        with pytest.raises(MaintenanceError, match="^work_attempt_target_used$"):
            reopened.start(old)
        for operation in (job.inspect, job.apply, reopened.recover):
            with pytest.raises(MaintenanceError, match=_PLAN):
                operation(plan)
        assert observed.write_count == 0
    assert _stores(attempt) == before
    _disconnect_sources(permit)
    _blocked_after_reopen(permit)
    if not empty:
        repo = _reopen(permit)
        proof = receipt.proof(_TASK_KEY)
        assert repo.imported_record(proof)["id"] == "task"
        artifacts = receipt.artifact_proof("assignment", "task")
        assert repo.imported_artifacts(artifacts) == (
            ArtifactRef("/expected_artifacts/0", "notes/report.md"),
        )
        with pytest.raises(MutationError, match=_MISMATCH):
            repo.imported_record(replace(proof, descriptor_version=6))
    assert _stores(attempt) == before


@pytest.mark.parametrize("empty", [True, False])
def test_feature_loss_before_seal_rolls_back(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    before = _path(permit).read_bytes()
    finish = ImportCheckpoint.finish

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        result = checkpoint.sql.execute(
            SqlStatement(
                "UPDATE work_state SET required_features='[]' "
                "WHERE required_features=?",
                (_FEATURES,),
            )
        )
        assert result.affected_rows == 1
        return finish(checkpoint)

    with (
        patch.object(ImportCheckpoint, "finish", corrupt),
        pytest.raises(MaintenanceError, match=_MISMATCH),
    ):
        job.apply(plan)
    assert _path(permit).read_bytes() == before
    assert job.inspect(plan) is None
    assert job.apply(plan) == job.inspect(plan)


@pytest.mark.parametrize(
    ("damage", "read_code"),
    [
        ("UPDATE work_state SET required_features='[]'", _MISMATCH),
        (
            "UPDATE work_state SET required_features=CAST(required_features AS BLOB)",
            _NOT_READY,
        ),
        ("UPDATE work_state SET required_features='[ ]'", _NOT_READY),
        ("UPDATE work_state SET required_features='[\"future\"]'", _NOT_READY),
        ("UPDATE work_state SET migration_id=NULL", _MISMATCH),
        ("UPDATE work_state SET plan_hash=NULL", _MISMATCH),
        ("UPDATE work_migrations SET descriptor_version=5", _MISMATCH),
        ("UPDATE work_migrations SET descriptor_version=7", _MISMATCH),
        ("UPDATE work_migrations SET descriptor_hash=source_manifest_hash", _MISMATCH),
        (
            "UPDATE work_migrations SET migration_id='work-catalog-rehearsal-v4'",
            _MISMATCH,
        ),
    ],
)
def test_one_marker_cannot_change_version(
    tmp_path: Path, damage: str, read_code: str
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan = job.plan()
    proof = attempt.start(plan).proof(_TASK_KEY)
    _change(permit, damage)
    before = _stores(attempt)
    with pytest.raises(MaintenanceError, match=_MISMATCH):
        job.plan()
    for operation in (job.inspect, job.apply, attempt.recover):
        with pytest.raises(MaintenanceError, match=_MISMATCH):
            operation(plan)
    repo = _reopen(permit)
    with pytest.raises(MutationError, match=read_code):
        repo.imported_record(proof)
    if read_code == _NOT_READY:
        with pytest.raises(MutationError, match=_NOT_READY):
            repo.active_work()
    else:
        _blocked_after_reopen(permit)
    assert _stores(attempt) == before


def test_equal_real_is_not_a_descriptor_version(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan = job.plan()
    proof = attempt.start(plan).proof(_TASK_KEY)
    path = _path(permit)
    (ddl,) = work_migration_schema().statements
    with _without_integer_affinity(path, "work_migrations", ddl) as sql:
        sql.execute("PRAGMA ignore_check_constraints=ON")
        sql.execute("UPDATE work_migrations SET descriptor_version=6.0")
    with closing(sqlite3.connect(path)) as sql:
        assert sql.execute(
            "SELECT typeof(descriptor_version),descriptor_version FROM work_migrations"
        ).fetchone() == ("real", 6.0)
    before = _stores(attempt)
    for operation in (job.inspect, job.apply, attempt.recover):
        with pytest.raises(MaintenanceError, match=_MISMATCH):
            operation(plan)
    with pytest.raises(MutationError, match=_MISMATCH):
        _reopen(permit).imported_record(proof)
    _blocked_after_reopen(permit)
    assert _stores(attempt) == before


@pytest.mark.parametrize("empty", [True, False])
def test_local_downgrade_cannot_be_resealed(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan, old = _plans(job)
    receipt = attempt.start(plan)
    _change(permit, "UPDATE work_state SET required_features='[]'")
    _change(permit, "UPDATE work_migrations SET descriptor_version=5")
    if not empty:
        # Even with an unchanged verification hash, the saved proof pins the version.
        proof = receipt.proof(_TASK_KEY)
        with pytest.raises(MutationError, match=_MISMATCH):
            _reopen(permit).imported_record(proof)
    with _database(_path(permit), permit.binding).transaction() as sql:
        sql.execute(
            SqlStatement(
                "UPDATE work_migrations SET verification_hash=?", (_fingerprint(sql),)
            )
        )
    before = _stores(attempt)
    with pytest.raises(MaintenanceError, match=_MISMATCH):
        job.plan()
    for approved in (old, plan):
        with pytest.raises(MaintenanceError, match=_MISMATCH):
            attempt.recover(approved)
    _blocked_after_reopen(permit)
    assert _stores(attempt) == before


@pytest.mark.parametrize(
    "marker",
    [
        "features",
        "migration",
        "plan",
        "receipt",
        "operation-blob",
        "records",
        "wait",
        "handoff",
        "refs",
        "choice",
    ],
)
def test_surviving_marker_alone_blocks_writes(tmp_path: Path, marker: str) -> None:
    if marker == "choice":
        permit = published_permit(tmp_path)
    else:
        populated = marker in {"records", "refs", "operation-blob"}
        permit = _kit(tmp_path, empty=not populated)
    if marker == "wait":
        for root in (permit.project, permit.backup):
            _write(
                root / ".pf/continuations/legacy.yaml",
                id="legacy",
                status="waiting",
            )
    if marker == "handoff":
        _publish(permit, "waiting_for_agent", None)
    if marker == "refs":
        _extend(permit, _TASK, expected_artifacts=["notes/report.md"])
    job = ProjectWorkImport(lambda: permit)
    job.apply(job.plan())
    path = _path(permit)
    with closing(sqlite3.connect(path)) as sql, sql:
        sql.execute("PRAGMA foreign_keys=OFF")
        if marker != "features":
            sql.execute("UPDATE work_state SET required_features='[]'")
        if marker != "migration":
            sql.execute("UPDATE work_state SET migration_id=NULL")
        if marker != "plan":
            sql.execute("UPDATE work_state SET plan_hash=NULL")
        if marker != "receipt":
            sql.execute("DELETE FROM work_migrations")
        if marker != "records":
            sql.execute("DELETE FROM work_records")
        if marker != "wait":
            sql.execute("DELETE FROM work_continuation_records")
        if marker != "handoff":
            sql.execute("DELETE FROM work_handoff_records")
        if marker != "refs":
            sql.execute("DELETE FROM work_artifact_refs")
        if marker == "choice":
            assert sql.execute("SELECT COUNT(*) FROM work_bindings").fetchone() == (1,)
        sql.execute("DELETE FROM work_history")
        sql.execute("DELETE FROM work_operation_state")
        if marker == "operation-blob":
            changed = sql.execute(
                "UPDATE work_operations SET operation_id=CAST(operation_id AS BLOB) "
                "WHERE origin='legacy_import'"
            )
            assert changed.rowcount == 1
        else:
            sql.execute("DELETE FROM work_operations")
    before = path.read_bytes()
    _blocked_after_reopen(permit)
    assert path.read_bytes() == before


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_import_origin_blocks_replay_without_other_markers(
    tmp_path: Path, version: int
) -> None:
    store = Harness(tmp_path)
    key = f"work-catalog-rehearsal-v{version}"
    plan = store.plan([("run", "r", {})], op=key)
    assert store.repo.apply(plan).acceptance == "accepted"
    assert store.repo.apply(plan).acceptance == "replayed"
    store.execute("UPDATE work_operations SET origin='legacy_import'")
    store.reset()
    with pytest.raises(MutationError, match="^work_import_read_only$"):
        store.repo.apply(plan)
    assert store.driver.write_count == 0


def test_feature_blocks_both_replay_paths_on_compact_store(tmp_path: Path) -> None:
    store = Harness(tmp_path)
    plan = store.plan([("run", "r", {})], op=REHEARSAL_ID, key="request")
    assert store.repo.apply(plan).acceptance == "accepted"
    assert store.repo.apply(plan).acceptance == "replayed"
    store.execute("UPDATE work_state SET required_features=?", (_FEATURES,))
    before = store.dump()
    store.reset()
    with patch.object(store.repo, "_replay", side_effect=AssertionError):
        with pytest.raises(MutationError, match="^work_import_read_only$"):
            store.repo.apply(plan)
        with (
            patch.object(
                store.db, "transaction", side_effect=DatabaseError("database_io_failed")
            ),
            pytest.raises(MutationError, match="^mutation_outcome_unknown$"),
        ):
            store.repo.apply(plan)
    assert store.driver.write_count == 0
    assert store.dump() == before


def test_selection_proof_keeps_the_approved_version(tmp_path: Path) -> None:
    permit = published_permit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    proof = receipt.selection_proof(_SESSION)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    assert repo.imported_selection(proof)["session_id"] == _SESSION
    for version in (5, 6.0, 7):
        change: dict[str, Any] = {"descriptor_version": version}
        wrong = replace(proof.record, **change)
        with pytest.raises(MutationError, match=_MISMATCH):
            repo.imported_selection(replace(proof, record=wrong))
