"""Cross-store recovery of one offline Work catalog attempt."""

from __future__ import annotations

import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from processforge_core.database import (
    Database,
    DatabaseFactory,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaManager,
    SqlStatement,
)
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_attempt import (
    WORK_ATTEMPT_SCHEMA,
    WorkImportAttempt,
)
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportPlan,
    WorkImportReceipt,
)
from tests.work.test_catalog_import import _STORE, _blocked_after_reopen, _kit, _path


def _host(root: Path) -> Database:
    root.mkdir(exist_ok=True)
    identity = DatabaseIdentity("b" * 32, "workplace", "office")
    return Database(
        DatabaseFactory.resolve_driver(),
        DatabaseTarget(root / "host.sqlite3", identity),
        timeout_ms=3000,
    )


def _attempt(base: Path, permit: WorkImportPermit) -> WorkImportAttempt:
    host = _host(base / "office")
    SchemaManager().initialize(host, (WORK_ATTEMPT_SCHEMA,))
    return WorkImportAttempt(host, lambda: permit, "f" * 32)


def _records(host: Database) -> list[tuple[object, ...]]:
    with (
        host.read() as sql,
        sql.stream(SqlStatement("SELECT * FROM host_work_attempts")) as rows,
    ):
        return [row.values for row in rows]


@pytest.mark.parametrize("empty", [True, False])
def test_host_confirms_one_rehearsal_after_reopen(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    assert project.inspect(plan) is None
    receipt = attempt.start(plan)
    host = _host(tmp_path / "office")
    assert _records(host) == [
        (
            "project",
            attempt.attempt_id,
            permit.binding.store_id,
            permit.binding.generation,
            plan.descriptor,
            plan.manifest,
            plan.entities,
            plan.members,
            receipt.verification_hash,
        )
    ]
    assert replace(attempt, host=host).recover(plan) == project.inspect(plan) == receipt
    with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
        replace(attempt, attempt_id="1" * 32).recover(plan)
    _blocked_after_reopen(permit)


def test_identical_preexisting_checkpoint_is_not_adopted(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    receipt = project.apply(plan)
    with pytest.raises(MaintenanceError, match="work_attempt_target_used"):
        attempt.start(plan)
    with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
        attempt.recover(plan)
    assert _records(attempt.host) == []
    assert project.inspect(plan) == receipt


def test_lost_registration_reply_never_populates_a_blank_target(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    before = _path(permit).read_bytes()
    with patch.object(ProjectWorkImport, "apply", side_effect=InterruptedError):
        with pytest.raises(InterruptedError):
            attempt.start(plan)
    rows = _records(attempt.host)
    assert len(rows) == 1 and rows[0][-1] is None
    with pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"):
        attempt.recover(replace(plan, continuations=False))
    with pytest.raises(MaintenanceError, match="work_attempt_unconfirmed"):
        attempt.recover(plan)
    for candidate in (attempt, replace(attempt, attempt_id="0" * 32)):
        with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
            candidate.start(plan)
    assert _records(attempt.host) == rows
    assert _path(permit).read_bytes() == before


def test_commit_before_host_confirmation_is_recoverable(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()

    original = WorkImportAttempt._record

    def interrupt(
        self: WorkImportAttempt,
        current: WorkImportPlan,
        result: WorkImportReceipt | None,
    ) -> None:
        if result is not None:
            raise InterruptedError
        original(self, current, result)

    with patch.object(WorkImportAttempt, "_record", interrupt):
        with pytest.raises(InterruptedError):
            attempt.start(plan)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    (pending,) = _records(reopened.host)
    assert pending[-1] is None
    other = replace(plan.binding, generation=plan.binding.generation + 1)
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        for changed in (
            replace(plan, artifacts=False),
            replace(plan, members=plan.members + 1),
            replace(plan, binding=other),
        ):
            with pytest.raises(MaintenanceError, match="^work_import_plan_mismatch$"):
                reopened.recover(changed)
            assert _records(reopened.host) == [pending]
        receipt = reopened.recover(plan)
        assert reopened.recover(plan) == receipt
    assert _records(reopened.host) == [(*pending[:-1], receipt.verification_hash)]
    assert project.inspect(plan) == receipt


def test_replacing_project_with_original_backup_cannot_erase_history(
    tmp_path: Path,
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    attempt.start(plan)
    saved = _records(attempt.host)
    cold = permit.backup / _STORE
    shutil.copyfile(cold, _path(permit))
    with pytest.raises(MaintenanceError, match="work_attempt_unconfirmed"):
        attempt.recover(plan)
    with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
        attempt.start(plan)
    assert _path(permit).read_bytes() == cold.read_bytes()
    assert _records(attempt.host) == saved


@pytest.mark.parametrize("phase", ["start", "recover"])
def test_verify_again_on_every_call(tmp_path: Path, phase: str) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    if phase == "recover":
        attempt.start(plan)
    before = _records(attempt.host)
    revoked = replace(permit, safety=replace(permit.safety, state="unknown"))
    with pytest.raises(MaintenanceError, match="work_import_not_admitted"):
        getattr(replace(attempt, verify=lambda: revoked), phase)(plan)
    with pytest.raises(MaintenanceError, match="work_import_plan_mismatch"):
        getattr(attempt, phase)(replace(plan, descriptor="changed"))
    assert _records(attempt.host) == before


def test_mismatched_host_result_is_not_repaired(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    attempt.start(plan)
    with attempt.host.transaction() as sql:
        sql.execute(
            SqlStatement("UPDATE host_work_attempts SET verification_hash='bad'")
        )
    with pytest.raises(MaintenanceError, match="work_attempt_conflict"):
        attempt.recover(plan)
    assert _records(attempt.host)[0][-1] == "bad"


def test_reject_unsafe_host_and_foreign_schema(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    before = _path(permit).read_bytes()
    for bad in (
        replace(attempt, host=_host(permit.restore)),
        replace(attempt, attempt_id=""),
    ):
        with pytest.raises(MaintenanceError, match="work_import_not_admitted"):
            bad.start(plan)
    with closing(sqlite3.connect(attempt.host.target.path)) as conn:
        conn.execute("ALTER TABLE host_work_attempts ADD COLUMN extra TEXT")
    with pytest.raises(MaintenanceError, match="work_attempt_schema_unsupported"):
        attempt.start(plan)
    assert _path(permit).read_bytes() == before


def test_competing_host_attempts_do_not_share_an_acknowledgement(
    tmp_path: Path,
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()

    both_checked = Barrier(2, timeout=30)
    original = WorkImportAttempt._record

    def synchronize(
        self: WorkImportAttempt,
        current: WorkImportPlan,
        result: WorkImportReceipt | None,
    ) -> None:
        if result is None:
            both_checked.wait()
        original(self, current, result)

    def run(candidate: WorkImportAttempt) -> str:
        try:
            candidate.start(plan)
        except MaintenanceError as error:
            return error.code
        return candidate.attempt_id

    other = replace(attempt, attempt_id="2" * 32)
    with (
        patch.object(WorkImportAttempt, "_record", synchronize),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        outcomes = list(pool.map(run, (attempt, other)))
    saved = _records(attempt.host)
    assert len(saved) == 1 and saved[0][1] in outcomes
    assert "work_attempt_conflict" in outcomes
