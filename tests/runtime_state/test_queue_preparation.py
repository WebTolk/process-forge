"""Exercise the first B4 binding and restart against real disposable registries."""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from processforge_core.database import DatabaseError, SchemaManager, SQLiteDriver
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.queue_preparation import (
    QueuePermit,
    QueuePreparation,
)
from processforge_core.runtime.due_queue import DUE_OWNER, DUE_SCHEMA, DueQueue
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Cursor, Key, Source
from processforge_core.runtime.workplace_state import SCHEMA, WorkplaceState
from processforge_core.runtime_service_state import RuntimeServiceStateStore
from tests.runtime_state.workplace import APPROVAL

KEY = Key("inspect", ("run", "task", "attempt"))


@pytest.fixture
def permit(tmp_path: Path) -> QueuePermit:
    """Freeze a published Host with diagnostic and pending facts but no queue."""
    root = tmp_path / "workplace"
    host = HostRegistry(root)
    host.initialize_new_workplace()
    with ExecutionAdmission().workplace(root):
        host.put_capture("g", {}, "raw", {"retry_at": 1})
    History(root, "workplace").append("sample", "event", {"due_at": 1})
    RuntimeServiceStateStore().write(
        root / "runtime/pf-runtime/service.json",
        {"status": "stopped", "scheduler": {"jobs": {"inspector": {"last_run": 1}}}},
    )
    store_id = host._marker()
    assert store_id
    backup = tmp_path / "backup"
    shutil.copytree(root, backup)
    return QueuePermit(
        root, backup, Source(DUE_OWNER, str(UUID(store_id)), 7), APPROVAL
    )


def _job(permit: QueuePermit) -> QueuePreparation:
    return QueuePreparation(lambda: permit)


def _queue(permit: QueuePermit, now: int) -> DueQueue:
    database = History(permit.workplace, "workplace").database()
    assert database is not None
    return DueQueue(database, permit.source, lambda: now)


def test_empty_first_binding_and_lost_response(permit: QueuePermit) -> None:
    """An independently repeated approval confirms exactly one empty binding."""
    root = permit.workplace
    host = HostRegistry(root)
    original = host.path.read_bytes()
    approvals: list[Source] = []

    def authorize() -> QueuePermit:
        assert not ExecutionAdmission.held(None, root)
        approvals.append(permit.source)
        return permit

    job = QueuePreparation(authorize)
    plan = job.plan()
    assert host.path.read_bytes() == original
    assert job.apply(plan) == Cursor(permit.source, 0)
    committed = host.path.read_bytes()
    assert committed != original
    other = QueuePreparation(authorize)
    assert other.plan() == plan
    assert other.apply(plan) == Cursor(permit.source, 0)
    assert approvals == [permit.source] * 4
    assert host.path.read_bytes() == committed
    assert HostRegistry(permit.backup).path.read_bytes() == original
    assert _queue(permit, 100).next_due() is None
    with History(root, "workplace").connection() as con:
        assert con is not None
        assert con.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert con.execute("SELECT raw_id FROM host_captures").fetchall() == [("raw",)]
        assert con.execute(
            "SELECT kind,stream,position FROM history_records ORDER BY seq"
        ).fetchall() == [("sample", "event", 1), ("workplace_cutover", DUE_OWNER, 1)]


