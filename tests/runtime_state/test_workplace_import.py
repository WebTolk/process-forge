"""Exercise C1 with v1 exports, disposable Host registries and real owner reads."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
import yaml
from smoke_garage_mode_not_promoted_by_session import cli
from smoke_sql_project import initialize_sql_project

from processforge_core.agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    DirectorLeases,
    LeaseDenied,
    LeaseStatus,
    lease_key,
)
from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.agents.presence_repository import (
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    InvalidPresenceTransition,
    PresenceRepository,
)
from processforge_core.agents.registry import AgentWorkplaceRegistry
from processforge_core.database import DatabaseError
from processforge_core.history.store import History
from processforge_core.maintenance import (
    work_evidence,
    workplace_access,
    workplace_import,
    workplace_inventory,
)
from processforge_core.maintenance.contracts import MaintenanceError, MigrationSafety
from processforge_core.maintenance.execution_migration import _digest, _hash
from processforge_core.maintenance.lease_archive import ClosedLease
from processforge_core.maintenance.workplace_access import LeasePermit, WorkplacePermit
from processforge_core.maintenance.workplace_cutover import WorkplaceCutover
from processforge_core.maintenance.workplace_import import WorkplaceImport
from processforge_core.runtime.execution_admission import (
    ExecutionAdmission,
    registry_file_lock,
)
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Cursor, ForeignSource, Source
from processforge_core.runtime.workplace_state import workplace_state
from tests.runtime_state.workplace import (
    APPROVAL,
    SESSION,
    STANDALONE,
    prepared_workplace,
)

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
    # A replay of a v1 flat export must keep its original message identities.
    fingerprint = _hash([[asdict(r) for r in plan.manifest], "freeze-1", 20])
    assert [change.message_id for change in plan.changes()] == [
        f"import-v1/{fingerprint}/{position}" for position in (1, 2)
    ]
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


def test_ambiguous_acl_yaml(tmp_path: Path) -> None:
    """Reject duplicate permission fields and aliases even in identical copies."""
    job = _job(tmp_path, OWNER)
    valid = yaml.safe_dump(LEASE)
    for raw in (
        valid.replace("access:\n", "access:\n  allowed_files: ['**']\n"),
        valid + "extra: &value hidden\nsecond: *value\n",
    ):
        for root in (job.documents, job.backup):
            (root / "active.yaml").write_text(raw, "utf8")
        with pytest.raises(MaintenanceError, match="record_invalid"):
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


def _native(
    tmp_path: Path,
    root: Path,
    project_id: str,
    project: Path,
    leases: tuple[LeasePermit, ...] = (),
) -> WorkplaceImport:
    host = HostRegistry(root)
    registry = AgentWorkplaceRegistry()
    registry.ensure_agent_workplace_dirs(root)
    registry.append_agent_ledger_event(
        root, {"event": "agent.checked_out", "session_id": "old"}
    )
    route = {"project_id": project_id, "project_root": str(project)}
    with ExecutionAdmission().workplace(root):
        host.merge(
            {
                "projects": [route] if project_id else [],
                "sessions": {"old": {"cache_only": True, "session_id": "old"}},
            }
        )
    store_id = host._marker()
    assert store_id
    owner = OWNER if leases else PRESENCE_OWNER
    destination = tmp_path / "destination"
    db, source = prepared_workplace(destination, owner, PRESENCE_SCHEMA)
    permit = WorkplacePermit(
        APPROVAL,
        root,
        store_id,
        tmp_path / "backup",
        destination,
        source,
        20,
        ((project_id, project),) if project_id else (),
        leases,
    )
    return WorkplaceImport(
        db, source, root, permit.backup, 20, lambda _: permit, "workplace"
    )


def _workplace(tmp_path: Path) -> WorkplaceImport:
    root = tmp_path / "source"
    HostRegistry(root).initialize_new_workplace()
    project = tmp_path / "p"
    _write(project / ".pf/process-forge.yaml", {"project": {"id": "p"}})
    _write(
        project / ".pf/process-forge.local.yaml",
        {"workplace": {"manifest": str(root / "workplace.yaml")}},
    )
    return _native(tmp_path, root, "p", project)


def _permit(job: WorkplaceImport, plan: workplace_import.ImportPlan) -> WorkplacePermit:
    permit = job.verify(plan)
    assert isinstance(permit, WorkplacePermit)
    return permit


def _with_approval(
    job: WorkplaceImport, approval: MigrationSafety | WorkplacePermit
) -> WorkplaceImport:
    return replace(job, verify=lambda _: approval)


def _write(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _freeze(job: WorkplaceImport) -> None:
    shutil.copytree(job.documents, job.backup)


def test_native_selection_backup_and_restoration(tmp_path: Path) -> None:
    """Retain all variants, with one first revision per exact opaque pair."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    current, old, agent = reader.locations("a", "Work_42")
    second = reader.path("a", "work-42")
    assert old == reader.locations("a", "work-42")[1]
    stale_task = dict(SESSION, session_id="Work_42", task_id="previous")
    closed = dict(
        stale_task,
        task_id="last",
        status="checked_out",
        finished_at=SESSION["last_seen_at"],
    )
    _write(old, stale_task)
    _write(agent, stale_task)
    _write(current, closed)
    _write(second, dict(SESSION, session_id="work-42"))
    assert reader.find(agent_id="a", session_id="Work_42") == closed
    _freeze(job)
    plan = job.plan()
    assert len(plan.manifest) == 2
    assert {item.name for item in plan.manifest} == {
        p.relative_to(job.documents).as_posix() for p in (current, second)
    }
    assert len(plan.archive) == 7  # Four inputs, registry, selector and witness.
    for path in (current, old, agent, second, HostRegistry(job.documents).path):
        key = path.relative_to(job.documents).as_posix()
        assert dict(plan.archive)[key] == _digest(path.read_bytes())
    assert job.apply(plan).position == 2
    facts = _facts(job)
    assert job.apply(plan).position == 2 and _facts(job) == facts
    assert "agent-presence" not in repr(facts)
    repo = PresenceRepository(job.database, job.source)
    past = repo.find(session_id="Work_42", now=20)
    assert past and past.status == "checked_out" and past.observation.task_id == "last"
    live = repo.find(session_id="work-42", now=20)
    assert live and live.fresh_until == 30
    assert repo.find(session_id="old", now=20) is None
    with History(job.documents, "workplace").connection() as con:
        assert con and con.execute(
            "SELECT count(*) FROM history_records WHERE kind='ledger'"
        ).fetchone() == (1,)
    assert HostRegistry(job.documents).snapshot(sessions=True)["sessions"]["old"][
        "cache_only"
    ]
    moved = job.documents.rename(tmp_path / "unbound")
    with pytest.raises((MaintenanceError, DatabaseError, ValueError)):
        replace(job, documents=moved).plan()
    shutil.copytree(job.backup, job.documents)
    new_db, new_source = prepared_workplace(
        tmp_path / "other", PRESENCE_OWNER, PRESENCE_SCHEMA
    )
    replacement = replace(
        _permit(job, plan), workplace=tmp_path / "other", source=new_source
    )
    retry = replace(
        job, database=new_db, source=new_source, verify=lambda _: replacement
    )
    recovered = retry.plan()
    assert recovered.archive == plan.archive and recovered.manifest == plan.manifest
    assert retry.apply(recovered).position == 2
    assert [f.state for f in _facts(retry)] == [f.state for f in facts]


