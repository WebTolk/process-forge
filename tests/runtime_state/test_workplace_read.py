"""Exercise the native rehearsal in disposable stores, including loss of a reply."""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic, perf_counter_ns
from typing import cast
from uuid import uuid4

import pytest
import yaml

from processforge_core.agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    DirectorLeases,
    LeaseHolder,
    LeaseStatus,
    lease_key,
)
from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.agents.presence_repository import (
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    AmbiguousPresence,
    PresenceObservation,
    PresenceRepository,
    import_sessions,
)
from processforge_core.agents.registry import AgentWorkplaceRegistry
from processforge_core.database import DatabaseError, SchemaManager, SQLiteDriver
from processforge_core.executions.model import ExecutionError
from processforge_core.history.store import History
from processforge_core.maintenance import workplace_import
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.execution_migration import _digest
from processforge_core.maintenance.lease_archive import ClosedLease
from processforge_core.maintenance.workplace_import import ImportPlan, WorkplaceImport
from processforge_core.runtime.execution_admission import (
    ExecutionAdmission,
    prepare_registry_owner,
    registry_file_lock,
    try_registry_file_lock,
)
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Change, Cursor, ForeignSource
from processforge_core.runtime.workplace_state import WorkplaceState, workplace_state
from tests.runtime_state import test_lease_archive as archives
from tests.runtime_state import test_workplace_import as inputs
from tests.runtime_state.workplace import APPROVAL, SESSION, STANDALONE


def _unexpected(*args, **kwargs):
    pytest.fail("unexpected write, fallback or extra opening")


def _archive(root: Path) -> WorkplaceImport:
    job, _ = archives._frozen(
        root, ("handoff", "released", archives._handoff()), in_place=False
    )
    assert isinstance(job, WorkplaceImport)
    return job