def test_restore_busy_queue(permit: QueuePermit) -> None:
    """Continue the saved turn, expired lease and later signal after a cold restore."""
    job = _job(permit)
    plan = job.plan()
    job.apply(plan)
    queue = _queue(permit, 100)
    queue.enqueue("a", KEY)
    budgets = {"a": 1, "b": 1}
    (lost,) = queue.reserve(budgets, limit=1, ttl=10)
    queue.enqueue("b", KEY, due_at=110)
    queue.enqueue("a", KEY, due_at=150)
    root = permit.workplace
    saved = root.with_name("busy")
    shutil.copytree(root, saved)
    root.rename(root.with_name("paused"))
    shutil.copytree(saved, root)
    restored = _queue(permit, 110)
    assert restored.next_due() == 110
    with pytest.raises(MaintenanceError, match="queue_preparation_conflict"):
        job.apply(plan)
    assert not restored.acknowledge(lost)
    first, second = restored.reserve(budgets, limit=2, ttl=5)
    assert [(r.project_id, r.revision) for r in (first, second)] == [("b", 2), ("a", 3)]
    assert second.key == lost.key and second.nonce != lost.nonce
    assert restored.acknowledge(first) and restored.acknowledge(second)
    assert restored.next_due() == 150
    ready = _queue(permit, 150)
    (last,) = ready.reserve(budgets, limit=1, ttl=1)
    assert last.project_id == "a" and last.revision == 4 and ready.acknowledge(last)
    assert ready.next_due() is None
    # Successful use is visible in the cursor even after the last key is gone.
    before = HostRegistry(root).path.read_bytes()
    with pytest.raises(MaintenanceError, match="queue_preparation_conflict"):
        job.apply(plan)
    assert HostRegistry(root).path.read_bytes() == before