def test_hidden_copy_participates_in_admission_and_replay(tmp_path: Path) -> None:
    """Identical selected states do not permit silent edits to old copies."""
    job = _workplace(tmp_path)
    current, legacy, _ = AgentPresenceReader(job.documents).locations("a", "s")
    _write(current, SESSION)
    _write(legacy, SESSION)
    _freeze(job)
    plan = job.plan()
    archive_copy = job.backup / legacy.relative_to(job.documents)

    def revise(_):
        for path in (legacy, archive_copy):
            _write(path, dict(SESSION, task_id="legacy"))
        return _permit(job, plan)

    with pytest.raises(MaintenanceError, match="source_changed"):
        replace(job, verify=revise).apply(plan)
    assert not _facts(job)
    fresh = job.plan()
    assert fresh.manifest == plan.manifest and fresh.archive != plan.archive
    assert fresh.changes() != plan.changes()
    with pytest.raises(MaintenanceError, match="plan_changed"):
        job.apply(plan)
    job.apply(fresh)
    for path in (legacy, archive_copy):
        _write(path, SESSION)
    with pytest.raises(MaintenanceError, match="conflict"):
        job.apply(plan)
    assert [fact.change for fact in _facts(job)] == list(fresh.changes())


@pytest.mark.parametrize("canonical", [False, True])
def test_ambiguous_or_reopened_presence(tmp_path: Path, canonical: bool) -> None:
    """A shadow checkout cannot be undone by choosing another filename."""
    job = _workplace(tmp_path)
    current, legacy, agent = AgentPresenceReader(job.documents).locations("a", "s")
    _write(current if canonical else legacy, SESSION)
    _write(agent, dict(SESSION, status="checked_out"))
    _freeze(job)
    with pytest.raises(MaintenanceError, match="record_invalid"):
        job.plan()
    assert not _facts(job)


