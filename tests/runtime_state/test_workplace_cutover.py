"""Verify the cold in-place transition without starting a Runtime."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from processforge_core.agents.director_leases import OWNER
from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.agents.presence_repository import PRESENCE_OWNER, PRESENCE_SCHEMA
from processforge_core.agents.registry import AgentWorkplaceRegistry
from processforge_core.database import DatabaseError, SchemaManager, SQLiteDriver
from processforge_core.history.store import History
from processforge_core.maintenance import workplace_cutover
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.queue_preparation import (
    QueuePermit,
    QueuePreparation,
)
from processforge_core.maintenance.workplace_access import WorkplacePermit
from processforge_core.maintenance.workplace_cutover import WorkplaceCutover
from processforge_core.maintenance.workplace_import import ImportPlan
from processforge_core.runtime.due_queue import DUE_OWNER, DueQueue
from processforge_core.runtime.execution_admission import (
    ExecutionAdmission,
    registry_file_lock,
)
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Cursor, Source
from processforge_core.runtime.workplace_state import SCHEMA, workplace_state
from tests.runtime_state.workplace import APPROVAL, STANDALONE


def _operation(root: Path, owner: str, *, session: bool = False) -> WorkplaceCutover:
    database = History(root, "workplace").database()
    assert database is not None
    store_id = database.target.identity.store_id
    assert store_id
    source = Source(owner, str(UUID(store_id)), 7)
    permit = WorkplacePermit(
        APPROVAL,
        root,
        store_id,
        root.parent / owner,
        root,
        source,
        20,
        (),
        workplace_sessions=frozenset({("a", "s")}) if session else frozenset(),
    )

    def verify(plan: ImportPlan) -> WorkplacePermit:
        assert plan.documents == plan.workplace == root
        assert ExecutionAdmission.held(None, root)
        return permit

    return WorkplaceCutover(database, source, permit.backup, 20, verify)


def _frozen(
    tmp_path: Path, owner: str = PRESENCE_OWNER, *, empty: bool = False
) -> WorkplaceCutover:
    root = tmp_path / "source"
    HostRegistry(root).initialize_new_workplace()
    registry = AgentWorkplaceRegistry()
    registry.ensure_agent_workplace_dirs(root)
    if empty:
        with History(root, "workplace").write_connection():
            pass
    else:
        registry.append_agent_ledger_event(
            root, {**STANDALONE, "event": "agent.checked_in"}
        )
        file = AgentPresenceReader(root).path("a", "s")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(STANDALONE), encoding="utf-8")
    job = _operation(root, owner, session=not empty)
    shutil.copytree(root, job.backup)
    return job


def _queue(root: Path, source: Source) -> QueuePreparation:
    """Use a separate backup that reflects all previous Workplace operations."""
    backup = root.parent / "queue"
    shutil.copytree(root, backup)
    permit = QueuePermit(root, backup, replace(source, owner=DUE_OWNER), APPROVAL)
    return QueuePreparation(lambda: permit)


def _receipt(plan: ImportPlan) -> dict:
    history = History(plan.workplace, "workplace")
    (record,) = history.entries("workplace_cutover", plan.source.owner)
    return record


@pytest.mark.parametrize("first", [PRESENCE_OWNER, OWNER])
def test_independent_empty_owners(tmp_path: Path, first: str) -> None:
    """An empty owner still reserves a stream. The next copy includes that receipt."""
    job = _frozen(tmp_path, first, empty=True)
    plan = job.plan()
    root = plan.workplace
    old = job.database.target.path.read_bytes()
    assert not plan.manifest
    assert job.apply(plan) == Cursor(job.source, 0)
    assert _receipt(plan) == {
        "owner": first,
        "database_uuid": job.source.database_uuid,
        "generation": 7,
        "checkpoint": plan.checkpoint().decode("ascii"),
        "position": 0,
    }
    assert HostRegistry(root)._marker() == UUID(job.source.database_uuid).hex
    assert HostRegistry(job.backup).path.read_bytes() == old
    second = OWNER if first == PRESENCE_OWNER else PRESENCE_OWNER
    other = _operation(root, second)
    shutil.copytree(job.backup, other.backup)
    with pytest.raises(MaintenanceError, match="backup_mismatch"):
        other.plan()
    other.backup.rename(tmp_path / "obsolete")
    shutil.copytree(root, other.backup)
    next_plan = other.plan()
    assert other.apply(next_plan).position == 0
    assert next_plan.checkpoint() != plan.checkpoint()
    assert _receipt(next_plan)["owner"] == second
    queue = _queue(root, job.source)
    prepared = queue.plan()
    assert queue.apply(prepared) == Cursor(prepared.source, 0)
    assert DueQueue(job.database, prepared.source).next_due() is None
    with pytest.raises(FileExistsError):
        AgentWorkplaceRegistry().ensure_agent_workplace_dirs(root)
    final = job.database.target.path.read_bytes()
    assert queue.apply(prepared) == Cursor(prepared.source, 0)
    for operation, approved in ((job, plan), (other, next_plan)):
        assert operation.plan() == approved
        assert operation.apply(approved).position == 0
        with workplace_state(operation.database, operation.source) as tx:
            assert tx.matches_initial_rows(0)
            assert tx.connection.execute("PRAGMA journal_mode").fetchone() == (
                "delete",
            )
    assert job.database.target.path.read_bytes() == final


@pytest.mark.parametrize("first", [PRESENCE_OWNER, OWNER])
@pytest.mark.parametrize("stage", ["intent", "rename", "closed"])
def test_finish_before_another_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, stage: str
) -> None:
    """An interrupted preparation must not lose its recovery point to another owner."""
    job = _frozen(tmp_path, first, empty=True)
    plan = job.plan()
    root = plan.workplace
    second = OWNER if first == PRESENCE_OWNER else PRESENCE_OWNER
    other = _operation(root, second)
    shutil.copytree(root, other.backup)
    earlier = other.plan()
    queue = _queue(root, job.source)
    initial = queue.plan()
    original = job.database.target.path.read_bytes()
    publish = workplace_cutover.publish_immutable_bytes

    def stop(path: Path, data: bytes) -> None:
        if not data and stage == "rename":
            raise PermissionError("after rename")
        publish(path, data)
        if (data and stage == "intent") or (not data and stage == "closed"):
            raise PermissionError("after publication")

    with monkeypatch.context() as scoped:
        scoped.setattr(workplace_cutover, "publish_immutable_bytes", stop)
        with pytest.raises(MaintenanceError, match="cutover_unavailable"):
            job.apply(plan)
    with pytest.raises(MaintenanceError, match="cutover_pending"):
        other.plan()
    with pytest.raises(MaintenanceError, match="cutover_pending"):
        other.apply(earlier)
    with pytest.raises(MaintenanceError, match="cutover_pending"):
        queue.apply(initial)
    assert job.database.target.path.read_bytes() == original
    assert job.plan() == plan
    assert job.apply(plan).position == 0
    with pytest.raises(MaintenanceError, match="backup_mismatch"):
        other.plan()


@pytest.mark.parametrize("damage", ["marker", "proof", "copy", "receipt", "binding"])
def test_prior_evidence(tmp_path: Path, damage: str) -> None:
    """A second publication requires the prior cutover in the Host and its copy."""
    first = _frozen(tmp_path)
    plan = first.plan()
    assert first.apply(plan).position == 1
    other = _operation(plan.workplace, OWNER)
    if damage == "receipt":
        with History(plan.workplace, "workplace").write_connection() as con:
            con.execute(
                "UPDATE history_records SET record='{}' WHERE kind='workplace_cutover'"
            )
    elif damage == "binding":
        with History(plan.workplace, "workplace").write_connection() as con:
            con.execute("UPDATE runtime_state_sources SET generation=8")
    shutil.copytree(plan.workplace, other.backup)
    source = AgentPresenceReader(plan.workplace).directory
    if damage == "marker":
        source.unlink()
    elif damage == "proof":
        (source.parent / ".agent-presence.cutover").write_bytes(b"other")
    elif damage == "copy":
        AgentPresenceReader(other.backup).directory.unlink()
    original = first.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="cutover_conflict"):
        other.plan()
    assert first.database.target.path.read_bytes() == original
    assert not (source.parent / ".agent-leases.cutover").exists()


def test_director_guard(tmp_path: Path) -> None:
    """Check contention and preserve the original guard across the rename."""
    job = _frozen(tmp_path, OWNER, empty=True)
    plan = job.plan()
    leases = AgentWorkplaceRegistry().workplace_agent_leases_dir(plan.workplace)
    guard = leases / ".registry.lock.guard"
    before = guard.stat()
    with registry_file_lock(leases / "registry"):
        with pytest.raises(MaintenanceError, match="not_admitted"):
            job.apply(plan)
        assert not (leases.parent / ".agent-leases.cutover").exists()
    assert job.apply(plan).position == 0
    saved = leases.parent / ".agent-leases.v1"
    assert leases.is_file() and not (saved / ".registry.lock").exists()
    assert os.path.samestat((saved / guard.name).stat(), before)
    assert job.apply(plan).position == 0


@pytest.mark.parametrize("in_backup", [False, True])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", "wal_mode"])
def test_cold_before_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_backup: bool, suffix: str
) -> None:
    """Neither an unknown sidecar nor a cleanly closed WAL store may be opened."""
    job = _frozen(tmp_path)
    plan = job.plan()
    host = HostRegistry(job.backup if in_backup else plan.workplace)
    if suffix == "wal_mode":
        with closing(sqlite3.connect(host.path)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert not Path(str(host.path) + "-wal").exists()
    else:
        Path(str(host.path) + suffix).write_bytes(b"unknown")

    def snapshot():
        return {
            p: p.read_bytes()
            for base in (HostRegistry(plan.workplace), HostRegistry(job.backup))
            for p in base.directory.iterdir()
            if p.is_file()
        }

    def unexpected(*args, **kwargs):
        pytest.fail("SQLite opened an unverified pair")

    before = snapshot()
    monkeypatch.setattr(SQLiteDriver, "_connect", unexpected)
    with pytest.raises(MaintenanceError, match="sidecar|source_invalid"):
        job.plan()
    with pytest.raises(MaintenanceError, match="sidecar|source_invalid"):
        job.apply(plan)
    assert snapshot() == before


def test_authority_and_overlap(tmp_path: Path) -> None:
    """Recheck the selector, the external grant and both physical roots."""
    job = _frozen(tmp_path)
    plan = job.plan()
    root = plan.workplace
    active = AgentPresenceReader(root).directory
    original = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="overlap"):
        replace(job, backup=root).plan()
    with pytest.raises(MaintenanceError, match="target_invalid"):
        replace(job, source=replace(job.source, database_uuid=str(uuid4()))).apply(plan)
    with pytest.raises(MaintenanceError, match="not_admitted"):
        replace(job, verify=lambda p: replace(job.verify(p), store_id="0" * 32)).apply(
            plan
        )
    with pytest.raises(MaintenanceError, match="plan_changed"):
        job.apply(replace(plan, observed_at=21))
    with pytest.raises(MaintenanceError, match="not_admitted"):
        revoked = replace(APPROVAL, evidence=())
        replace(job, verify=lambda p: replace(job.verify(p), safety=revoked)).apply(
            plan
        )
    lock = root / "runtime/pf-runtime/runtime.lock"
    lock.touch()
    with pytest.raises(MaintenanceError, match="not_admitted"):
        job.apply(plan)
    lock.unlink()
    assert active.is_dir() and job.database.target.path.read_bytes() == original


@pytest.mark.parametrize("where", ["source", "backup", "retired"])
def test_missing_or_unowned_directory(tmp_path: Path, where: str) -> None:
    """A missing directory is never an empty set. A prior archive is never replaced."""
    job = _frozen(tmp_path, empty=True)
    plan = job.plan()
    active = AgentPresenceReader(plan.workplace).directory
    retired = active.parent / ".agent-presence.v1"
    if where == "retired":
        retired.mkdir()
    else:
        root = plan.workplace if where == "source" else job.backup
        AgentPresenceReader(root).directory.rmdir()
    with pytest.raises(MaintenanceError):
        job.apply(plan)
    assert retired.is_dir() == (where == "retired")
    assert not (active.parent / ".agent-presence.cutover").exists()


@pytest.mark.parametrize("race", [False, True])
def test_interrupted_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    """Continue only from the same authorized plan and an unclaimed old path."""
    job = _frozen(tmp_path)
    plan = job.plan()
    active = AgentPresenceReader(plan.workplace).directory
    original = job.database.target.path.read_bytes()
    publish = workplace_cutover.publish_immutable_bytes

    def stop(path: Path, data: bytes) -> None:
        if path == active:
            if race:
                active.mkdir()
                (active / "late.json").write_bytes(b"late")
            raise PermissionError(13, "blocked")
        publish(path, data)

    with monkeypatch.context() as scoped:
        scoped.setattr(workplace_cutover, "publish_immutable_bytes", stop)
        with pytest.raises(MaintenanceError, match="cutover_unavailable") as caught:
            job.apply(plan)
        assert isinstance(caught.value.__cause__, PermissionError)
    assert (active.parent / ".agent-presence.cutover").read_bytes() == plan.checkpoint()
    assert job.database.target.path.read_bytes() == original
    if race:
        with pytest.raises(MaintenanceError):
            job.apply(plan)
        assert (active / "late.json").read_bytes() == b"late"
        return
    assert not active.exists()
    changed = replace(APPROVAL, evidence=("different",))
    with pytest.raises(MaintenanceError, match="plan_changed"):
        replace(job, verify=lambda p: replace(job.verify(p), safety=changed)).plan()
    assert not active.exists() and job.plan() == plan
    assert job.apply(plan).position == 1
    assert active.is_file() and active.stat().st_size == 0


def test_rollback_after_insert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Roll back DDL, binding, index, pending delivery, facts and receipt together."""
    job = _frozen(tmp_path)
    plan = job.plan()
    host = HostRegistry(plan.workplace)
    active = AgentPresenceReader(plan.workplace).directory
    original = host.path.read_bytes()
    insert = History.insert

    def interrupt(con, kind, *args, **kwargs):
        result = insert(con, kind, *args, **kwargs)
        if kind == "workplace_cutover":
            assert con.in_transaction and ExecutionAdmission.held(None, plan.workplace)
            assert active.is_file() and active.stat().st_size == 0
            assert con.execute(
                "SELECT COUNT(*) FROM ledger_presence_sessions"
            ).fetchone() == (1,)
            assert con.execute(
                "SELECT COUNT(*) FROM runtime_state_pending"
            ).fetchone() == (1,)
            raise sqlite3.OperationalError("abort a real write")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(History, "insert", staticmethod(interrupt))
        with pytest.raises(DatabaseError):
            job.apply(plan)
    assert (
        host.path.read_bytes() == original == HostRegistry(job.backup).path.read_bytes()
    )
    assert not Path(str(host.path) + "-journal").exists()
    status = SchemaManager().inspect(job.database, (SCHEMA, PRESENCE_SCHEMA))
    assert status.missing((SCHEMA, PRESENCE_SCHEMA)) == (SCHEMA, PRESENCE_SCHEMA)
    assert not list(
        History(plan.workplace, "workplace").entries(
            "workplace_cutover", PRESENCE_OWNER
        )
    )
    fresh = _operation(plan.workplace, PRESENCE_OWNER, session=True)
    assert fresh.plan() == plan
    assert fresh.apply(plan).position == 1
    assert job.apply(plan).position == 1