@pytest.mark.parametrize(
    ("owner", "method"),
    [(SchemaManager, "_register"), (WorkplaceState, "bind"), (History, "insert")],
)
def test_transaction_interrupted(
    permit: QueuePermit, owner: type, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Abort after each of DDL, binding and receipt. No partial state survives."""
    job = _job(permit)
    plan = job.plan()
    original = getattr(owner, method)
    interrupted: list[str] = []

    def stop(con, *args, **kwargs):
        original(con, *args, **kwargs)
        assert con.in_transaction and ExecutionAdmission.held(None, permit.workplace)
        interrupted.append(method)
        raise sqlite3.OperationalError("abort transaction")

    with monkeypatch.context() as scoped:
        scoped.setattr(owner, method, staticmethod(stop))
        with pytest.raises(DatabaseError):
            job.apply(plan)
    assert interrupted == [method]
    assert (
        HostRegistry(permit.workplace).path.read_bytes()
        == HostRegistry(permit.backup).path.read_bytes()
    )
    assert job.apply(plan) == Cursor(permit.source, 0)


def test_authority_and_original_plan(permit: QueuePermit) -> None:
    """Never use the client's proposed plan as a grant, including on replay."""
    root, source = permit.workplace, permit.source
    authorized = _job(permit)
    plan = authorized.plan()

    def revoked() -> QueuePermit:
        raise PermissionError("private host detail")

    with pytest.raises(MaintenanceError, match="not_admitted"):
        QueuePreparation(revoked).plan()
    with pytest.raises(MaintenanceError, match="target_invalid"):
        QueuePreparation(
            lambda: replace(permit, source=replace(source, database_uuid=str(uuid4())))
        ).plan()
    with pytest.raises(MaintenanceError, match="plan_changed"):
        authorized.apply(replace(plan, checkpoint="different"))
    for approved in (False, True):
        if approved:
            authorized.apply(plan)
        before = HostRegistry(root).path.read_bytes()
        with pytest.raises(MaintenanceError, match="not_admitted"):
            QueuePreparation(revoked).apply(plan)
        for changed in (
            replace(permit, source=replace(source, owner="other")),
            replace(permit, source=replace(source, generation=8)),
            replace(permit, safety=replace(APPROVAL, evidence=())),
            replace(permit, safety=replace(APPROVAL, generation="another")),
            replace(permit, backup=root),
        ):
            with pytest.raises(MaintenanceError):
                _job(changed).apply(plan)
        assert before == HostRegistry(root).path.read_bytes()
    with HostRegistry(permit.backup).path.open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(MaintenanceError, match="plan_changed"):
        authorized.apply(plan)
    with pytest.raises(MaintenanceError, match="conflict"):
        authorized.plan()


@pytest.mark.parametrize("damage", ["running", "lock", "journal", "wal", "link"])
def test_cold_before_sqlite(
    permit: QueuePermit, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject active, linked or uncheckpointed inputs without opening either DB."""
    root = permit.workplace
    job = _job(permit)
    plan = job.plan()
    path = HostRegistry(root).path
    copy = HostRegistry(permit.backup).path
    if damage == "running":
        RuntimeServiceStateStore().write(
            root / "runtime/pf-runtime/service.json", {"status": "ready"}
        )
    elif damage == "lock":
        (permit.backup / "runtime/pf-runtime/runtime.lock").touch()
    elif damage == "journal":
        Path(str(path) + "-journal").write_bytes(b"unknown")
    elif damage == "wal":
        Path(str(copy) + "-wal").write_bytes(b"unknown")
    else:
        copy.rename(copy.with_suffix(".old"))
        copy.hardlink_to(path)

    def unexpected(*args, **kwargs):
        pytest.fail("SQLite opened an unverified input")

    before = path.read_bytes(), copy.read_bytes()
    monkeypatch.setattr(SQLiteDriver, "_connect", unexpected)
    with pytest.raises(MaintenanceError):
        job.apply(plan)
    assert (path.read_bytes(), copy.read_bytes()) == before


@pytest.mark.parametrize("damage", ["binding", "schema", "table", "trigger", "version"])
def test_refuse_preexisting_state(permit: QueuePermit, damage: str) -> None:
    """Even a matching backup cannot authorize adopting another publisher's work."""
    root = permit.workplace
    with History(root, "workplace").write_connection() as con:
        if damage == "trigger":
            con.execute(
                "CREATE TRIGGER side_effect AFTER INSERT ON history_records "
                "BEGIN DELETE FROM host_captures; END"
            )
        elif damage == "table":
            con.execute("CREATE TABLE runtime_rechecks(id INTEGER)")
        else:
            SchemaManager._register(con, (SCHEMA,))
            if damage == "schema":
                SchemaManager._register(con, (DUE_SCHEMA,))
            elif damage == "version":
                con.execute(
                    "UPDATE pf_schema_versions SET version=2 WHERE namespace=?",
                    (SCHEMA.namespace,),
                )
            else:
                con.execute(
                    "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,9)",
                    (DUE_OWNER,),
                )
    new = replace(permit, backup=root.with_name("latest"))
    shutil.copytree(root, new.backup)
    before = HostRegistry(root).path.read_bytes()
    with pytest.raises(DatabaseError if damage == "version" else MaintenanceError):
        _job(new).plan()
    assert HostRegistry(root).path.read_bytes() == before


@pytest.mark.parametrize(
    "damage",
    [
        "DROP INDEX runtime_recheck_wake",
        "UPDATE runtime_state_sources SET generation=9",
        "UPDATE runtime_state_sources SET position=1",
        "DELETE FROM history_records WHERE kind='workplace_cutover'",
        "UPDATE history_records SET record='{}' WHERE kind='workplace_cutover'",
        "INSERT INTO runtime_recheck_cursor VALUES('other',9,'b',1)",
        "INSERT INTO runtime_rechecks VALUES(1,'other',9,'a','k','[]',1,NULL,NULL,NULL)",
    ],
)
def test_damaged_or_used_binding(permit: QueuePermit, damage: str) -> None:
    """Recheck the complete storage before returning an existing receipt."""
    job = _job(permit)
    plan = job.plan()
    job.apply(plan)
    with History(permit.workplace, "workplace").write_connection() as con:
        con.execute(damage)
    before = HostRegistry(permit.workplace).path.read_bytes()
    with pytest.raises(MaintenanceError):
        job.plan()
    with pytest.raises(MaintenanceError):
        job.apply(plan)
    assert HostRegistry(permit.workplace).path.read_bytes() == before