def test_old_name_and_current_reference(tmp_path: Path) -> None:
    """Resolve a historical-only session and require the precise workplace link."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    _, legacy, agent = reader.locations("a", "s")
    row = dict(SESSION, started_at=SESSION["last_seen_at"], run_id="r", process_id="f")
    _write(legacy, row)
    _write(agent, row)
    ref = job.documents / "runtime/current-sessions/p.json"
    _write(ref, row)
    _write(tmp_path / "p/.pf/runtime/current-session.json", row)
    _freeze(job)
    plan = job.plan()
    assert len(plan.manifest) == 1
    assert plan.manifest[0].name == legacy.relative_to(job.documents).as_posix()
    backup = job.backup / ref.relative_to(job.documents)
    for field in (
        "agent_id",
        "session_id",
        "project_id",
        "status",
        "last_seen_at",
        "run_id",
    ):
        for path in (ref, backup):
            _write(path, {**row, field: "foreign"})
        with pytest.raises(MaintenanceError, match="record_invalid"):
            job.apply(plan)
    for path in (ref, backup):
        _write(path, row)
    assert job.apply(plan).position == 1


def _lease_source(base: Path) -> tuple[Path, Path, LeasePermit]:
    """Get a real Run, Work pin and ACL independently of the lease documents."""
    root, project = base / "workplace", base / "project"
    cli("workplace-init", "--workplace", str(root), "--apply")
    initialize_sql_project(project, root)
    scope = base / "permissions.json"
    _write(
        scope,
        {
            "schema_version": 1,
            "assignment": {
                "allowed_actions": ["read", "write_product", "write_artifact"],
                "allowed_files": ["docs/**"],
                "allowed_read_files": ["notes/**"],
                "forbidden_files": ["private/**"],
                "ownership": {"owner_id": "a", "writer": True, "role": "developer"},
            },
        },
    )
    result = cli(
        "work-start",
        "--workplace",
        str(root),
        "--project-root",
        str(project),
        "--objective",
        "Lease access fixture",
        "--scope-file",
        str(scope),
        "--json",
    )
    started = json.loads(result.stdout)
    assert started["action"] == "created_new"
    process = started["work_state"]["process"]["id"]
    task, run = started["assignment_id"], started["run_id"]
    key = lease_key("project", process, run, task, "l")
    return root, project, LeasePermit(key, "a", "s", started["context"]["checksum"])


def _write_pinned_lease(root: Path, grant: LeasePermit) -> None:
    _, process, run, task, _ = grant.key.parts
    lease = AgentWorkplaceRegistry().workplace_agent_leases_dir(root) / "l.yaml"
    access = {
        "capsule": f".pf/contexts/assignment-capsules/{task}.capsule.yaml",
        "allowed_files": ["docs/**"],
        "allowed_read_files": ["notes/**"],
        "forbidden_files": ["private/**"],
    }
    scope = {
        "project_id": "project",
        "process_id": process,
        "run_id": run,
        "task_id": task,
    }
    lease.write_text(yaml.safe_dump(dict(LEASE, scope=scope, access=access)), "utf8")


@pytest.fixture(scope="module")
def lease_source(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, LeasePermit]:
    return _lease_source(tmp_path_factory.mktemp("lease"))


@pytest.fixture
def lease_job(
    tmp_path: Path, lease_source: tuple[Path, Path, LeasePermit]
) -> WorkplaceImport:
    root, project, grant = lease_source
    job = _native(tmp_path, root, "project", project, (grant,))
    _write_pinned_lease(root, grant)
    return job


def test_native_lease_exclusion_and_revocation(lease_job: WorkplaceImport) -> None:
    """Fence actual v1 grants, recheck access, then read the unextended lease."""
    job = lease_job
    directory = AgentWorkplaceRegistry().workplace_agent_leases_dir(job.documents)
    lease = directory / "l.yaml"
    with registry_file_lock(directory / "registry"):
        pass
    _freeze(job)
    with registry_file_lock(directory / "registry"):
        with pytest.raises(MaintenanceError, match="not_admitted"):
            job.plan()
    plan = job.plan()
    with pytest.raises(MaintenanceError, match="not_admitted"):
        replace(
            job,
            verify=lambda _: replace(
                _permit(job, plan), safety=replace(APPROVAL, state="unknown")
            ),
        ).apply(plan)
    with pytest.raises(MaintenanceError, match="lease_mismatch"):
        _authorize(job, ("a", "s")).apply(plan)
    assert not _facts(job)
    assert job.apply(plan).position == 1
    assert not (directory / ".registry.lock").exists()
    repo = DirectorLeases(job.database, job.source, clock=lambda: 40)
    key = _permit(job, plan).leases[0].key
    active = repo.read(key)
    assert active and active.status is LeaseStatus.ACTIVE and active.expires_at == 40
    with (
        pytest.raises(LeaseDenied),
        repo.authorized(active, key=key, holder=active.holder),
    ):
        pytest.fail("the imported lease has expired")
    try:
        for root in (job.documents, job.backup):
            path = root / lease.relative_to(job.documents)
            path.rename(path.with_name("other.yaml"))
        with pytest.raises(MaintenanceError, match="record_invalid"):
            job.plan()
    finally:
        lease.with_name("other.yaml").rename(lease)


@pytest.mark.parametrize("other_id", ["a", "z"])
def test_shared_work_and_separate_history(
    lease_job: WorkplaceImport, monkeypatch: pytest.MonkeyPatch, other_id: str
) -> None:
    """Share one pin per admission, never an individual grant or a prior result."""
    directory = AgentWorkplaceRegistry().workplace_agent_leases_dir(lease_job.documents)
    active = directory / "l.yaml"
    other, old = directory / f"{other_id}.yaml", directory / "old.yaml"
    original = active.read_bytes()
    released = dict(
        yaml.safe_load(original), status="released", updated_at="1970-01-01T00:00:15Z"
    )
    past = yaml.safe_dump(dict(released, id="old", session_id="")).encode("utf-8")
    proof = ClosedLease("old", "released", _digest(past))

    def authorize(candidate: workplace_import.ImportPlan) -> WorkplacePermit:
        approved = _permit(lease_job, candidate)
        (grant,) = approved.leases
        key = replace(grant.key, parts=(*grant.key.parts[:4], other_id))
        second = replace(grant, key=key, agent_id="b", session_id="session-b")
        return replace(approved, leases=(grant, second), closed_leases=(proof,))

    calls = 0
    validate = work_evidence.validate_execution_contract

    def count(*args, **kwargs):
        nonlocal calls
        calls += 1
        return validate(*args, **kwargs)

    job = replace(lease_job, verify=authorize, archive_ids=frozenset({"old"}))
    try:
        _write(other, dict(released, id=other_id, agent_id="b", session_id="session-b"))
        old.write_bytes(past)
        _freeze(job)
        monkeypatch.setattr(work_evidence, "validate_execution_contract", count)
        plan = job.plan()
        assert calls == 1
        assert [r.state.key.parts[-1] for r in plan.manifest] == sorted(["l", other_id])
        assert job.apply(plan).position == 2 and calls == 2
        assert job.apply(plan).position == 2 and calls == 3
        with workplace_state(job.database, job.source) as tx:
            assert len(tx.pending(DELIVERY_TARGET, 10)) == 2
            assert [s.key.parts[-1] for s in tx.due(40, 10)] == ["l"]
        history = History(plan.workplace, "workplace")
        (record,) = history.entries("director_lease_archive", OWNER)
        assert record == {**asdict(proof), "document": past.decode("utf-8")}
        permit = authorize(plan)
        first, second = permit.leases
        for changed in (
            replace(second, agent_id=first.agent_id),
            replace(second, session_id=first.session_id),
            replace(second, capsule_checksum="sha256:" + "0" * 64),
        ):
            altered = replace(permit, leases=(first, changed))
            with pytest.raises(MaintenanceError, match="lease_mismatch|work_mismatch"):
                _with_approval(job, altered).apply(plan)
        # Active readiness matters even when the first row is already closed.
        with monkeypatch.context() as scoped:
            scoped.setattr(
                workplace_access,
                "permission_readiness",
                lambda *_: {"status": "blocked"},
            )
            with pytest.raises(MaintenanceError, match="access_mismatch"):
                job.apply(plan)
        last = max((active, other), key=lambda path: path.name)
        data = yaml.safe_load(last.read_bytes())
        for field, value in (("allowed_files", ["**"]), ("capsule", "../other.yaml")):
            changed_access = {**data["access"], field: value}
            for path in (last, job.backup / last.relative_to(job.documents)):
                _write(path, dict(data, access=changed_access))
            with pytest.raises(
                MaintenanceError, match="access_mismatch|lease_mismatch"
            ):
                job.plan()
    finally:
        active.write_bytes(original)
        other.unlink(missing_ok=True)
        old.unlink(missing_ok=True)


def test_fresh_grants_after_in_place_commit(tmp_path: Path) -> None:
    """Recheck each owner's current authority even at the committed generation."""
    root, project, grant = _lease_source(tmp_path)
    job = _native(tmp_path, root, "project", project, (grant,))
    _write_pinned_lease(root, grant)
    _write(AgentPresenceReader(root).path("a", "s"), STANDALONE)
    _check_in(job)
    history = History(root, "workplace")
    db = history.database()
    assert db is not None
    store = db.target.identity.store_id
    assert store

    def files(directory: Path) -> dict[Path, bytes]:
        return {
            p.relative_to(directory): p.read_bytes()
            for p in directory.rglob("*")
            if p.is_file()
        }

    for owner in (PRESENCE_OWNER, OWNER):
        presence = owner == PRESENCE_OWNER
        marker = workplace_inventory.owner_directory(root, presence=presence)
        backup = shutil.copytree(root, tmp_path / owner)
        frozen = files(backup)
        source = Source(owner, str(UUID(store)), 1)
        permit = WorkplacePermit(
            APPROVAL,
            root,
            store,
            backup,
            root,
            source,
            20,
            (("project", project),),
            leases=() if presence else (grant,),
            workplace_sessions=frozenset({("a", "s")}) if presence else frozenset(),
        )
        op = WorkplaceCutover(db, source, backup, 20, lambda _: permit)
        plan = op.plan()
        cursor = op.apply(plan)
        assert cursor.position == 1
        (receipt,) = history.entries("workplace_cutover", owner)
        assert receipt["checkpoint"] == plan.checkpoint().decode("ascii")
        saved, identity = files(root), marker.stat()
        assert marker.is_file() and identity.st_size == 0
        for current, reason in (
            (
                replace(permit, safety=replace(APPROVAL, state="unknown")),
                "not_admitted",
            ),
            (replace(permit, workplace_sessions=frozenset()), "project_mismatch")
            if presence
            else (replace(permit, leases=()), "lease_mismatch"),
        ):
            calls: list[workplace_import.ImportPlan] = []

            def authorize(candidate: workplace_import.ImportPlan) -> WorkplacePermit:
                assert ExecutionAdmission.held(None, root)
                calls.append(candidate)
                return current

            assert current.source == source
            assert current.safety.generation == APPROVAL.generation
            denied = replace(op, verify=authorize)
            with pytest.raises(MaintenanceError, match=reason):
                denied.plan()
            with pytest.raises(MaintenanceError, match=reason):
                denied.apply(plan)
            assert len(calls) == 2 and files(root) == saved and files(backup) == frozen
            assert list(history.entries("workplace_cutover", owner)) == [receipt]
            assert os.path.samestat(marker.stat(), identity)
        assert op.apply(plan) == cursor and files(root) == saved