def test_checkpoint_binds_the_original_backup(tmp_path: Path) -> None:
    """Equivalent Windows spellings may resume. A different copy must not."""
    job = _frozen(tmp_path / "MixedCase")
    plan = job.plan()
    assert job.apply(plan).position == 1

    def retry(path: Path) -> WorkplaceCutover:
        return replace(
            job, backup=path, verify=lambda p: replace(job.verify(p), backup=path)
        )

    alias = job.backup.with_name(job.backup.name.upper())
    if alias.exists() and alias.samefile(job.backup):
        assert retry(alias).plan() == plan
        assert retry(alias).apply(plan).position == 1
    other = tmp_path / "another"
    shutil.copytree(job.backup, other)
    with pytest.raises(MaintenanceError, match="plan_changed"):
        retry(other).plan()
    with pytest.raises(MaintenanceError, match="plan_changed"):
        retry(other).apply(plan)


@pytest.mark.parametrize(
    "damage", ["marker", "proof", "archive", "receipt", "pending", "index"]
)
def test_never_repair_committed_state(tmp_path: Path, damage: str) -> None:
    """Refuse to recreate lost protection, deliveries or projections on retry."""
    job = _frozen(tmp_path)
    plan = job.plan()
    assert job.apply(plan).position == 1
    active = AgentPresenceReader(plan.workplace).directory
    if damage == "marker":
        active.unlink()
    elif damage == "proof":
        (active.parent / ".agent-presence.cutover").write_bytes(b"changed")
    elif damage == "archive":
        path = next((active.parent / ".agent-presence.v1").rglob("*.json"))
        path.write_bytes(path.read_bytes() + b" ")
    else:
        commands = {
            "receipt": "DELETE FROM history_records WHERE kind='workplace_cutover'",
            "pending": "DELETE FROM runtime_state_pending",
            "index": "DELETE FROM ledger_presence_sessions",
        }
        with History(plan.workplace, "workplace").write_connection() as con:
            assert con.execute(commands[damage]).rowcount == 1
    saved = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError):
        job.plan()
    with pytest.raises(MaintenanceError):
        job.apply(plan)
    assert job.database.target.path.read_bytes() == saved
    assert active.is_file() == (damage != "marker")


