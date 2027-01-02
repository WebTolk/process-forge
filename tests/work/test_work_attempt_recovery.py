"""Exercise the two Host commits independently of the project commit."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from processforge_core.database import (
    STORE_ENVELOPE_DDL,
    Database,
    DatabaseError,
    DatabaseFactory,
    SchemaManager,
    SqlRow,
    SqlSession,
    SqlStatement,
    SqlValue,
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
)
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
from tests.work.test_catalog_import import _blocked_after_reopen, _database, _kit, _path
from tests.work.test_work_attempt import _attempt, _host, _records
from tests.work.test_work_repository import ObservedDriver

_DATABASE_FAILURE = "^work_attempt_database_unconfirmed$"


def _installed(permit: WorkImportPermit) -> tuple[SqlRow, ...]:
    """Read the actual checkpoint, single import and ordered effects in one snapshot."""
    with (
        _database(_path(permit), permit.binding).read() as sql,
        sql.stream(SqlStatement("SELECT * FROM work_migrations")) as migrations,
        sql.stream(SqlStatement("SELECT * FROM work_operations")) as operations,
        sql.stream(SqlStatement("SELECT * FROM work_history ORDER BY seq")) as history,
    ):
        (checkpoint,) = migrations
        (operation,) = operations
        return checkpoint, operation, *history


def _interrupt_confirmation(
    attempt: WorkImportAttempt, plan: WorkImportPlan, *, committed: bool
) -> None:
    driver = ObservedDriver()
    host = Database(driver, attempt.host.target)
    transaction = host.transaction

    @contextmanager
    def interrupt() -> Iterator[SqlSession]:
        with transaction() as sql:
            yield sql
            row = sql.fetch_one(
                SqlStatement("SELECT verification_hash FROM host_work_attempts")
            )
            assert row is not None
            if row[0] is not None:
                if not committed:
                    raise DatabaseError("database_io_failed")
                # ObservedDriver raises only after sqlite3.Connection.commit returns.
                driver.native_commit_failure = True

    with (
        patch.object(host, "transaction", interrupt),
        patch.object(
            ProjectWorkImport,
            "apply",
            autospec=True,
            side_effect=ProjectWorkImport.apply,
        ) as apply,
        pytest.raises(MaintenanceError, match=_DATABASE_FAILURE),
    ):
        replace(attempt, host=host).start(plan)
    apply.assert_called_once()
    assert driver.write_count == 2
    assert not driver.native_commit_failure


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-reply"])
def test_final_host_commit_and_recovery(tmp_path: Path, committed: bool) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    _interrupt_confirmation(attempt, plan, committed=committed)

    installed = _installed(permit)
    checkpoint, operation, *history = installed
    assert operation["origin"] == "legacy_import"
    assert len(history) == plan.entities > 0
    receipt = ProjectWorkImport(attempt.verify).inspect(plan)
    assert receipt is not None
    assert receipt.verification_hash == checkpoint["verification_hash"]
    before = _path(permit).read_bytes()
    (saved,) = _records(_host(tmp_path / "office"))
    assert saved[-1] == (receipt.verification_hash if committed else None)

    project = ObservedDriver()
    host = ObservedDriver()
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        patch.object(DatabaseFactory, "resolve_driver", return_value=project),
    ):
        # A separate writer prevents BEGIN IMMEDIATE. No sleep or timing race.
        busy = Database(host, attempt.host.target, timeout_ms=0)
        with (
            attempt.host.transaction(),
            pytest.raises(MaintenanceError, match=_DATABASE_FAILURE),
        ):
            replace(attempt, host=busy).recover(plan)
        assert _records(busy) == [saved]
        revoked = replace(permit, safety=replace(permit.safety, evidence=()))
        with pytest.raises(MaintenanceError, match="^work_import_not_admitted$"):
            replace(attempt, verify=lambda: revoked).recover(plan)
        assert _records(busy) == [saved]

        for _ in range(2):
            reopened = Database(host, attempt.host.target)
            assert replace(attempt, host=reopened).recover(plan) == receipt
            assert _records(reopened) == [(*saved[:-1], receipt.verification_hash)]
            assert _installed(permit) == installed
    assert project.write_count == 0
    assert host.write_count == (0 if committed else 1)
    assert _path(permit).read_bytes() == before
    _blocked_after_reopen(permit)


def test_lost_registration_commit_does_not_authorize_apply(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    before = _path(permit).read_bytes()
    driver = ObservedDriver()
    driver.native_commit_failure = True
    host = Database(driver, attempt.host.target)
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        with pytest.raises(MaintenanceError, match=_DATABASE_FAILURE):
            replace(attempt, host=host).start(plan)
        assert not driver.native_commit_failure and driver.write_count == 1
        reopened = replace(attempt, host=_host(tmp_path / "office"))
        (pending,) = _records(reopened.host)
        assert pending[-1] is None
        with pytest.raises(MaintenanceError, match="^work_attempt_conflict$"):
            reopened.start(plan)
        with pytest.raises(MaintenanceError, match="^work_attempt_unconfirmed$"):
            reopened.recover(plan)
    assert _records(reopened.host) == [pending]
    assert _path(permit).read_bytes() == before


@pytest.mark.parametrize("index", [0, 1, 2], ids=["project", "attempt", "store"])
@pytest.mark.parametrize("collision", ["text", "blob", "ambiguous"])
def test_one_conflicting_key_blocks_registration_or_confirmation(
    tmp_path: Path, index: int, collision: str
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    if collision == "ambiguous":
        _interrupt_confirmation(attempt, plan, committed=False)
    before = _path(permit).read_bytes()
    key = (plan.binding.project_id, attempt.attempt_id, plan.binding.store_id)[index]
    other: list[SqlValue] = ["other", "1" * 32, "2" * 32]
    other[index] = key if collision == "text" else key.encode()
    with attempt.host.transaction() as sql:
        result = sql.execute(
            SqlStatement(
                "INSERT INTO host_work_attempts VALUES(?,?,?,?,?,?,?,?,NULL)",
                (
                    *other,
                    plan.binding.generation,
                    plan.descriptor,
                    plan.manifest,
                    plan.entities,
                    plan.members,
                ),
            )
        )
        assert result.affected_rows == 1
    saved = _records(attempt.host)
    assert len(saved) == (2 if collision == "ambiguous" else 1)
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    check = reopened.recover if collision == "ambiguous" else reopened.start
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        pytest.raises(MaintenanceError, match="^work_attempt_conflict$"),
    ):
        check(plan)
    assert _records(reopened.host) == saved
    assert _path(permit).read_bytes() == before


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE host_work_attempts SET generation=generation+1",
        "UPDATE host_work_attempts SET entities=entities+1",
        "UPDATE host_work_attempts SET members=members+1",
        "UPDATE host_work_attempts SET store_id=lower(hex(zeroblob(16)))",
        "DELETE FROM host_work_attempts",
    ],
)
def test_missing_or_changed_reservation_cannot_be_confirmed(
    tmp_path: Path, change: str
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    _interrupt_confirmation(attempt, plan, committed=False)
    installed = _installed(permit)
    with attempt.host.transaction() as sql:
        assert sql.execute(SqlStatement(change)).affected_rows == 1
    host = _host(tmp_path / "office")
    damaged = _records(host)
    with pytest.raises(MaintenanceError, match="^work_attempt_conflict$"):
        replace(attempt, host=host).recover(plan)
    assert _records(host) == damaged
    assert _installed(permit) == installed


def test_changed_workplace_uuid_blocks_a_matching_reservation(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    _interrupt_confirmation(attempt, plan, committed=False)
    installed = _installed(permit)
    (pending,) = _records(attempt.host)
    assert pending[-1] is None
    path = attempt.host.target.path
    with closing(sqlite3.connect(path)) as db, db:
        changed = db.execute("UPDATE pf_store_meta SET store_id=?", ("c" * 32,))
        assert changed.rowcount == 1
    with pytest.raises(MaintenanceError, match=_DATABASE_FAILURE):
        replace(attempt, host=_host(tmp_path / "office")).recover(plan)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM host_work_attempts").fetchall() == [pending]
    assert _installed(permit) == installed


@contextmanager
def _without_integer_affinity(
    path: Path, table: str, ddl: str
) -> Iterator[sqlite3.Connection]:
    # INTEGER affinity converts 1.0 back to 1. Write to a disposable database
    # without affinity, then restore the exact declaration before reopening.
    declare = "UPDATE sqlite_master SET sql=? WHERE name=?"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA writable_schema=ON")
        changed = ddl.replace("INTEGER", "BLOB")
        assert db.execute(declare, (changed, table)).rowcount == 1
    with closing(sqlite3.connect(path)) as db, db:
        yield db
        db.execute("PRAGMA writable_schema=ON")
        assert db.execute(declare, (ddl, table)).rowcount == 1


@pytest.mark.parametrize("index", [0, 1, 2], ids=["generation", "entities", "members"])
def test_equal_real_in_an_integer_field_is_not_an_exact_receipt(
    tmp_path: Path, index: int
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    receipt = attempt.start(plan)
    (confirmed,) = _records(attempt.host)
    counters: list[int | float] = [plan.binding.generation, plan.entities, plan.members]
    counters[index] = float(counters[index])

    path = attempt.host.target.path
    (ddl,) = WORK_ATTEMPT_SCHEMA.statements
    with _without_integer_affinity(path, "host_work_attempts", ddl) as db:
        db.execute(
            "UPDATE host_work_attempts SET generation=?,entities=?,members=?", counters
        )

    driver = ObservedDriver()
    host = Database(driver, attempt.host.target)
    with host.read() as sql:
        types = sql.fetch_one(
            SqlStatement(
                "SELECT typeof(generation),typeof(entities),typeof(members) "
                "FROM host_work_attempts"
            )
        )
    expected = ["integer"] * 3
    expected[index] = "real"
    assert types is not None and types.values == tuple(expected)
    assert _records(host) == [confirmed]  # Python compares the numbers as equal.
    with pytest.raises(MaintenanceError, match="^work_attempt_conflict$"):
        replace(attempt, host=host).recover(plan)
    assert driver.write_count == 0
    assert _records(host) == [confirmed]
    assert ProjectWorkImport(attempt.verify).inspect(plan) == receipt


@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE pf_store_meta RENAME TO original; "
        "CREATE VIEW pf_store_meta AS SELECT * FROM original",
        "ALTER TABLE pf_schema_versions RENAME TO original; "
        "CREATE VIEW pf_schema_versions AS SELECT namespace, "
        "CAST(version AS REAL) AS version, checksum FROM original",
    ],
)
def test_matching_metadata_from_a_view_cannot_attest_the_host(
    tmp_path: Path, change: str
) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    before = _path(permit).read_bytes()
    with closing(sqlite3.connect(attempt.host.target.path)) as db:
        db.executescript(change)
    with pytest.raises(MaintenanceError, match="^work_attempt_schema_unsupported$"):
        attempt.start(plan)
    assert _records(attempt.host) == []
    assert _path(permit).read_bytes() == before


def _assert_schema_refused(
    attempt: WorkImportAttempt, plan: WorkImportPlan, *, recover: bool = False
) -> None:
    host = attempt.host.target.path
    project = _path(attempt.verify())
    before = host.read_bytes(), project.read_bytes()
    check = attempt.recover if recover else attempt.start
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        pytest.raises(MaintenanceError) as failure,
    ):
        check(plan)
    assert failure.value.code == "work_attempt_schema_unsupported"
    assert (host.read_bytes(), project.read_bytes()) == before


@pytest.mark.parametrize("phase", ["start", "pending", "confirmed"])
def test_duplicate_schema_namespace(tmp_path: Path, phase: str) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    if phase == "pending":
        _interrupt_confirmation(attempt, plan, committed=False)
        (pending,) = _records(attempt.host)
        assert pending[-1] is None
    elif phase == "confirmed":
        receipt = attempt.start(plan)
        (confirmed,) = _records(attempt.host)
        assert confirmed[-1] == receipt.verification_hash

    schema = WORK_ATTEMPT_SCHEMA
    with closing(sqlite3.connect(attempt.host.target.path)) as db, db:
        db.execute(
            "INSERT INTO pf_schema_versions SELECT CAST(namespace AS BLOB),"
            "version+1,checksum FROM pf_schema_versions WHERE namespace=?",
            (schema.namespace,),
        )
        registrations = db.execute(
            "SELECT namespace,version,checksum FROM pf_schema_versions "
            "ORDER BY namespace"
        ).fetchall()
        assert registrations == [
            (schema.namespace, 1, schema.checksum),
            (schema.namespace.encode(), 2, schema.checksum),
        ]
    saved = _records(attempt.host)
    _assert_schema_refused(attempt, plan, recover=phase != "start")
    assert _records(attempt.host) == saved


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE pf_schema_versions SET namespace=CAST(namespace AS BLOB)",
        "UPDATE pf_schema_versions SET version=2",
        "UPDATE pf_schema_versions SET checksum='sha256:' || lower(hex(zeroblob(32)))",
    ],
    ids=["blob-only", "version", "checksum"],
)
def test_inexact_schema_registration(tmp_path: Path, change: str) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    with closing(sqlite3.connect(attempt.host.target.path)) as db, db:
        assert db.execute(change).rowcount == 1
    _assert_schema_refused(attempt, plan)


def test_equal_real_schema_version(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()
    path = attempt.host.target.path
    ddl = STORE_ENVELOPE_DDL[1]
    with _without_integer_affinity(path, "pf_schema_versions", ddl) as db:
        db.execute("UPDATE pf_schema_versions SET version=CAST(version AS REAL)")
    with closing(sqlite3.connect(path)) as db:
        version = db.execute(
            "SELECT typeof(version),version FROM pf_schema_versions"
        ).fetchone()
        assert version == ("real", 1.0)
    _assert_schema_refused(attempt, plan)


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_attempt_alongside_host_registry(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    registry = HostRegistry(tmp_path / "office")
    with ExecutionAdmission().workplace(registry.workplace):
        store_id = registry.ensure()
        before = registry.snapshot()
        host = registry._database(registry.path, store_id)
        SchemaManager().apply(host, (WORK_ATTEMPT_SCHEMA,))
        attempt = WorkImportAttempt(host, lambda: permit, "f" * 32)
        plan = ProjectWorkImport(attempt.verify).plan()
        receipt = attempt.start(plan)
        (saved,) = _records(host)
        assert saved[-1] == receipt.verification_hash
        assert attempt.recover(plan) == receipt
        assert _records(host) == [saved]
        assert registry.snapshot() == before