def _after_commit(patch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    """Inject a fault after the real transaction and connection have closed."""
    destination = WorkplaceImport._destination

    @contextmanager
    def intercept(self, root, *, write=False):
        with destination(self, root, write=write) as tx:
            yield tx
        if write:
            action()

    patch.setattr(WorkplaceImport, "_destination", intercept)


def _files(plan: ImportPlan) -> dict[Path, bytes | None]:
    # A Windows guard can lock byte zero even on an empty file.
    def contents(path: Path) -> bytes | None:
        if path.is_dir():
            return None
        return path.read_bytes() if path.stat().st_size else b""

    return {
        path: contents(path)
        for root in (plan.documents, plan.backup, plan.workplace)
        for path in root.rglob("*")
    }


def _registry(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in HostRegistry(root).directory.iterdir()}


def _effects(job: WorkplaceImport, plan: ImportPlan) -> None:
    director = job.source.owner == OWNER
    target = DELIVERY_TARGET if director else PRESENCE_TARGET
    schemas = () if director else (PRESENCE_SCHEMA,)
    size = len(plan.manifest)
    with workplace_state(job.database, job.source, schemas=schemas) as tx:
        assert tx.matches_initial_rows(size)
        assert tx.snapshot().cursor == Cursor(job.source, size)
        facts = tx.changes(Cursor(job.source, 0), size + 1)
        assert tuple(fact.change for fact in facts) == plan.changes()
        assert tx.pending(target, size + 1) == facts
    if plan.lease_history:
        history = History(plan.workplace, "workplace")
        assert list(history.entries(archives.RECEIPT, OWNER)) == [
            {"count": len(plan.lease_history), "checkpoint": plan.checkpoint().decode()}
        ]
        documents = [r["document"] for r in history.entries(archives.ARCHIVE, OWNER)]
        assert documents == [entry.document for entry in plan.lease_history]


def _traced_read(
    job: WorkplaceImport, plan: ImportPlan, *, recover: bool = False
) -> int:
    """Trace only readback, including the owner's part of the same transaction."""
    readback = WorkplaceImport._readback
    reconcile = workplace_import.reconcile_import
    matches = WorkplaceState.matches_initial_rows
    owner = DirectorLeases if job.source.owner == OWNER else PresenceRepository
    read_import = owner.read_import
    connect = sqlite3.connect
    opens: list[str] = []
    queries: list[str] = []
    checked: list[WorkplaceState] = []
    reconciled: list[WorkplaceState] = []
    batches: list[WorkplaceState] = []

    def trace(database, *args, **kwargs):
        opens.append(database)
        con = connect(database, *args, **kwargs)
        con.set_trace_callback(queries.append)
        return con

    def check_size(tx, size):
        assert tx.connection.in_transaction and size == len(plan.manifest)
        result = matches(tx, size)
        if result:
            checked.append(tx)
        return result

    def compare(tx, current, *, publish=False):
        assert not publish and tx.connection.in_transaction
        assert checked and checked[0] is tx
        result = reconcile(tx, current, publish=publish)
        reconciled.append(tx)
        return result

    def batch(self, tx, *, now):
        assert len(reconciled) == 1 and tx is reconciled[0]
        assert tx.connection.in_transaction and now == plan.observed_at
        start = len(queries)
        result = read_import(self, tx, now=now)
        if owner is PresenceRepository:
            sql = queries[start:]
            assert sum("ledger_presence_sessions" in query for query in sql) == 1
        assert tx.connection.in_transaction
        batches.append(tx)
        return result

    def observe(self, *args):
        before = _files(plan)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(WorkplaceState, "matches_initial_rows", check_size)
            patch.setattr(workplace_import, "reconcile_import", compare)
            patch.setattr(owner, "read_import", batch)
            patch.setattr(PresenceRepository, "find", _unexpected)
            patch.setattr(DirectorLeases, "read", _unexpected)
            patch.setattr(DirectorLeases, "due", _unexpected)
            patch.setattr(sqlite3, "connect", trace)
            patch.setattr(HostRegistry, "ensure", _unexpected)
            patch.setattr(SchemaManager, "_register", _unexpected)
            patch.setattr(WorkplaceState, "acknowledge", _unexpected)
            patch.setattr(DirectorLeases, "authorized", _unexpected)
            patch.setattr(AgentPresenceReader, "find", _unexpected)
            patch.setattr(workplace_import, "owner_inventory", _unexpected)
            patch.setattr(workplace_import, "_lease_document", _unexpected)
            patch.setattr(workplace_import, "_files", _unexpected)
            result = readback(self, *args)
        assert _files(plan) == before
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(WorkplaceImport, "_readback", observe)
        operation = job.inspect if recover else job.apply
        assert operation(plan) == Cursor(job.source, len(plan.manifest))
    assert opens == [job.database.target.path.as_uri() + "?mode=ro"]
    assert len(batches) == 1 and batches == reconciled
    assert queries.count("BEGIN") == 1
    assert queries and any("runtime_state_pending" in sql for sql in queries)
    for sql in queries:
        statement = " ".join(sql.upper().split())
        assert statement.startswith("SELECT ") or statement in {
            "BEGIN",
            "ROLLBACK",
            "PRAGMA APPLICATION_ID",
            "PRAGMA FOREIGN_KEYS",
            "PRAGMA FOREIGN_KEYS=ON",
            "PRAGMA USER_VERSION",
        }
    return len(queries)


@pytest.mark.parametrize("archive_only", [False, True])
def test_readback_never_writes_or_falls_back(
    tmp_path: Path, archive_only: bool
) -> None:
    job = _archive(tmp_path) if archive_only else inputs._frozen_session(tmp_path)
    plan = job.plan()
    count = _traced_read(job, plan)
    assert _traced_read(job, plan, recover=True) == count
    assert _traced_read(job, plan) == count
    _effects(job, plan)


def _sessions(root: Path, count: int) -> WorkplaceImport:
    job = inputs._workplace(root)
    reader = AgentPresenceReader(job.documents)
    for index in range(count):
        session = f"session/{index}"
        inputs._write(reader.path("a", session), dict(SESSION, session_id=session))
    inputs._freeze(job)
    return job


def test_ledger_query_count_is_independent_of_session_count(tmp_path: Path) -> None:
    count = 5000 if os.environ.get("PF_TEST_WORKPLACE_SCALE") == "1" else 32
    small = _sessions(tmp_path / "single", 1)
    large = _sessions(tmp_path / "many", count)
    plan = large.plan()
    assert len(plan.manifest) == count
    assert _traced_read(small, small.plan()) == _traced_read(large, plan)


def _seed_ledger(job: WorkplaceImport, first: Change, count: int) -> None:
    """Write a real stream with the specified first fact and a full session index."""
    with workplace_state(
        job.database, job.source, write=True, schemas=(PRESENCE_SCHEMA,)
    ) as tx:
        facts = [tx.apply(first)]
        for index in range(1, count):
            session = f"extra/{index}"
            key = replace(first.key, parts=("a", session))
            facts.append(tx.apply(replace(first, key=key, message_id=session)))
        assert import_sessions(tx, tuple(facts), create=True)
        assert tx.matches_initial_rows(count)


@pytest.mark.parametrize("tail", ["sessions", "revision", "archive"])
def test_oversized_destination_rejected_before_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str
) -> None:
    job = _archive(tmp_path) if tail == "archive" else inputs._frozen_session(tmp_path)
    plan = job.plan()
    if tail == "sessions":
        # A matching prefix cannot justify ignoring the rest of the stream.
        (first,) = plan.changes()
        count = 10_001 if os.environ.get("PF_TEST_WORKPLACE_SCALE") == "1" else 33
        _seed_ledger(job, first, count)
    elif tail == "archive":
        assert plan.lease_history and not plan.manifest
        assert job.apply(plan) == Cursor(job.source, 0)
        DirectorLeases(job.database, job.source, clock=lambda: 20).grant(
            lease_key("p", "flow", "r", "t", "extra"),
            LeaseHolder("a", "s", "access"),
            expected_revision=0,
            message_id="extra",
            expires_at=40,
        )
    else:
        # The number of current keys still agrees, but the history has advanced.
        assert job.apply(plan) == Cursor(job.source, 1)
        fact = PresenceRepository(job.database, job.source).heartbeat(
            "a",
            "s",
            PresenceObservation(1, "p", "host", 21),
            expected=1,
            message_id="later",
            fresh_until=41,
        )
        assert fact is not None and fact.state.revision == 2

    before = _registry(plan.workplace)
    decoded = 0
    decode = WorkplaceState._decode

    def count_decode(self, *args):
        nonlocal decoded
        decoded += 1
        return decode(self, *args)

    monkeypatch.setattr(WorkplaceState, "_decode", count_decode)
    monkeypatch.setattr(workplace_import, "_publish_rows", _unexpected)
    monkeypatch.setattr(workplace_import, "publish_archive", _unexpected)
    with pytest.raises(MaintenanceError, match="readback_conflict") as failure:
        job.inspect(plan)
    cause = failure.value.__cause__
    assert isinstance(cause, MaintenanceError)
    assert cause.code == "workplace_import_conflict"
    assert decoded == 0
    with pytest.raises(MaintenanceError, match="^workplace_import_conflict$"):
        job.apply(plan)
    assert decoded == 0
    assert _registry(plan.workplace) == before