def test_no_archive_for_other_inputs(tmp_path: Path) -> None:
    """Only native Director documents can be selected as history."""
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    for job in (_job(tmp_path, OWNER), _frozen_session(ledger)):
        plan = job.plan()
        previous: list[object] = [
            [asdict(r) for r in plan.manifest],
            plan.safety_generation,
            plan.observed_at,
        ]
        if plan.archive:
            previous.append(plan.archive)
        assert not plan.lease_history and plan.fingerprint() == _hash(previous)
        with pytest.raises(MaintenanceError, match="archive_mismatch"):
            replace(job, archive_ids=frozenset({"past"})).plan()


def test_native_reject_unproven_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed before SQL for a busy, partial or physically shared input."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    path = reader.path("a", "s")
    _write(path, SESSION)
    _freeze(job)
    plan = job.plan()
    for folder in (
        job.documents,
        job.backup,
        Path(job.database.target.identity.owner_id),
    ):
        service = folder / "runtime/pf-runtime/service.json"
        _write(service, {"status": "stopped", "pid": os.getpid()})
        with pytest.raises(MaintenanceError, match="not_admitted"):
            job.apply(plan)
        service.unlink()
        marker = service.with_name("runtime.lock")
        marker.touch()
        with pytest.raises(MaintenanceError, match="not_admitted"):
            job.apply(plan)
        marker.unlink()
    for root in (
        job.documents,
        job.backup,
        Path(job.database.target.identity.owner_id),
    ):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(HostRegistry(root).path) + suffix)
            sidecar.touch()
            with pytest.raises(MaintenanceError, match="sidecar"):
                job.apply(plan)
            sidecar.unlink()
    database_copy = HostRegistry(job.backup).path
    original = database_copy.read_bytes()
    database_copy.write_bytes(original[:-1])
    with pytest.raises(MaintenanceError, match="backup_mismatch"):
        job.apply(plan)
    database_copy.write_bytes(original)
    other = reader.directory / "another"
    other.mkdir()
    (other / "nested").mkdir()
    with pytest.raises(MaintenanceError, match="inventory_invalid"):
        job.plan()
    (other / "nested").rmdir()
    other.rmdir()
    with monkeypatch.context() as scoped:
        scoped.setattr(workplace_inventory, "MAX_BYTES", path.stat().st_size - 1)
        with pytest.raises(MaintenanceError, match="file_invalid"):
            job.plan()
    copy = job.backup / path.relative_to(job.documents)
    copy.unlink()
    copy.hardlink_to(path)
    with pytest.raises(MaintenanceError, match="file_invalid"):
        job.apply(plan)
    assert not _facts(job)


def _frozen_session(tmp_path: Path) -> WorkplaceImport:
    job = _workplace(tmp_path)
    _write(AgentPresenceReader(job.documents).path("a", "s"), SESSION)
    _freeze(job)
    return job


def _assert_unpublished(job: WorkplaceImport, original: bytes) -> None:
    assert job.database.target.path.read_bytes() == original
    with workplace_state(job.database, job.source, schemas=(PRESENCE_SCHEMA,)) as tx:
        assert tx.matches_initial_rows(0)
        assert tx.connection.execute(
            "SELECT COUNT(*) FROM ledger_presence_sessions"
        ).fetchone() == (0,)


def _check_in(job: WorkplaceImport, **changes: object) -> None:
    AgentWorkplaceRegistry().append_agent_ledger_event(
        job.documents, {**STANDALONE, "event": "agent.checked_in", **changes}
    )


def test_workplace_only_session(tmp_path: Path) -> None:
    """A published Host with no projects can admit its own session."""
    root = tmp_path / "source"
    HostRegistry(root).initialize_new_workplace()
    job = _native(tmp_path, root, "", tmp_path / "absent")
    reader = AgentPresenceReader(root)
    _write(reader.path("a", "s"), STANDALONE)
    _check_in(job)
    _freeze(job)
    original = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="project_mismatch"):
        job.plan()
    _assert_unpublished(job, original)
    approved = _authorize(job, ("a", "s"))
    plan = approved.plan()
    assert approved.apply(plan).position == 1
    repo = PresenceRepository(job.database, job.source)
    result = repo.find(session_id="s", now=20)
    assert result and result.observation.project_id is None
    assert result.observation.task_id is None and result.status == "online"
    assert repo.find(session_id="s", project_id="p", now=20) is None