@pytest.mark.parametrize("side", ["archive", "marker", "intent"])
def test_redirected_evidence(tmp_path: Path, side: str) -> None:
    """Refuse hard links and redirected archive paths without following them."""
    job = _frozen(tmp_path)
    plan = job.plan()
    assert job.apply(plan).position == 1
    active = AgentPresenceReader(plan.workplace).directory
    if side == "archive":
        archive = active.parent / ".agent-presence.v1"
        foreign = archive.rename(tmp_path / "outside")
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(foreign), str(archive))
        else:
            archive.symlink_to(foreign, target_is_directory=True)
    else:
        path = active if side == "marker" else active.parent / ".agent-presence.cutover"
        (tmp_path / "outside").hardlink_to(path)
    original = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="source_symlink|file_invalid"):
        job.apply(plan)
    assert job.database.target.path.read_bytes() == original


@pytest.mark.parametrize("change", ["backup", "source", "runtime"])
def test_recheck_after_authorization(tmp_path: Path, change: str) -> None:
    """Reject a changed environment even if the previous permission is still valid."""
    job = _frozen(tmp_path)
    plan = job.plan()
    original = job.database.target.path.read_bytes()

    def alter(candidate: ImportPlan) -> WorkplacePermit:
        if change == "runtime":
            (plan.workplace / "runtime/pf-runtime/service.json").write_bytes(b"{}")
        else:
            root = job.backup if change == "backup" else plan.workplace
            path = AgentPresenceReader(root).path("a", "s")
            path.write_bytes(path.read_bytes() + b" ")
        return job.verify(candidate)

    with pytest.raises(MaintenanceError):
        replace(job, verify=alter).apply(plan)
    assert AgentPresenceReader(plan.workplace).directory.is_dir()
    assert job.database.target.path.read_bytes() == original


@pytest.mark.parametrize("conflict", ["schema", "owner"])
def test_existing_destination(tmp_path: Path, conflict: str) -> None:
    """An incompatible schema or an existing binding blocks even an empty import."""
    job = _frozen(tmp_path, empty=True)
    root = tmp_path / "source"
    with History(root, "workplace").write_connection() as con:
        SchemaManager._register(con, (SCHEMA,))
        if conflict == "schema":
            con.execute(
                "UPDATE pf_schema_versions SET version=2 WHERE namespace=?",
                (SCHEMA.namespace,),
            )
        else:
            con.execute(
                "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,1)",
                (job.source.owner,),
            )
    job.backup.rename(tmp_path / "initial")
    shutil.copytree(root, job.backup)
    original = job.database.target.path.read_bytes()
    with pytest.raises(DatabaseError if conflict == "schema" else MaintenanceError):
        job.plan()
    assert AgentPresenceReader(root).directory.is_dir()
    assert job.database.target.path.read_bytes() == original