@pytest.mark.parametrize("damage", ["message", "deadline", "archive", "receipt"])
def test_matching_live_counts_still_require_exact_content(
    tmp_path: Path, damage: str
) -> None:
    ledger = damage in ("message", "deadline")
    job = inputs._frozen_session(tmp_path) if ledger else _archive(tmp_path)
    plan = job.plan()
    if ledger:
        (first,) = plan.changes()
        if damage == "message":
            first = replace(first, message_id="other")
        else:
            assert first.due_at is not None
            first = replace(first, due_at=first.due_at + 1)
        _seed_ledger(job, first, 1)
    else:
        assert job.apply(plan) == Cursor(job.source, 0)
        with History(plan.workplace, "workplace").write_connection() as con:
            kind = archives.ARCHIVE if damage == "archive" else archives.RECEIPT
            History.insert(con, kind, OWNER, {}, item_id="extra", position=2)
    with workplace_state(job.database, job.source) as tx:
        assert tx.matches_initial_rows(len(plan.manifest))
    before = _registry(plan.workplace)
    with pytest.raises(MaintenanceError, match="readback_conflict"):
        job.inspect(plan)
    reason = "workplace_import_conflict" if ledger else "archive_conflict"
    with pytest.raises(MaintenanceError, match=reason):
        job.apply(plan)
    assert _registry(plan.workplace) == before


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "extra",
        "revision",
        "status",
        "project",
        "task",
        "index",
        "short",
        "busy",
    ],
)
def test_apply_confirms_committed_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    committed: list[dict[str, bytes]] = []
    read_import = PresenceRepository.read_import

    def corrupt(self, tx, *, now):
        assert committed and ExecutionAdmission.held(None, job.documents)
        exact, indexed = read_import(self, tx, now=now)
        (found,) = exact
        if fault == "busy":
            raise DatabaseError("database_busy", retryable=True)
        if fault == "absent":
            return (), indexed
        if fault == "extra":
            return exact + exact, indexed
        if fault == "index":
            return exact, {}
        if fault == "short":
            return exact, {"s": replace(found, revision=True)}
        if fault == "revision":
            found = replace(found, revision=True)
        elif fault == "status":
            found = replace(found, status="stale")
        else:
            if fault == "project":
                observation = replace(found.observation, project_id="other")
            else:
                observation = replace(found.observation, task_id="other")
            found = replace(found, observation=observation)
        return (found,), indexed

    with monkeypatch.context() as patch:
        _after_commit(patch, lambda: committed.append(_registry(plan.workplace)))
        patch.setattr(PresenceRepository, "read_import", corrupt)
        reason = "readback_unconfirmed" if fault == "busy" else "readback_conflict"
        with pytest.raises(MaintenanceError, match=reason) as failure:
            job.apply(plan)
        assert failure.value.__cause__ is not None
    assert committed == [_registry(plan.workplace)]
    _effects(job, plan)
    assert job.inspect(plan) == Cursor(job.source, 1)


@pytest.mark.parametrize("wrong", ["written", "observed"])
@pytest.mark.parametrize("field", ["position", "uuid", "generation"])
def test_each_cursor_is_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: str, field: str
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    calls: list[bool] = []
    reconcile = workplace_import.reconcile_import

    def substitute(tx, current, *, publish=False):
        calls.append(publish)
        result = reconcile(tx, current, publish=publish)
        if publish == (wrong == "written"):
            if field == "position":
                return replace(result, position=0)
            source = result.source
            if field == "uuid":
                source = replace(source, database_uuid=str(uuid4()))
            else:
                source = replace(source, generation=source.generation + 1)
            return replace(result, source=source)
        return result

    monkeypatch.setattr(workplace_import, "reconcile_import", substitute)
    with pytest.raises(MaintenanceError, match="readback_conflict"):
        job.apply(plan)
    assert calls == [True, False]
    _effects(job, plan)


def test_presence_selectors_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = inputs._workplace(tmp_path)
    reader = AgentPresenceReader(job.documents)
    pairs = {
        ("a", "052"): (10, "online", "stale"),
        ("b", "052"): (11, "online", "online"),
        ("a", "52"): (9, "online", "stale"),
        ("a", "done"): (10, "checked_out", "checked_out"),
    }
    for (agent, session), (ttl, status, _) in pairs.items():
        row = dict(
            SESSION,
            agent_id=agent,
            session_id=session,
            heartbeat_ttl_seconds=ttl,
            status=status,
        )
        inputs._write(reader.path(agent, session), row)
    inputs._freeze(job)
    plan = job.plan()
    permit = inputs._permit(job, plan)
    denied = inputs._with_approval(job, replace(permit, projects=()))
    with pytest.raises(MaintenanceError, match="project_mismatch"):
        denied.apply(plan)
    assert not inputs._facts(job)
    _traced_read(job, plan)
    repo = PresenceRepository(job.database, job.source)
    with workplace_state(job.database, job.source, schemas=(PRESENCE_SCHEMA,)) as tx:
        exact, indexed = repo.read_import(tx, now=20)
        foreign = replace(repo, source=replace(job.source, generation=2))
        with pytest.raises(ForeignSource):
            foreign.read_import(tx, now=20)
    assert [(p.agent_id, p.session_id) for p in exact] == sorted(pairs)
    for found in exact:
        pair = found.agent_id, found.session_id
        assert found.status == pairs[pair][2]
        assert found == repo.find(agent_id=pair[0], session_id=pair[1], now=20)
    assert set(indexed) == {"052", "52", "done"}
    assert indexed["052"] is None
    with pytest.raises(AmbiguousPresence):
        repo.find(session_id="052", now=20)
    for session in ("52", "done"):
        assert indexed[session] == repo.find(session_id=session, now=20)

    read_import = PresenceRepository.read_import

    def choose_first(self, tx, *, now):
        results, selectors = read_import(self, tx, now=now)
        return results, {**selectors, "052": results[0]}

    def reverse(self, tx, *, now):
        results, selectors = read_import(self, tx, now=now)
        return results[::-1], selectors

    for substitute in (choose_first, reverse):
        with monkeypatch.context() as patch:
            patch.setattr(PresenceRepository, "read_import", substitute)
            with pytest.raises(MaintenanceError, match="readback_conflict"):
                job.inspect(plan)
    with pytest.raises(MaintenanceError, match="project_mismatch"):
        denied.inspect(plan)
    _effects(job, plan)