def _authorize(job: WorkplaceImport, *keys: tuple[str, str]) -> WorkplaceImport:
    def approve(plan: workplace_import.ImportPlan) -> WorkplacePermit:
        return replace(_permit(job, plan), workplace_sessions=frozenset(keys))

    return replace(job, verify=approve)


def test_mixed_session_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Count passes across agents and check revocation before and after commit."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    _write(reader.path("a", "linked"), dict(SESSION, session_id="linked"))
    for agent in ("a", "b"):
        _write(reader.path(agent, "s"), dict(STANDALONE, agent_id=agent))
        _check_in(job, agent_id=agent)
    _write(reader.legacy_path("a"), STANDALONE)
    _freeze(job)
    entries = History.entries
    calls: list[str] = []

    def observe(self, kind, stream=""):
        calls.append(kind)
        return entries(self, kind, stream)

    monkeypatch.setattr(History, "entries", observe)
    keys = (("a", "s"), ("b", "s"))
    approved = _authorize(job, *keys)
    original = job.database.target.path.read_bytes()
    plan = approved.plan()
    assert calls == ["ledger"] and len(plan.manifest) == 3
    for invalid in (keys[:1], (*keys, ("a", "S")), (*keys, ("a", "linked"))):
        with pytest.raises(MaintenanceError, match="project_mismatch"):
            _authorize(job, *invalid).apply(plan)
    _assert_unpublished(job, original)
    assert approved.apply(plan).position == 3
    facts = _facts(job)
    with pytest.raises(MaintenanceError, match="project_mismatch"):
        job.apply(plan)
    assert approved.apply(plan).position == 3 and _facts(job) == facts
    assert calls == ["ledger"] * 3


@pytest.mark.parametrize("case", ["missing", "agent", "session", "scope", "start"])
def test_require_matching_latest_entry(tmp_path: Path, case: str) -> None:
    """An old valid check-in cannot authorize a different generation."""
    job = _workplace(tmp_path)
    _write(AgentPresenceReader(job.documents).path("a", "s"), STANDALONE)
    if case in ("scope", "start"):
        _check_in(job)
        if case == "scope":
            _check_in(job, project_id="p")
        else:
            _check_in(job, started_at="1970-01-01T00:00:11Z")
    elif case == "agent":
        _check_in(job, agent_id="other")
    elif case == "session":
        _check_in(job, session_id="S")
    _freeze(job)
    original = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="session_mismatch"):
        _authorize(job, ("a", "s")).plan()
    _assert_unpublished(job, original)


@pytest.mark.parametrize("case", ["online", "stale", "checked_out", "new"])
def test_workplace_checkout_order(tmp_path: Path, case: str) -> None:
    """A surviving old document cannot reopen a confirmed exit."""
    job = _workplace(tmp_path)
    current, old, _ = AgentPresenceReader(job.documents).locations("a", "s")
    _check_in(job)
    AgentWorkplaceRegistry().append_agent_ledger_event(
        job.documents,
        {"event": "agent.checked_out", "agent_id": "a", "session_id": "s"},
    )
    if case == "new":
        later = "1970-01-01T00:00:12Z"
        _check_in(job, started_at=later)
        _write(current, dict(STANDALONE, started_at=later, last_seen_at=later))
    elif case == "checked_out":
        _write(old, STANDALONE)
        _write(
            current, dict(STANDALONE, status=case, finished_at=SESSION["last_seen_at"])
        )
    else:
        _write(old, dict(STANDALONE, status=case, heartbeat_ttl_seconds=5))
    _freeze(job)
    approved = _authorize(job, ("a", "s"))
    if case in ("online", "stale"):
        original = job.database.target.path.read_bytes()
        with pytest.raises(MaintenanceError, match="session_mismatch"):
            approved.plan()
        _assert_unpublished(job, original)
        return
    assert approved.apply(approved.plan()).position == 1
    result = PresenceRepository(job.database, job.source).find(session_id="s", now=20)
    assert result and result.status == ("online" if case == "new" else "checked_out")


def test_unbound_shadow_and_reference(tmp_path: Path) -> None:
    """Inspect every historical binding, including a project claim on a hidden copy."""
    job = _workplace(tmp_path)
    current, old, _ = AgentPresenceReader(job.documents).locations("a", "s")
    _write(current, STANDALONE)
    _check_in(job)
    _freeze(job)
    original = job.database.target.path.read_bytes()
    approved = _authorize(job, ("a", "s"))
    for field in (
        "project_id",
        "project_root",
        "project_root_ref",
        "process_id",
        "run_id",
        "task_id",
        "started_at",
    ):
        partial = dict(STANDALONE)
        del partial[field]
        for invalid in (partial, {**STANDALONE, field: "p"}):
            for folder in (job.documents, job.backup):
                _write(folder / old.relative_to(job.documents), invalid)
            with pytest.raises(
                MaintenanceError,
                match="project_mismatch|evidence_invalid|record_invalid",
            ):
                approved.plan()
    reference = dict(STANDALONE, project_id="p")
    for folder in (job.documents, job.backup):
        _write(folder / old.relative_to(job.documents), STANDALONE)
        _write(folder / "runtime/current-sessions/p.json", reference)
    _write(tmp_path / "p/.pf/runtime/current-session.json", reference)
    with pytest.raises(MaintenanceError, match="record_invalid"):
        approved.plan()
    _assert_unpublished(job, original)


