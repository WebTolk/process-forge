"""Admit closed v1 Director history without manufacturing Work permissions."""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from uuid import UUID

import pytest
import yaml

from processforge_core.agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    DirectorLeases,
    lease_key,
)
from processforge_core.agents.registry import AgentWorkplaceRegistry
from processforge_core.database import DatabaseError
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.execution_migration import _digest
from processforge_core.maintenance.lease_archive import ClosedLease
from processforge_core.maintenance.workplace_access import LeasePermit, WorkplacePermit
from processforge_core.maintenance.workplace_cutover import WorkplaceCutover
from processforge_core.maintenance.workplace_import import WorkplaceImport
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Cursor, Source
from processforge_core.runtime.workplace_state import workplace_state
from tests.runtime_state.workplace import APPROVAL, prepared_workplace

ARCHIVE = "director_lease_archive"
RECEIPT = "director_lease_receipt"


def _handoff(**changes: object) -> bytes:
    """Represent a v1 handoff with no project, task, session or capsule."""
    row = {
        "schema_version": 1,
        "id": "handoff",
        "agent_id": "a",
        "session_id": "",
        "scope": {
            "project_id": "",
            "process_id": "flow",
            "run_id": "",
            "task_id": "",
        },
        "access": {
            "capsule": "",
            "allowed_files": [],
            "allowed_read_files": [],
            "forbidden_files": [],
        },
        "status": "released",
        "issued_at": "1970-01-01T00:00:10Z",
        "updated_at": "1970-01-01T00:00:15Z",
        "expires_at": "1970-01-01T00:00:40Z",
        **changes,
    }
    text = "# Передача\n" + yaml.safe_dump(row, sort_keys=False)
    return text.replace("\n", "\r\n").encode("utf-8-sig")


def _frozen(
    base: Path, *records: tuple[str, str, bytes], in_place: bool = True
) -> tuple[WorkplaceImport | WorkplaceCutover, WorkplacePermit]:
    """Freeze the independently specified host decisions before the first plan."""
    root, backup = base / "source", base / "backup"
    HostRegistry(root).initialize_new_workplace()
    registry = AgentWorkplaceRegistry()
    registry.ensure_agent_workplace_dirs(root)
    history = History(root, "workplace")
    with history.write_connection():
        pass
    db = history.database()
    assert db is not None
    store = db.target.identity.store_id
    assert store
    directory = registry.workplace_agent_leases_dir(root)
    proofs = []
    for name, status, raw in records:
        (directory / f"{name}.yaml").write_bytes(raw)
        proofs.append(ClosedLease(name, status, _digest(raw)))
    shutil.copytree(root, backup)
    ids = frozenset(proof.lease_id for proof in proofs)
    if in_place:
        target = root
        source = Source(OWNER, str(UUID(store)), 7)
    else:
        target = base / "destination"
        db, source = prepared_workplace(target, OWNER)
    permit = WorkplacePermit(
        APPROVAL,
        root,
        store,
        backup,
        target,
        source,
        20,
        (),
        closed_leases=tuple(proofs),
    )
    if in_place:
        return WorkplaceCutover(db, source, backup, 20, lambda _: permit, ids), permit
    return WorkplaceImport(
        db, source, root, backup, 20, lambda _: permit, "workplace", ids
    ), permit