def test_ledger_reads_the_index_for_this_binding_only(tmp_path: Path) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    assert job.apply(plan).position == 1
    path = job.database.target.path
    source = job.source
    with closing(sqlite3.connect(path)) as con, con:
        con.executemany(
            "INSERT INTO ledger_presence_sessions VALUES (?,?,?,?,?)",
            [
                (str(uuid4()), source.generation, "s", "b", "p"),
                (source.database_uuid, source.generation + 1, "s", "c", "p"),
            ],
        )
    _traced_read(job, plan, recover=True)
    with closing(sqlite3.connect(path)) as con, con:
        changed = con.execute(
            "UPDATE ledger_presence_sessions SET project_id='other' WHERE agent_id='a'"
        )
        assert changed.rowcount == 1
    damaged = _registry(plan.workplace)
    repo = PresenceRepository(job.database, source)
    with workplace_state(job.database, source, schemas=(PRESENCE_SCHEMA,)) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            repo.read_import(tx, now=20)
    with pytest.raises(DatabaseError, match="database_corrupt"):
        repo.find(session_id="s", now=20)
    with pytest.raises(MaintenanceError, match="readback_conflict"):
        job.inspect(plan)
    assert _registry(plan.workplace) == damaged


@pytest.mark.parametrize("witness", [False, True])
def test_unrouted_session_needs_independent_evidence(
    tmp_path: Path, witness: bool
) -> None:
    root = tmp_path / "source"
    HostRegistry(root).initialize_new_workplace()
    job = inputs._native(tmp_path, root, "", tmp_path / "unused")
    inputs._write(AgentPresenceReader(root).path("a", "s"), STANDALONE)
    if witness:
        inputs._check_in(job)
    inputs._freeze(job)
    approved = inputs._authorize(job, ("a", "s"))
    if not witness:
        with pytest.raises(MaintenanceError, match="session_mismatch"):
            approved.plan()
        return
    plan = approved.plan()
    assert approved.apply(plan).position == 1
    with pytest.raises(MaintenanceError, match="project_mismatch"):
        job.inspect(plan)
    _effects(approved, plan)


def test_lease_term_and_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, project, grant = inputs._lease_source(tmp_path)
    directory = AgentWorkplaceRegistry().workplace_agent_leases_dir(root)
    single = inputs._native(tmp_path / "single", root, "project", project, (grant,))
    inputs._write_pinned_lease(root, grant)
    inputs._freeze(single)
    single_count = _traced_read(single, single.plan())

    job = inputs._native(tmp_path, root, "project", project, (grant,))
    raw = archives._handoff()
    (directory / "handoff.yaml").write_bytes(raw)
    proof = ClosedLease("handoff", "released", _digest(raw))
    lease = directory / "l.yaml"
    row = yaml.safe_load(lease.read_bytes())
    grants = [grant]
    for name, end in (
        ("a", 40),
        ("z", 39),
        ("later", 41),
        ("closed", 30),
        ("stale", 39),
    ):
        key = replace(grant.key, parts=(*grant.key.parts[:4], name))
        grants.append(replace(grant, key=key))
        item = dict(row, id=name, expires_at=f"1970-01-01T00:00:{end}Z")
        if name == "closed":
            item.update(status="released", updated_at="1970-01-01T00:00:15Z")
        elif name == "stale":
            item.update(status="stale", updated_at="1970-01-01T00:00:40Z")
        inputs._write(directory / f"{name}.yaml", item)

    def approve(candidate: ImportPlan):
        return replace(
            inputs._permit(job, candidate),
            observed_at=40,
            leases=tuple(grants),
            closed_leases=(proof,),
        )

    operation = replace(
        job, verify=approve, observed_at=40, archive_ids=frozenset({"handoff"})
    )
    inputs._freeze(operation)
    plan = operation.plan()
    assert len(plan.manifest) == 6
    assert tuple(item.proof for item in plan.lease_history) == (proof,)
    batch_limit = len(plan.manifest) + 1
    calls: list[tuple[int, int]] = []
    select_due = WorkplaceState.due

    def deadlines(self, now, limit):
        calls.append((now, limit))
        return select_due(self, now, limit)

    with monkeypatch.context() as patch:
        patch.setattr(WorkplaceState, "due", deadlines)
        assert _traced_read(operation, plan) == single_count
    assert calls == [(40, batch_limit)]
    _effects(operation, plan)
    repo = DirectorLeases(job.database, job.source)
    with workplace_state(job.database, job.source) as tx:
        current, due = repo.read_import(tx, now=40)
        foreign = DirectorLeases(job.database, replace(job.source, generation=2))
        with pytest.raises(ForeignSource):
            foreign.read_import(tx, now=40)
    keys = sorted((item.state.key for item in plan.manifest), key=lambda k: k.parts)
    assert current == tuple(repo.read(key) for key in keys)
    statuses = {item.key.parts[-1]: item.status for item in current}
    assert statuses["closed"] is LeaseStatus.RELEASED
    assert statuses["stale"] is LeaseStatus.EXPIRED
    assert due == repo.due(40, batch_limit)
    assert all(item.status is LeaseStatus.ACTIVE for item in due)
    assert [item.key.parts[-1] for item in due] == ["z", "a", "l"]
    assert [item.expires_at for item in due] == [39, 40, 40]
    before = _registry(plan.workplace)
    read_import = DirectorLeases.read_import

    def corrupt(self, tx, *, now):
        leases, batch = read_import(self, tx, now=now)
        first = leases[0]
        if fault == "source":
            wrong = replace(first, source=replace(first.source, generation=2))
        elif fault == "holder":
            wrong = replace(first, holder=replace(first.holder, access_id="other"))
        elif fault == "key":
            key = replace(first.key, parts=("other", *first.key.parts[1:]))
            wrong = replace(first, key=key)
        elif fault == "absent":
            return leases[1:], batch
        elif fault == "extra":
            return leases + (first,), batch
        elif fault == "reordered":
            return leases[::-1], batch
        elif fault == "due_missing":
            return leases, batch[1:]
        elif fault == "due_extra":
            return leases, batch + (first,)
        else:
            return leases, batch[::-1]
        return (wrong, *leases[1:]), batch

    monkeypatch.setattr(DirectorLeases, "authorized", _unexpected)
    with monkeypatch.context() as patch:
        patch.setattr(DirectorLeases, "read_import", corrupt)
        for fault in (
            "source",
            "holder",
            "key",
            "absent",
            "extra",
            "reordered",
            "due_missing",
            "due_extra",
            "due_order",
        ):
            # Only the first check is a replay of a known intact publication.
            check = operation.apply if fault == "source" else operation.inspect
            with pytest.raises(MaintenanceError, match="readback_conflict"):
                check(plan)
    assert before == _registry(plan.workplace)
    _effects(operation, plan)
    row["access"]["allowed_files"] = ["**"]
    for path in (lease, plan.backup / lease.relative_to(root)):
        inputs._write(path, row)
    with pytest.raises(MaintenanceError, match="access_mismatch"):
        operation.inspect(plan)
    assert before == _registry(plan.workplace)