def test_workplace_requires_exact_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deny wrong roots, uncovered routes and changed proof even at the same epoch."""
    job = _frozen_session(tmp_path)
    with monkeypatch.context() as scoped:
        scoped.setattr(History, "entries", lambda *args: pytest.fail("ledger scan"))
        plan = job.plan()
    permit = _permit(job, plan)
    destination = job.database.target.path
    original = destination.read_bytes()
    other = tmp_path / "unauthorized"
    unsafe = (
        APPROVAL,
        replace(permit, documents=other),
        replace(permit, workplace=other),
        replace(permit, backup=other),
        replace(permit, observed_at=19),
        replace(permit, store_id=uuid4().hex),
        replace(permit, source=replace(job.source, generation=2)),
        replace(permit, projects=()),
        replace(permit, projects=(("p", other),)),
        replace(permit, projects=permit.projects * 2),
        replace(permit, projects=(*permit.projects, ("unknown", other))),
    )
    original_open = Path.open

    def observe_open(path, *args, **kwargs):
        if path.is_relative_to(other) or path.is_relative_to(tmp_path / "p"):
            pytest.fail("opened a project without complete route approval")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", observe_open)
        for proof in unsafe:
            with pytest.raises(MaintenanceError, match="not_admitted|project_mismatch"):
                _with_approval(job, proof).apply(plan)
    changed = replace(permit, safety=replace(APPROVAL, evidence=("different",)))
    retry = _with_approval(job, changed)
    with pytest.raises(MaintenanceError, match="plan_changed"):
        retry.apply(plan)
    _assert_unpublished(job, original)
    job.apply(plan)
    facts = _facts(job)
    with pytest.raises(MaintenanceError, match="conflict"):
        retry.apply(retry.plan())
    assert _facts(job) == facts
    with workplace_state(job.database, job.source, schemas=(PRESENCE_SCHEMA,)) as tx:
        assert tx.pending(PRESENCE_TARGET, 2) == facts and tx.matches_initial_rows(1)
    assert PresenceRepository(job.database, job.source).find(session_id="s", now=20)


def test_pinned_project_and_shadow_binding(tmp_path: Path) -> None:
    """Stop when a trusted project, or only an older presence copy, changes."""
    job = _workplace(tmp_path)
    root = tmp_path / "p"
    flow = root / ".pf"
    manifest, local = flow / "process-forge.yaml", flow / "process-forge.local.yaml"
    current, old, _ = AgentPresenceReader(job.documents).locations("a", "s")
    row = dict(SESSION, project_root_ref="project-root", project_root=str(root))
    _write(current, row)
    _write(old, row)
    _freeze(job)
    plan = job.plan()
    for path, invalid in (
        (manifest, {"project": {}}),
        (manifest, {"project": {"id": "q"}}),
        (local, {"workplace": {"manifest": str(job.backup / "workplace.yaml")}}),
    ):
        before = path.read_bytes()
        _write(path, dict(invalid))
        with pytest.raises(MaintenanceError, match="project_mismatch|evidence_invalid"):
            job.apply(plan)
        path.write_bytes(before)
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    with pytest.raises(MaintenanceError, match="plan_changed"):
        job.apply(plan)
    for field in ({"project_id": "q"}, {"project_root": str(tmp_path / "q")}):
        for folder in (job.documents, job.backup):
            _write(folder / old.relative_to(job.documents), {**row, **field})
        with pytest.raises(MaintenanceError, match="project_mismatch"):
            job.plan()
    assert not _facts(job)


def test_current_reference_in_both_directions(tmp_path: Path) -> None:
    """A project-only reference, a host-only reference and a stale link all block."""
    job = _workplace(tmp_path)
    row = dict(
        SESSION, process_id="flow", run_id="run", started_at=SESSION["last_seen_at"]
    )
    _write(AgentPresenceReader(job.documents).path("a", "s"), row)
    local = tmp_path / "p/.pf/runtime/current-session.json"
    _write(local, row)
    _freeze(job)
    with pytest.raises(MaintenanceError, match="reference_mismatch"):
        job.plan()
    for root in (job.documents, job.backup):
        _write(root / "runtime/current-sessions/p.json", row)
    plan = job.plan()
    local.unlink()
    with pytest.raises(MaintenanceError, match="reference_mismatch"):
        job.apply(plan)
    _write(local, dict(row, session_id="S"))
    with pytest.raises(MaintenanceError, match="reference_mismatch"):
        job.apply(plan)
    assert not _facts(job)
    _write(local, row)
    before = local.read_bytes()
    assert job.apply(plan).position == 1
    assert local.read_bytes() == before


def _check_link_before_open(
    job: WorkplaceImport, path: Path, alias: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Path.open

    def check_open(file, *args, **kwargs):
        if file in (path, alias):
            pytest.fail("opened a shared input")
        return original(file, *args, **kwargs)

    alias.hardlink_to(path)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "open", check_open)
            with pytest.raises(MaintenanceError, match="file_invalid"):
                job.plan()
    finally:
        alias.unlink()


def test_native_size_limit_before_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject an oversized document before reading the first byte."""
    job = _frozen_session(tmp_path)
    document = AgentPresenceReader(job.documents).path("a", "s")
    document.write_bytes(b" " * 65537)
    original = Path.open

    def checked_open(file, *args, **kwargs):
        if file == document:
            pytest.fail("opened an oversized document")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked_open)
    with pytest.raises(MaintenanceError, match="execution_source_too_large"):
        job.plan()
    assert not _facts(job)