@pytest.mark.parametrize("in_place", [True, False])
def test_archive_only(tmp_path: Path, in_place: bool) -> None:
    """Preserve exact bytes, independent order and zero live effects on replay."""
    job, permit = _frozen(
        tmp_path,
        ("handoff", "released", _handoff()),
        ("batch", "revoked", _handoff(id="batch", status="revoked")),
        (
            "expired",
            "stale",
            _handoff(id="expired", status="stale", expires_at="1970-01-01T00:00:15Z"),
        ),
        (
            "backdated",
            "stale",
            _handoff(id="backdated", status="stale", expires_at="1970-01-01T00:00:09Z"),
        ),
        in_place=in_place,
    )
    plan = job.plan()
    assert not plan.manifest and not plan.changes()
    assert plan.checkpoint() != replace(plan, lease_history=()).checkpoint()
    assert job.apply(plan) == Cursor(job.source, 0)
    assert job.plan() == plan
    assert job.apply(plan) == Cursor(job.source, 0)
    history = History(plan.workplace, "workplace")
    (receipt,) = history.entries(RECEIPT, OWNER)
    assert receipt == {"count": 4, "checkpoint": plan.checkpoint().decode("ascii")}
    if in_place:
        (switch,) = history.entries("workplace_cutover", OWNER)
        assert switch["position"] == 0 and switch["checkpoint"] == receipt["checkpoint"]
    entries = list(history.entries(ARCHIVE, OWNER))
    leases = DirectorLeases(job.database, job.source)
    original = AgentWorkplaceRegistry().workplace_agent_leases_dir(job.backup)
    ordered = sorted(permit.closed_leases, key=lambda x: x.lease_id)
    for record, proof in zip(entries, ordered, strict=True):
        raw = (original / f"{proof.lease_id}.yaml").read_bytes()
        assert record == {**asdict(proof), "document": raw.decode("utf-8")}
        assert leases.read(lease_key("p", "flow", "r", "t", proof.lease_id)) is None
    with workplace_state(job.database, job.source) as tx:
        assert not tx.snapshot().states
        assert not tx.pending(DELIVERY_TARGET, 10)
        assert not tx.due(100, 10)
        assert not tx.changes(Cursor(job.source, 0), 10)
    saved = job.database.target.path.read_bytes()
    withdrawn = replace(job, verify=lambda _: replace(permit, closed_leases=()))
    with pytest.raises(MaintenanceError, match="archive_mismatch"):
        withdrawn.plan()
    with pytest.raises(MaintenanceError, match="archive_mismatch"):
        withdrawn.apply(plan)
    assert job.database.target.path.read_bytes() == saved


@pytest.mark.parametrize(
    "raw",
    [
        _handoff(status="active"),
        _handoff(status="active", expires_at="1970-01-01T00:00:12Z"),
        _handoff(status="expired"),
        _handoff(status="stale"),
        _handoff(updated_at="1970-01-01T00:00:09Z"),
        _handoff(updated_at="1970-01-01T00:00:21Z"),
        _handoff(expires_at="1970-01-01T00:00:10Z"),
        _handoff(schema_version=True),
        _handoff(id="different"),
        _handoff(agent_id=""),
        _handoff(session_id=None),
        _handoff(scope={}),
        _handoff(access={"capsule": ""}),
        _handoff(extra="unrecognized"),
        _handoff() + b"status: released\r\n",
    ],
    ids=[
        "active",
        "overdue",
        "unknown",
        "early-stale",
        "before-issue",
        "future",
        "empty-term",
        "version",
        "filename",
        "agent",
        "session",
        "scope",
        "acl",
        "extra",
        "duplicate",
    ],
)
def test_invalid_even_if_selected(tmp_path: Path, raw: bytes) -> None:
    """Do not downgrade an active or malformed issuance to an archived record."""
    job, permit = _frozen(tmp_path, ("handoff", "released", raw))
    original = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="record_invalid"):
        job.plan()
    assert job.database.target.path.read_bytes() == original
    assert (
        AgentWorkplaceRegistry().workplace_agent_leases_dir(permit.documents).is_dir()
    )