@pytest.mark.parametrize("when", [-(2**63) - 1, 2**63, 20.0, True])
def test_director_refuses_invalid_observation_before_write(
    tmp_path: Path, when: int
) -> None:
    job = _archive(tmp_path)
    plan = job.plan()
    before = _registry(plan.workplace)
    with pytest.raises(MaintenanceError, match="target_invalid"):
        replace(job, observed_at=when).apply(plan)
    assert _registry(plan.workplace) == before


def test_equal_numeric_values_are_not_the_same_plan(tmp_path: Path) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    (item,) = plan.manifest
    original = _registry(plan.workplace)
    for changed in (
        replace(plan, observed_at=cast(int, 20.0)),
        *(
            replace(plan, manifest=(replace(item, state=state),))
            for state in (
                replace(item.state, revision=True),
                replace(item.state, revision=cast(int, 1.0)),
                replace(item.state, due_at=cast(int, 30.0)),
            )
        ),
    ):
        assert changed == plan and changed.checkpoint() != plan.checkpoint()
        for operation in (job.apply, job.inspect):
            with pytest.raises(MaintenanceError, match="plan_changed"):
                operation(changed)
    assert _registry(plan.workplace) == original


def test_write_body_failure_rolls_back_before_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    empty = _registry(plan.workplace)
    apply = WorkplaceState.apply
    fault = DatabaseError("database_busy", retryable=True)

    def abort(self, change):
        apply(self, change)
        assert self.connection.in_transaction
        raise fault

    monkeypatch.setattr(WorkplaceState, "apply", abort)
    monkeypatch.setattr(WorkplaceImport, "_readback", _unexpected)
    with pytest.raises(DatabaseError) as failure:
        job.apply(plan)
    assert failure.value is fault
    assert _registry(plan.workplace) == empty
    assert not inputs._facts(job)


def test_busy_commit_rolls_back_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold a real SHARED lock across the writer's attempt to commit."""
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    path = job.database.target.path
    empty = path.read_bytes()
    trace: list[str] = []
    reconcile = workplace_import.reconcile_import

    def hold_reader(tx, current, *, publish=False):
        assert publish and tx.connection.in_transaction
        result = reconcile(tx, current, publish=publish)
        assert result.position == 1
        reader.execute("BEGIN")
        row = reader.execute(
            "SELECT position FROM runtime_state_sources WHERE owner=?",
            (job.source.owner,),
        ).fetchone()
        assert row == (0,) and reader.in_transaction
        tx.connection.set_trace_callback(trace.append)
        return result

    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
    with closing(connection) as reader, monkeypatch.context() as patch:
        patch.setattr(job.database, "timeout_ms", 0)
        patch.setattr(workplace_import, "reconcile_import", hold_reader)
        patch.setattr(WorkplaceImport, "_readback", _unexpected)
        with pytest.raises(MaintenanceError, match="commit_unconfirmed") as failure:
            job.apply(plan)
        assert reader.in_transaction
        cause = failure.value.__cause__
        assert isinstance(cause, DatabaseError) and cause.code == "database_busy"
        original = cause.__context__
        assert isinstance(original, sqlite3.OperationalError)
        assert original.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert trace == ["COMMIT", "ROLLBACK"]

    inputs._assert_unpublished(job, empty)
    monkeypatch.setattr(WorkplaceImport, "_commit", _unexpected)
    monkeypatch.setattr(workplace_import, "_publish_rows", _unexpected)
    with pytest.raises(MaintenanceError, match="readback_conflict"):
        job.inspect(plan)
    inputs._assert_unpublished(job, empty)