def test_no_open_of_shared_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deny owner and project evidence before opening an aliased body."""
    job = _frozen_session(tmp_path)
    for path in (
        AgentPresenceReader(job.documents).path("a", "s"),
        AgentPresenceReader(job.backup).path("a", "s"),
        tmp_path / "p/.pf/process-forge.yaml",
        tmp_path / "p/.pf/process-forge.local.yaml",
    ):
        _check_link_before_open(job, path, tmp_path / "alias", monkeypatch)
    assert not _facts(job)


def test_lease_holder_scope_and_acl(lease_job: WorkplaceImport) -> None:
    """Require independent authority for every issuance and every v1 access field."""
    job = lease_job
    _freeze(job)
    plan = job.plan()
    permit = _permit(job, plan)
    grant = permit.leases[0]
    for leases in (
        (),
        (grant, grant),
        (replace(grant, session_id="S"),),
        (replace(grant, agent_id="other"),),
        (replace(grant, capsule_checksum="sha256:" + "0" * 64),),
        (
            replace(
                grant, key=replace(grant.key, parts=(*grant.key.parts[:4], "other"))
            ),
        ),
    ):
        with pytest.raises(MaintenanceError, match="lease_mismatch|work_mismatch"):
            _with_approval(job, replace(permit, leases=leases)).apply(plan)
    lease = (
        AgentWorkplaceRegistry().workplace_agent_leases_dir(job.documents) / "l.yaml"
    )
    copy = job.backup / lease.relative_to(job.documents)
    original = lease.read_bytes()
    item = yaml.safe_load(original)
    try:
        for field, update in (
            ("access", {"allowed_files": ["**"]}),
            ("access", {"allowed_read_files": ["**"]}),
            ("access", {"forbidden_files": []}),
            ("access", {"capsule": "../../foreign.yaml"}),
            ("access", {"extra": True}),
            ("scope", {"process_id": "foreign"}),
            ("scope", {"task_id": "", "run_id": ""}),
        ):
            changed = dict(item)
            changed[field] = {**item[field], **update}
            for path in (lease, copy):
                path.write_text(yaml.safe_dump(changed), "utf8")
            with pytest.raises(
                MaintenanceError, match="access_mismatch|lease_mismatch|record_invalid"
            ):
                job.plan()
        for path in (lease, copy):
            path.write_text(yaml.safe_dump(dict(item, session_id="")), "utf8")
        with pytest.raises(MaintenanceError, match="record_invalid"):
            job.plan()
        assert not _facts(job)
    finally:
        lease.write_bytes(original)


def test_pinned_work_state_and_readiness(
    lease_job: WorkplaceImport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject changed, inactive or blocked Work independently of a matching ACL."""
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )
    from processforge_core.work.context import fingerprint

    def unexpected_provider(*args, **kwargs):
        pytest.fail("offline import consulted live providers")

    monkeypatch.setattr(
        ProjectCoordinationStateService,
        "resolve_project_workplace_manifest",
        unexpected_provider,
    )
    job = lease_job
    _freeze(job)
    plan = job.plan()
    permit = _permit(job, plan)
    grant = permit.leases[0]
    flow = permit.projects[0][1] / ".pf"
    _, _, run_id, task, _ = grant.key.parts
    assignment = flow / "assignments" / f"{task}.yaml"
    capsule = flow / "contexts/assignment-capsules" / f"{task}.capsule.yaml"
    run = flow / "runs" / run_id / "run.yaml"
    saved = {path: path.read_bytes() for path in (assignment, capsule, run)}
    try:
        capsule.write_bytes(saved[capsule] + b"\n")
        with pytest.raises(MaintenanceError, match="work_mismatch"):
            job.apply(plan)
        capsule.write_bytes(saved[capsule])
        metadata = yaml.safe_load(saved[assignment])
        assignment.write_text(yaml.safe_dump(dict(metadata, status="done")), "utf8")
        with pytest.raises(MaintenanceError, match="work_inactive"):
            job.apply(plan)
        assignment.write_text(
            yaml.safe_dump(dict(metadata, allowed_files=["**"])), "utf8"
        )
        with pytest.raises(MaintenanceError, match="work_mismatch"):
            job.apply(plan)
        # Re-pin every checksum. A valid but blocked execution contract still fails.
        body = yaml.safe_load(saved[capsule])
        contract = body["execution_contract"]
        contract["readiness"] = {
            "status": "blocked",
            "blockers": [{"code": "capability_missing"}],
        }
        del contract["contract_checksum"]
        contract["contract_checksum"] = fingerprint(contract)
        capsule.write_text(yaml.safe_dump(body, sort_keys=False), "utf8")
        digest = _digest(capsule.read_bytes())
        for path in (assignment, run):
            content = yaml.safe_load(saved[path])
            content["process_execution"]["assignment_capsule_checksum"] = digest
            path.write_text(yaml.safe_dump(content, sort_keys=False), "utf8")
        new_permit = replace(permit, leases=(replace(grant, capsule_checksum=digest),))
        with pytest.raises(MaintenanceError, match="work_mismatch"):
            _with_approval(job, new_permit).plan()
        assert not _facts(job)
    finally:
        for path, data in saved.items():
            path.write_bytes(data)


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        ("implementation", "active"),
        ("read_only", "active"),
        ("implementation", "released"),
    ],
)
def test_lease_permission_readiness(
    lease_job: WorkplaceImport, mode: str, status: str
) -> None:
    """Matching read-only ACLs cannot authorize active implementation work."""
    from processforge_core.common.yaml_dump import dump_yaml
    from processforge_core.work.context import assignment_intent, fingerprint
    from processforge_core.work.context_documents import ContextContractInputs

    job = lease_job
    _freeze(job)
    permit = _permit(job, job.plan())
    grant = permit.leases[0]
    project = permit.projects[0][1]
    flow = project / ".pf"
    _, _, run_id, task, _ = grant.key.parts
    assignment = flow / "assignments" / f"{task}.yaml"
    capsule = flow / "contexts/assignment-capsules" / f"{task}.capsule.yaml"
    run = flow / "runs" / run_id / "run.yaml"
    lease = (
        AgentWorkplaceRegistry().workplace_agent_leases_dir(job.documents) / "l.yaml"
    )
    saved = {path: path.read_bytes() for path in (assignment, capsule, run, lease)}
    try:
        # Seal consistent read-only grants independently of the required mode.
        metadata = yaml.safe_load(saved[assignment])
        metadata.update(
            allowed_files=[],
            allowed_actions=["read"],
            ownership={"owner_id": "a", "writer": False},
            execution_mode={
                "kind": mode,
                "code_changes_allowed": mode == "implementation",
                "artifact_changes_allowed": False,
            },
        )
        intent = assignment_intent(
            project, assignment, metadata, ContextContractInputs()
        )
        body = yaml.safe_load(saved[capsule])
        contract = body["execution_contract"]
        assert contract["readiness"] == {"status": "ready", "blockers": []}
        body["assignment"]["execution_mode"] = intent["execution_mode"]
        body["scope"] = intent["scope"]
        contract["scope"] = intent["scope"]
        contract["assignment_intent"] = intent
        contract["assignment_intent_checksum"] = fingerprint(intent)
        del contract["contract_checksum"]
        contract["contract_checksum"] = fingerprint(contract)
        capsule.write_text(dump_yaml(body), "utf8")
        digest = _digest(capsule.read_bytes())
        for path, data in ((assignment, metadata), (run, yaml.safe_load(saved[run]))):
            data["process_execution"]["assignment_capsule_checksum"] = digest
            path.write_text(yaml.safe_dump(data, sort_keys=False), "utf8")
        item = yaml.safe_load(saved[lease])
        item["access"]["allowed_files"] = []
        item.update(status=status, updated_at="1970-01-01T00:00:15Z")
        for path in (lease, job.backup / lease.relative_to(job.documents)):
            path.write_text(yaml.safe_dump(item), "utf8")
        updated = replace(permit, leases=(replace(grant, capsule_checksum=digest),))
        job = _with_approval(job, updated)
        if mode == "implementation" and status == "active":
            with pytest.raises(
                MaintenanceError, match="workplace_import_access_mismatch"
            ):
                job.plan()
            with workplace_state(job.database, job.source) as tx:
                assert tx.matches_initial_rows(0)
            return
        assert job.apply(job.plan()).position == 1
        record = DirectorLeases(job.database, job.source, clock=lambda: 20).read(
            grant.key
        )
        assert record and record.status is LeaseStatus(status)
    finally:
        for path, raw in saved.items():
            path.write_bytes(raw)


