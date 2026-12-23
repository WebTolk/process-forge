"""Exercise C1 with v1 exports, disposable Host registries and real owner reads."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
import yaml

from processforge_core.agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    DirectorLeases,
    LeaseDenied,
    LeaseStatus,
    lease_key,
)
from processforge_core.agents.presence_repository import (
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    InvalidPresenceTransition,
    PresenceRepository,
)
from processforge_core.database import DatabaseError
from processforge_core.maintenance import workplace_import
from processforge_core.maintenance.contracts import MaintenanceError, MigrationSafety
from processforge_core.maintenance.execution_migration import _hash
from processforge_core.maintenance.workplace_import import WorkplaceImport
from processforge_core.runtime.state_contracts import Cursor, ForeignSource
from processforge_core.runtime.workplace_state import workplace_state
from tests.runtime_state.workplace import prepared_workplace

APPROVAL = MigrationSafety("proven", "freeze-1", ("isolated-test",))
ACCESS = {
    "capsule": "task.yaml",
    "allowed_files": ["a"],
    "allowed_read_files": [],
    "forbidden_files": [],
}
LEASE = {
    "schema_version": 1,
    "id": "l",
    "agent_id": "a",
    "session_id": "s",
    "status": "active",
    "access": ACCESS,
    "scope": {
        "project_id": "p",
        "process_id": "flow",
        "run_id": "run",
        "task_id": "task",
    },
    "issued_at": "1970-01-01T00:00:10Z",
    "expires_at": "1970-01-01T00:00:40Z",
}
SESSION = {
    "schema_version": 1,
    "agent_id": "a",
    "session_id": "s",
    "project_id": "p",
    "task_id": "task",
    "last_seen_at": "1970-01-01T00:00:10Z",
    "heartbeat_ttl_seconds": 20,
    "roles": ["author"],
    "capabilities": [],
    "status": "online",
}


def _job(tmp_path: Path, owner: str = PRESENCE_OWNER) -> WorkplaceImport:
    documents = tmp_path / "export"
    documents.mkdir()
    if owner == OWNER:
        (documents / "active.yaml").write_text(yaml.safe_dump(LEASE), "utf8")
        (documents / "past.yaml").write_text(
            yaml.safe_dump(
                dict(
                    LEASE,
                    id="past",
                    status="released",
                    updated_at="1970-01-01T00:00:15Z",
                )
            ),
            "utf8",
        )
    else:
        (documents / "b.json").write_text(json.dumps(SESSION), "utf8")
        (documents / "a.json").write_text(
            json.dumps(
                dict(
                    SESSION,
                    session_id="closed",
                    status="checked_out",
                    finished_at=SESSION["last_seen_at"],
                )
            ),
            "utf8",
        )
    backup = shutil.copytree(documents, tmp_path / "backup")
    db, source = prepared_workplace(tmp_path / "destination", owner, PRESENCE_SCHEMA)
    return WorkplaceImport(db, source, documents, backup, 20, lambda _: APPROVAL)


def _facts(job: WorkplaceImport):
    with workplace_state(job.database, job.source) as tx:
        return tx.changes(Cursor(job.source, 0), 10)


def test_presence_replay_and_restored_export(tmp_path: Path) -> None:
    """Preserve file order and closed sessions across lost responses and restore."""
    job = _job(tmp_path)
    plan = job.plan()
    assert [r.name for r in plan.manifest] == ["a.json", "b.json"]
    assert _facts(job) == ()
    job.apply(plan)
    assert replace(job).apply(plan).position == 2
    facts = _facts(job)
    assert [f.state for f in facts] == [r.state for r in plan.manifest]
    assert [json.loads(f.state.value)["operation"] for f in facts] == [
        "import_closed",
        "import_open",
    ]
    assert [f.state.due_at for f in facts] == [None, 30]
    with workplace_state(job.database, job.source) as tx:
        assert tx.pending(PRESENCE_TARGET, 3) == facts
    assert [f.change.key.parts for f in facts] == [("a", "closed"), ("a", "s")]
    repo = PresenceRepository(job.database, job.source)
    live = repo.find(session_id="s", now=20, project_id="p")
    assert live and live.fresh_until == 30 and live.observation.task_id == "task"
    stale = repo.find(session_id="s", now=30)
    assert stale and stale.status == "stale"
    closed = repo.find(session_id="closed", now=20)
    assert closed and closed.status == "checked_out" and closed.fresh_until is None
    with pytest.raises(InvalidPresenceTransition):
        repo.heartbeat(
            "a",
            "closed",
            replace(closed.observation, confirmed_at=21),
            expected=1,
            message_id="late",
            fresh_until=31,
        )
    assert _facts(job) == facts
    restored = shutil.copytree(job.backup, tmp_path / "restored")
    db, source = prepared_workplace(
        tmp_path / "recovery", PRESENCE_OWNER, PRESENCE_SCHEMA
    )
    retry = replace(job, documents=restored, database=db, source=source)
    recovered = retry.plan()
    assert recovered.manifest == plan.manifest
    retry.apply(recovered)
    assert [replace(f.change, source=source) for f in facts] == [
        f.change for f in _facts(retry)
    ]
    assert PresenceRepository(db, source).find(session_id="s", now=20) == live
    repo.heartbeat(
        "a",
        "s",
        replace(live.observation, confirmed_at=21),
        expected=1,
        message_id="next",
        fresh_until=41,
    )
    with pytest.raises(MaintenanceError, match="conflict"):
        job.apply(plan)
    assert len(_facts(job)) == 3


def test_lease_deadline_and_holder(tmp_path: Path) -> None:
    """A snapshot never extends an issuance or replaces independent authorization."""
    job = _job(tmp_path, OWNER)
    plan = job.plan()
    job.apply(plan)
    job.apply(plan)
    key = lease_key("p", "flow", "run", "task", "l")
    facts = _facts(job)
    assert [f.state.key for f in facts] == [
        key,
        lease_key("p", "flow", "run", "task", "past"),
    ]
    assert [f.state for f in facts] == [r.state for r in plan.manifest]
    assert [f.state.due_at for f in facts] == [40, None]
    assert all(json.loads(f.state.value)["operation"] == "import" for f in facts)
    with workplace_state(job.database, job.source) as tx:
        assert tx.pending(DELIVERY_TARGET, 3) == facts
    repo = DirectorLeases(job.database, job.source, clock=lambda: 40)
    lease = repo.read(key)
    assert lease and lease.expires_at == 40 and lease.issued_at == 10
    assert lease.holder.access_id == _hash(ACCESS)
    with (
        pytest.raises(LeaseDenied),
        repo.authorized(lease, key=key, holder=lease.holder),
    ):
        pytest.fail("the lease expired")
    past = repo.read(lease_key("p", "flow", "run", "task", "past"))
    assert past and past.status is LeaseStatus.RELEASED
    expired = repo.expire(lease, message_id="after")
    assert expired.issue == 1 and expired.revision == 2
    assert repo.read(key) == expired


@pytest.mark.parametrize("state", ["active", "unknown", "proven"])
def test_changed_admission(
    tmp_path: Path, state: Literal["active", "unknown", "proven"]
) -> None:
    """Obtain fresh proof after planning, even for an otherwise valid target."""
    job = _job(tmp_path)
    plan = job.plan()
    proof = replace(
        APPROVAL,
        state=state,
        generation="other" if state == "proven" else APPROVAL.generation,
    )
    with pytest.raises(
        MaintenanceError, match="plan_changed" if state == "proven" else "not_admitted"
    ):
        replace(job, verify=lambda _: proof).apply(plan)
    assert not _facts(job)


def test_approval_pins_keys_and_values(tmp_path: Path) -> None:
    """Inspect normalized records before admission and reject a changed projection."""
    seen: list[tuple[workplace_import.ImportRecord, ...]] = []

    def approve(candidate: workplace_import.ImportPlan) -> MigrationSafety:
        seen.append(candidate.manifest)
        return APPROVAL

    job = replace(_job(tmp_path), verify=approve)
    plan = job.plan()
    assert seen == [plan.manifest]
    closed, live = plan.manifest
    assert live.state.key.parts == ("a", "s")
    assert json.loads(live.state.value)["observation"]["task_id"] == "task"
    changed = replace(live, state=replace(live.state, due_at=31))
    with pytest.raises(MaintenanceError, match="plan_changed"):
        job.apply(replace(plan, manifest=(closed, changed)))
    assert seen == [plan.manifest] * 2
    assert _facts(job) == ()


def test_alias_of_source_is_not_a_backup(tmp_path: Path) -> None:
    """Use a second absolute spelling of the source on the actual filesystem."""
    job = _job(tmp_path)
    alias = (
        Path("//" + str(job.documents).lstrip("/"))
        if os.name == "posix"
        else Path("\\\\?\\" + str(job.documents))
    )
    assert alias != job.documents and alias.samefile(job.documents)
    with pytest.raises(MaintenanceError, match="overlap"):
        replace(job, backup=alias).plan()
    assert _facts(job) == ()


def test_invalid_presence_group(tmp_path: Path) -> None:
    """Reject stale exit evidence and damaged v1 metadata before any import."""
    job = _job(tmp_path)
    for row in (
        dict(SESSION, finished_at="1970-01-01T00:00:09Z"),
        {k: v for k, v in SESSION.items() if k != "roles"},
        dict(SESSION, capabilities=[42]),
        dict(SESSION, roles="author"),
        dict(SESSION, run_id=7),
    ):
        for path in (job.documents, job.backup):
            (path / "b.json").write_text(json.dumps(row), "utf8")
        with pytest.raises(MaintenanceError, match="record_invalid"):
            job.plan()
    assert not _facts(job)


def test_change_during_admission(tmp_path: Path) -> None:
    """Do not import a document replaced while confirming the fence."""
    job = _job(tmp_path)
    plan = job.plan()

    def changed(_):
        (job.documents / "b.json").write_text("{}", "utf8")
        return APPROVAL

    with pytest.raises(MaintenanceError, match="migration_source_changed"):
        replace(job, verify=changed).apply(plan)
    assert not _facts(job)


def test_changed_export_and_backup(tmp_path: Path) -> None:
    """Compare bytes independently of size, parsed value or modification time."""
    job = _job(tmp_path)
    plan = job.plan()
    for path in (job.backup, job.documents):
        (path / "b.json").write_text(json.dumps(dict(SESSION, task_id="else")), "utf8")
        with pytest.raises(MaintenanceError, match="backup_mismatch|plan_changed"):
            job.apply(plan)
    with pytest.raises(MaintenanceError, match="overlap"):
        replace(job, backup=job.documents).plan()
    assert not _facts(job)


def test_invalid_lease_and_duplicate(tmp_path: Path) -> None:
    """Refuse ambiguous or incomplete input as a whole."""
    job = _job(tmp_path, OWNER)
    for row in (
        dict(LEASE, scope={}),
        dict(LEASE, access={}),
        dict(LEASE, schema_version=True),
        dict(LEASE, id="unsuitable_lease"),
        LEASE,
    ):
        for path in (job.documents, job.backup):
            (path / "past.yaml").write_text(yaml.safe_dump(row), "utf8")
        with pytest.raises(
            MaintenanceError,
            match="duplicate_key" if row is LEASE else "record_invalid",
        ):
            job.plan()
    assert not _facts(job)


def test_target_binding_and_schema(tmp_path: Path) -> None:
    """Verify UUID, owner generation and required namespaces before import."""
    job = _job(tmp_path)
    plan = job.plan()
    for wrong in (
        replace(job.source, database_uuid=str(uuid4())),
        replace(job.source, generation=2),
    ):
        with pytest.raises(ForeignSource):
            replace(job, source=wrong).plan()
    with closing(sqlite3.connect(job.database.target.path)) as con:
        con.execute(
            "UPDATE pf_schema_versions SET version=2 WHERE namespace='ledger_presence'"
        )
        con.commit()
    with pytest.raises(DatabaseError):
        job.apply(plan)
    assert not _facts(job)


def test_partial_failure_and_changed_delivery(tmp_path: Path) -> None:
    """Prove rollback of a real second insert and exact pending-set reconciliation."""
    job = _job(tmp_path)
    plan = job.plan()
    with closing(sqlite3.connect(job.database.target.path)) as con:
        con.execute("""CREATE TRIGGER stop_second BEFORE INSERT ON runtime_state_pending
                       WHEN NEW.position=2 BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        con.commit()
        with pytest.raises((DatabaseError, sqlite3.IntegrityError)):
            job.apply(plan)
        assert not _facts(job)
        assert con.execute(
            "SELECT COUNT(*) FROM ledger_presence_sessions"
        ).fetchone() == (0,)
        con.execute("DROP TRIGGER stop_second")
        con.commit()
        job.apply(plan)
        original = _facts(job)
        con.execute("UPDATE runtime_state_pending SET target='wrong' WHERE position=1")
        con.commit()
        with pytest.raises(MaintenanceError, match="conflict"):
            job.apply(plan)
        assert con.execute("SELECT COUNT(*) FROM runtime_state_pending").fetchone() == (
            2,
        )
        assert _facts(job) == original


def test_over_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An oversized export cannot turn into a smaller successful prefix."""
    job = _job(tmp_path)
    monkeypatch.setattr(workplace_import, "MAX_RECORDS", 1)
    with pytest.raises(MaintenanceError, match="inventory_invalid"):
        job.plan()
    assert not _facts(job)