@pytest.mark.parametrize("archive_only", [False, True])
@pytest.mark.parametrize("after_return", [False, True])
def test_committed_readback_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_only: bool,
    after_return: bool,
) -> None:
    job = _archive(tmp_path) if archive_only else inputs._frozen_session(tmp_path)
    plan = job.plan()
    database = job.database.target.path
    empty = database.read_bytes()

    def send_reply():
        # Drop a complete response at the transport boundary after gate release.
        assert job.apply(plan) == Cursor(job.source, len(plan.manifest))
        assert not ExecutionAdmission.held(None, plan.workplace)
        assert not ExecutionAdmission.held(None, plan.documents)
        raise TimeoutError("reply lost")

    if after_return:
        with pytest.raises(TimeoutError, match="reply lost"):
            send_reply()
    else:
        lost = DatabaseError("database_busy", retryable=True)

        def lose_reply():
            raise lost

        with monkeypatch.context() as patch:
            _after_commit(patch, lose_reply)
            with pytest.raises(MaintenanceError, match="commit_unconfirmed") as failure:
                job.apply(plan)
            assert failure.value.__cause__ is lost
    original = _registry(plan.workplace)
    assert database.read_bytes() != empty
    permit = inputs._permit(job, plan)
    withdrawn = replace(permit, safety=replace(APPROVAL, state="unknown"))
    calls: list[ImportPlan] = []

    def recheck(candidate):
        assert ExecutionAdmission.held(None, job.documents)
        assert ExecutionAdmission.held(None, plan.workplace)
        calls.append(candidate)
        return permit

    monkeypatch.setattr(WorkplaceImport, "_commit", _unexpected)
    monkeypatch.setattr(workplace_import, "_publish_rows", _unexpected)
    monkeypatch.setattr(workplace_import, "publish_archive", _unexpected)
    with pytest.raises(MaintenanceError, match="not_admitted"):
        inputs._with_approval(job, withdrawn).inspect(plan)
    recovery = replace(job, verify=recheck)
    assert recovery.inspect(plan) == Cursor(job.source, len(plan.manifest))
    assert len(calls) == 1 and _registry(plan.workplace) == original
    _effects(job, plan)

    # Roll back everything, including cursor, facts and any archive receipt.
    database.write_bytes(empty)
    with pytest.raises(MaintenanceError, match="readback_conflict"):
        recovery.inspect(plan)
    assert len(calls) == 2 and database.read_bytes() == empty
    assert not inputs._facts(job)


@pytest.mark.parametrize("phase", ["entry", "body", "release", "both"])
def test_admission_failures_preserve_the_primary_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    original = workplace_import.offline_admission
    fault = PermissionError("admission")
    busy = DatabaseError("database_busy", retryable=True)

    @contextmanager
    def admission(*roots):
        if phase == "entry":
            raise fault
        try:
            with original(*roots):
                yield
        finally:
            if phase in ("release", "both"):
                raise fault

    def reject(self, tx, *, now):
        raise busy

    monkeypatch.setattr(workplace_import, "offline_admission", admission)
    if phase in ("body", "both"):
        monkeypatch.setattr(PresenceRepository, "read_import", reject)
    reason = {"entry": "not_admitted", "release": "release_failed"}
    with pytest.raises(
        MaintenanceError, match=reason.get(phase, "readback_unconfirmed")
    ) as failure:
        job.apply(plan)
    assert failure.value.__cause__ is (fault if phase in reason else busy)
    if phase == "both":
        assert "release_failed" in str(failure.value.__notes__)
    assert not ExecutionAdmission.held(None, plan.workplace)
    assert not ExecutionAdmission.held(None, plan.documents)
    if phase == "entry":
        assert not inputs._facts(job)
    else:
        _effects(job, plan)


_DAMAGE = {
    "uuid": "UPDATE pf_store_meta SET store_id=?",
    "generation": "UPDATE runtime_state_sources SET generation=2",
    "schema": "DELETE FROM pf_schema_versions WHERE namespace='ledger_presence'",
    "published": "UPDATE host_control SET published=0",
    "history": "UPDATE history_control SET state='importing'",
    "key": "DELETE FROM runtime_state_current",
    "index": "DELETE FROM ledger_presence_sessions",
    "delivery": "DELETE FROM runtime_state_pending",
    "archive": "DELETE FROM history_records WHERE kind='director_lease_archive'",
    "receipt": "DELETE FROM history_records WHERE kind='director_lease_receipt'",
}