def test_exact_host_authority(tmp_path: Path) -> None:
    """No implicit fallback, duplicate, overlap, surplus, or stale approval."""
    job, permit = _frozen(tmp_path, ("handoff", "released", _handoff()))
    original = job.database.target.path.read_bytes()
    plan = job.plan()
    (proof,) = permit.closed_leases
    with pytest.raises(MaintenanceError, match="record_invalid"):
        replace(job, archive_ids=frozenset()).plan()
    with pytest.raises(MaintenanceError, match="archive_mismatch"):
        replace(job, archive_ids=job.archive_ids | {"other"}).plan()
    for proofs in (
        (),
        (proof, proof),
        (replace(proof, status="revoked"),),
        (replace(proof, sha256=_digest(_handoff() + b"\n")),),
        (replace(proof, lease_id="other"),),
        (proof, replace(proof, lease_id="other")),
    ):
        changed = replace(permit, closed_leases=proofs)
        with pytest.raises(MaintenanceError, match="archive_mismatch"):
            replace(job, verify=lambda _: changed).apply(plan)
    key = lease_key("p", "flow", "r", "t", "handoff")
    overlap = replace(permit, leases=(LeasePermit(key, "a", "s", proof.sha256),))
    with pytest.raises(MaintenanceError, match="lease_mismatch"):
        replace(job, verify=lambda _: overlap).apply(plan)
    (entry,) = plan.lease_history
    with pytest.raises(MaintenanceError, match="plan_changed"):
        job.apply(replace(plan, lease_history=(replace(entry, document="edited"),)))
    assert job.database.target.path.read_bytes() == original
    assert AgentWorkplaceRegistry().workplace_agent_leases_dir(plan.documents).is_dir()


@pytest.mark.parametrize("in_place", [True, False])
@pytest.mark.parametrize("damage", ["lost", "changed", "position", "extra", "receipt"])
def test_replay_never_repairs_history(
    tmp_path: Path, in_place: bool, damage: str
) -> None:
    """A distinct receipt exposes even the loss of all archive rows at position 0."""
    job, _ = _frozen(tmp_path, ("handoff", "released", _handoff()), in_place=in_place)
    plan = job.plan()
    assert job.apply(plan).position == 0
    history = History(plan.workplace, "workplace")
    with history.write_connection() as con:
        if damage == "extra":
            History.insert(con, ARCHIVE, OWNER, {}, item_id="extra", position=2)
        elif damage == "position":
            con.execute(
                "UPDATE history_records SET position=2 WHERE kind=?", (ARCHIVE,)
            )
        elif damage == "changed":
            con.execute(
                "UPDATE history_records SET record='{}' WHERE kind=?", (ARCHIVE,)
            )
        else:
            kind = RECEIPT if damage == "receipt" else ARCHIVE
            assert (
                con.execute(
                    "DELETE FROM history_records WHERE kind=?", (kind,)
                ).rowcount
                == 1
            )
    damaged = job.database.target.path.read_bytes()
    with pytest.raises(MaintenanceError, match="archive_conflict"):
        job.apply(plan)
    assert job.database.target.path.read_bytes() == damaged


def test_preexisting_archive_before_rename(tmp_path: Path) -> None:
    """A preexisting archive blocks the cutover before v1 is fenced."""
    job, permit = _frozen(tmp_path, ("handoff", "released", _handoff()))
    with History(permit.documents, "workplace").write_connection() as con:
        History.insert(con, RECEIPT, OWNER, {}, item_id="v1", position=1)
    shutil.copyfile(job.database.target.path, HostRegistry(job.backup).path)
    with pytest.raises(MaintenanceError, match="archive_conflict"):
        job.plan()
    assert (
        AgentWorkplaceRegistry().workplace_agent_leases_dir(permit.documents).is_dir()
    )


def test_archive_atomicity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rollback the archive together with the binding. Retry the original plan."""
    job, _ = _frozen(tmp_path, ("handoff", "released", _handoff()))
    plan = job.plan()
    original = job.database.target.path.read_bytes()
    insert = History.insert

    def interrupt(con, kind, *args, **kwargs):
        result = insert(con, kind, *args, **kwargs)
        if kind == RECEIPT:
            assert con.in_transaction
            assert con.execute(
                "SELECT COUNT(*) FROM history_records WHERE kind=?", (ARCHIVE,)
            ).fetchone() == (1,)
            raise sqlite3.OperationalError("abort the archive publication")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(History, "insert", staticmethod(interrupt))
        with pytest.raises(DatabaseError):
            job.apply(plan)
    assert job.database.target.path.read_bytes() == original
    assert job.plan() == plan and job.apply(plan).position == 0