def test_indirect_start_evidence(
    lease_job: WorkplaceImport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deny even a redirected Work-start witness before the contract reader runs."""
    from processforge_core.work import start_witness
    from processforge_core.work.start_intent import applied_path, intent_path

    job = lease_job
    _freeze(job)
    plan = job.plan()
    permit = _permit(job, plan)
    _, _, run_id, task, _ = permit.leases[0].key.parts
    flow = permit.projects[0][1] / ".pf"
    run = flow / "runs" / run_id / "run.yaml"
    paths = (
        run,
        flow / "assignments" / f"{task}.yaml",
        flow / "contexts/assignment-capsules" / f"{task}.capsule.yaml",
        intent_path(run),
        applied_path(run),
        *(
            flow / "runs" / start_witness.DIRECTORY / name
            for name in start_witness.FILENAMES
        ),
    )
    for path in paths:
        _check_link_before_open(job, path, tmp_path / "alias", monkeypatch)
    receipt = applied_path(run)
    original = receipt.read_bytes()
    receipt.unlink()
    try:
        with pytest.raises(MaintenanceError, match="work_mismatch"):
            job.apply(plan)
        assert not _facts(job)
    finally:
        receipt.write_bytes(original)
    assert job.apply(plan).position == job.apply(plan).position == 1


def test_native_aliased_destination(tmp_path: Path) -> None:
    """Require a private database before planning and after external approval."""
    job = _frozen_session(tmp_path)
    plan = job.plan()
    database = job.database.target.path
    original = database.read_bytes()
    alias = tmp_path / "outside.sqlite3"
    alias.hardlink_to(database)
    with pytest.raises(MaintenanceError, match="file_invalid"):
        job.plan()
    with pytest.raises(MaintenanceError, match="file_invalid"):
        job.apply(plan)
    assert alias.read_bytes() == original
    alias.unlink()
    _assert_unpublished(job, original)

    def link_during_approval(_):
        alias.hardlink_to(database)
        return _permit(job, plan)

    with pytest.raises(MaintenanceError, match="file_invalid"):
        replace(job, verify=link_during_approval).apply(plan)
    assert alias.read_bytes() == original
    alias.unlink()
    _assert_unpublished(job, original)
    with ExecutionAdmission().workplace(plan.workplace):
        assert job.apply(plan).position == 1


@pytest.mark.parametrize("destination", [False, True])
@pytest.mark.parametrize("kind", ["marker", "service", "redirect"])
def test_native_unsafe_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: bool, kind: str
) -> None:
    """Reject unsafe controls before reading or reaping them on either side."""
    job = _frozen_session(tmp_path)
    plan = job.plan()
    original = job.database.target.path.read_bytes()
    root = Path(job.database.target.identity.owner_id) if destination else job.documents
    runtime = root / "runtime/pf-runtime"
    assert (runtime / ".execution-admission.lock.guard").stat().st_size == 0
    control = runtime / (
        "service.json" if kind == "service" else ".execution-admission.lock"
    )
    foreign = tmp_path / "foreign" / "record"
    _write(foreign, {"status": "stopped"})
    saved = foreign.read_bytes()
    if kind != "redirect":
        control.hardlink_to(foreign)
    elif os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(foreign.parent), str(control))
    else:
        control.symlink_to(foreign)
    before = control.lstat()
    original_open = Path.open

    def observe_open(path, *args, **kwargs):
        if path == control:
            pytest.fail("opened an unsafe control file")
        return original_open(path, *args, **kwargs)

    def unexpected_approval(_):
        pytest.fail("unsafe control reached external approval")

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", observe_open)
        with pytest.raises(MaintenanceError, match="file_invalid|source_symlink"):
            replace(job, verify=unexpected_approval).apply(plan)
    assert os.path.samestat(control.lstat(), before)
    assert foreign.read_bytes() == saved
    _assert_unpublished(job, original)


def test_native_inventory_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Include the last allowed document and reject an overrun without a prefix."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    current, old, _ = reader.locations("a", "s")
    for path in (current, old):
        _write(path, SESSION)
    _freeze(job)
    monkeypatch.setattr(workplace_inventory, "MAX_DOCUMENTS", 2)
    monkeypatch.setattr(workplace_inventory, "MAX_BYTES", 2 * current.stat().st_size)
    plan = job.plan()
    assert len(plan.archive) == 5 and len(plan.manifest) == 1
    monkeypatch.setattr(workplace_inventory, "MAX_DOCUMENTS", 1)
    with pytest.raises(MaintenanceError, match="inventory_invalid"):
        job.apply(plan)
    assert not _facts(job)


@pytest.mark.parametrize(
    "count", [5000 if os.environ.get("PF_TEST_WORKPLACE_SCALE") == "1" else 32]
)
def test_native_inventory_scale(tmp_path: Path, count: int) -> None:
    """Import one complete stream with distinct positions and deliveries."""
    job = _workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    for i in range(count):
        session = f"session/{i}"
        _write(reader.path("a", session), dict(SESSION, session_id=session))
    _freeze(job)
    plan = job.plan()
    assert len(plan.manifest) == count and len(plan.archive) == count + 3
    assert job.apply(plan).position == count
    with workplace_state(job.database, job.source, schemas=(PRESENCE_SCHEMA,)) as tx:
        assert tx.matches_initial_rows(count)
        assert (
            tuple(f.change for f in tx.pending(PRESENCE_TARGET, count + 1))
            == plan.changes()
        )
    repo = PresenceRepository(job.database, job.source)
    for i in (0, count // 5, count // 2, count - 1):
        state = repo.find(session_id=f"session/{i}", now=20)
        assert state and state.agent_id == "a" and state.fresh_until == 30