@pytest.mark.parametrize("fault", [*_DAMAGE, "missing", "denied", "busy", "selector"])
def test_readback_rejects_damaged_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    director = fault in ("archive", "receipt")
    job = _archive(tmp_path) if director else inputs._frozen_session(tmp_path)
    plan = job.plan()
    database = job.database.target.path
    damaged: list[dict[str, bytes]] = []
    monkeypatch.setattr(job.database, "timeout_ms", 0)

    def deny(self, *args, **kwargs):
        raise PermissionError("unreadable")

    def damage():
        if fault == "missing":
            database.unlink()
        elif fault == "selector":
            HostRegistry(plan.workplace).selector.write_bytes(b"[]")
        elif fault == "denied":
            monkeypatch.setattr(SQLiteDriver, "_connect", deny)
        elif fault == "busy":
            blocker = stack.enter_context(closing(sqlite3.connect(database)))
            blocker.execute("BEGIN EXCLUSIVE")
        else:
            with closing(sqlite3.connect(database)) as con, con:
                args = (uuid4().hex,) if fault == "uuid" else ()
                assert con.execute(_DAMAGE[fault], args).rowcount == 1
        damaged.append(_registry(plan.workplace))
        if fault in ("key", "delivery"):
            monkeypatch.setattr(WorkplaceState, "snapshot", _unexpected)
        monkeypatch.setattr(AgentPresenceReader, "find", _unexpected)
        monkeypatch.setattr(workplace_import, "owner_inventory", _unexpected)

    _after_commit(monkeypatch, damage)
    conflicts = {"uuid", "generation", "key", "index", "delivery", "archive", "receipt"}
    reason = "readback_conflict" if fault in conflicts else "readback_unconfirmed"
    with ExitStack() as stack:
        with pytest.raises(MaintenanceError, match=reason) as failure:
            job.apply(plan)
        cause = failure.value.__cause__
        assert cause is not None
        if fault == "busy":
            assert isinstance(cause, DatabaseError) and cause.code == "database_busy"
        if fault == "denied":
            assert isinstance(cause, DatabaseError)
            assert cause.code == "database_io_failed"
    assert damaged == [_registry(plan.workplace)]


def _wal_header(path: Path) -> None:
    # Simulate the two WAL format bytes without running a journal mode change.
    with path.open("r+b") as stream:
        stream.seek(18)
        stream.write(b"\x02\x02")


@pytest.mark.parametrize("side", ["documents", "backup", "workplace"])
@pytest.mark.parametrize("during_approval", [False, True])
def test_cold_before_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str, during_approval: bool
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    root = getattr(plan, side)
    before: list[dict[str, bytes]] = []

    def switch(candidate):
        permit = inputs._permit(job, candidate)
        _wal_header(HostRegistry(root).path)
        before.append(_registry(root))
        monkeypatch.setattr(SQLiteDriver, "_connect", _unexpected)
        return permit

    with pytest.raises(MaintenanceError, match="source_invalid"):
        if during_approval:
            replace(job, verify=switch).apply(plan)
        else:
            switch(plan)
            if side == "workplace":
                job.plan()
            else:
                job.apply(plan)
    assert before == [_registry(root)]


@pytest.mark.parametrize("phase", ["write", "readback", "inspect"])
def test_check_header_again_at_each_destination_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    job = inputs._frozen_session(tmp_path)
    plan = job.plan()
    damaged: list[dict[str, bytes]] = []
    checked = WorkplaceImport._checked_plan

    def change():
        _wal_header(job.database.target.path)
        damaged.append(_registry(plan.workplace))
        monkeypatch.setattr(SQLiteDriver, "_connect", _unexpected)

    def switch(self, root, supplied):
        current = checked(self, root, supplied)
        change()
        return current

    if phase == "inspect":
        assert job.apply(plan).position == 1
    if phase == "readback":
        _after_commit(monkeypatch, change)
    else:
        monkeypatch.setattr(WorkplaceImport, "_checked_plan", switch)
    if phase == "write":
        with pytest.raises(MaintenanceError, match="source_invalid"):
            job.apply(plan)
    else:
        operation = job.inspect if phase == "inspect" else job.apply
        with pytest.raises(MaintenanceError, match="readback_unconfirmed") as failure:
            operation(plan)
        assert isinstance(failure.value.__cause__, MaintenanceError)
        assert failure.value.__cause__.code == "workplace_import_source_invalid"
    assert damaged == [_registry(plan.workplace)]


def _compete(source: Path, target: Path, host: Path, director: bool) -> None:
    """An independent writer, with a separate host gate for legacy launches."""
    results: list[str | None] = []
    for root in (source, target):
        try:
            with ExecutionAdmission().workplace(root, deadline=monotonic() + 0.25):
                History(root, "workplace").append("ledger", "", {"event": "probe"})
            results.append("written")
        except ExecutionError as error:
            results.append(error.__dict__.get("registry_lock_phase"))
    owner = prepare_registry_owner()
    if director:
        directory = AgentWorkplaceRegistry().workplace_agent_leases_dir(source)
        with try_registry_file_lock(directory / "registry", owner=owner) as lock:
            if lock == "acquired":
                (directory / "probe.yaml").write_bytes(b"{}")
            results.append(lock)
    # This client does not take ExecutionAdmission. The test host controls
    # every launch. The production host must supply its own equivalent freeze.
    with try_registry_file_lock(host / "launch", owner=owner) as lock:
        if lock == "acquired":
            path = AgentPresenceReader(source).path("old", "s")
            inputs._write(path, dict(STANDALONE, agent_id="old"))
        results.append(lock)
    (host / "result.json").write_text(json.dumps(results), "utf-8")


def _probe(plan: ImportPlan, host: Path, director: bool) -> list[str]:
    path = host / "result.json"
    path.unlink(missing_ok=True)
    process = multiprocessing.get_context("spawn").Process(
        target=_compete, args=(plan.documents, plan.workplace, host, director)
    )
    process.start()
    try:
        process.join(timeout=30)
        assert process.exitcode == 0
        return json.loads(path.read_text("utf-8"))
    finally:
        if process.is_alive():
            process.terminate()
            process.join()
        process.close()


@pytest.mark.parametrize("director", [True, False])
def test_competing_process_during_owner_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, director: bool
) -> None:
    host = tmp_path / "host"
    probes: list[list[str]] = []
    owner = DirectorLeases if director else PresenceRepository
    original = owner.read_import

    def compete(self, tx, *, now):
        assert tx.connection.in_transaction
        probes.append(_probe(plan, host, director))
        return original(self, tx, now=now)

    with registry_file_lock(host / "launch"):
        job = _archive(tmp_path) if director else inputs._frozen_session(tmp_path)
        plan = job.plan()
        monkeypatch.setattr(owner, "read_import", compete)
        assert job.apply(plan).position == len(plan.manifest)
        assert probes == [["guard", "guard"] + ["guard_busy"] * (1 + director)]
        assert not AgentPresenceReader(plan.documents).path("old", "s").exists()
        _effects(job, plan)
    control = ["written", "written"] + ["acquired"] * (1 + director)
    assert _probe(plan, host, director) == control
    assert AgentPresenceReader(plan.documents).path("old", "s").is_file()
    for root in (plan.documents, plan.workplace):
        events = History(root, "workplace").entries("ledger")
        assert sum(event.get("event") == "probe" for event in events) == 1
    if director:
        leases = AgentWorkplaceRegistry().workplace_agent_leases_dir(plan.documents)
        assert (leases / "probe.yaml").read_bytes() == b"{}"


def test_flat_export_keeps_original_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = inputs._job(tmp_path)
    plan = job.plan()
    monkeypatch.setattr(WorkplaceImport, "_readback", _unexpected)
    assert job.apply(plan).position == len(plan.manifest)
    with pytest.raises(MaintenanceError, match="target_invalid"):
        job.inspect(plan)


def _measure(root: Path, count: int, variant: str) -> None:
    """Time the same disposable workload in the selected checkout, outside pytest."""
    job = _sessions(root, count)

    times: dict[str, int] = {}
    opens: Counter[str] = Counter(readback_destination=0)
    destination = WorkplaceImport._destination
    admission = WorkplaceImport._admission
    prepare = WorkplaceImport._prepare
    connect = sqlite3.connect
    targets = {
        job.database.target.path.as_uri(): "destination",
        HostRegistry(job.documents).path.as_uri(): "source",
    }
    phase = "plan"

    def record(database, *args, **kwargs):
        store = targets[database.partition("?")[0]]
        con = connect(database, *args, **kwargs)
        opens[f"{phase}_{store}"] += 1
        return con

    @contextmanager
    def held(self, path):
        with admission(self, path):
            start = perf_counter_ns()
            yield
            end = perf_counter_ns()
            if "committed" in times and variant != "base":
                times["readback"] = end - times["committed"]
        times["plan_hold" if phase == "plan" else "apply_hold"] = end - start

    def preparing(self, path):
        start = perf_counter_ns()
        current = prepare(self, path)
        times[f"{phase}_prepare"] = perf_counter_ns() - start
        return current

    @contextmanager
    def transaction(self, path, *, write=False):
        nonlocal phase
        if write:
            phase = "write"
        start = perf_counter_ns()
        with destination(self, path, write=write) as tx:
            yield tx
            leaving = perf_counter_ns()
        if write:
            end = perf_counter_ns()
            times["write_before_commit"] = leaving - start
            times["write_including_commit"] = end - start
            times["commit_and_close"] = end - leaving
            times["committed"] = end
            phase = "readback"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", record)
        patch.setattr(WorkplaceImport, "_admission", held)
        patch.setattr(WorkplaceImport, "_prepare", preparing)
        patch.setattr(WorkplaceImport, "_destination", transaction)
        start = perf_counter_ns()
        plan = job.plan()
        times["plan"] = perf_counter_ns() - start
        phase = "apply"
        start = perf_counter_ns()
        cursor = job.apply(plan)
        times["apply"] = perf_counter_ns() - start

    assert cursor == Cursor(job.source, count)
    assert opens["plan_destination"] == 1
    assert opens["write_destination"] == 1
    expected_opens = {"base": 0, "previous": 2 * count + 1, "candidate": 1}
    assert opens["readback_destination"] == expected_opens[variant]
    _effects(job, plan)
    del times["committed"]
    print(
        json.dumps(
            {
                "variant": variant,
                "sessions": count,
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "opens": dict(opens),
                "total_opens": sum(opens.values()),
                "milliseconds": {k: v / 1_000_000 for k, v in times.items()},
            },
            sort_keys=True,
        ),
        flush=True,
    )


if __name__ == "__main__":
    # Use this same file from each checkout, with that checkout on PYTHONPATH.
    if len(sys.argv) != 2 or sys.argv[1] not in ("base", "previous", "candidate"):
        raise SystemExit("Pass base, previous or candidate for 32 and 5000 sessions.")
    if (
        not Path(workplace_import.__file__).resolve().is_relative_to(Path.cwd() / "src")
        or not Path(inputs.__file__).resolve().is_relative_to(Path.cwd() / "tests")
        or hasattr(WorkplaceImport, "_readback") != (sys.argv[1] != "base")
        or hasattr(PresenceRepository, "read_import") != (sys.argv[1] == "candidate")
        or hasattr(DirectorLeases, "read_import") != (sys.argv[1] == "candidate")
        or not __debug__
    ):
        raise SystemExit("Check checkout, PYTHONPATH, variant and enabled assertions.")
    for size in (32, 5000):
        with tempfile.TemporaryDirectory() as temporary:
            _measure(Path(temporary).resolve(), size, sys.argv[1])
