"""Automatic path ownership, publication recovery and migration at the Core boundary."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
import yaml

from processforge_core.database import (
    Database,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaManager,
    SQLiteDriver,
    SqlStatement,
)
from processforge_core.work.start_intent import StartIntentError, fingerprint
from processforge_core.work.start_maintenance import _audit
from processforge_core.work.start_store import ScopeOverlap, StartStore


def make_store(project: Path) -> StartStore:
    flow = project / ".pf"
    flow.mkdir()
    database = Database(
        SQLiteDriver(),
        DatabaseTarget(
            flow / "project.db", DatabaseIdentity("a" * 32, "project", "test")
        ),
        timeout_ms=3000,
    )
    from processforge_core.executions.schema import EXECUTION_SCHEMA

    SchemaManager().initialize(database, (EXECUTION_SCHEMA,))
    return StartStore(database, project, flow, "test")


def plan(name: str, *paths: str) -> dict:
    run = "run-" + name
    capsule = "capsule for " + name
    pin = {
        "assignment_capsule": f".pf/contexts/assignment-capsules/{name}.capsule.yaml",
        "assignment_capsule_checksum": "sha256:"
        + hashlib.sha256(capsule.encode()).hexdigest(),
    }
    common = {"status": "in_progress", "objective": name, "process_execution": pin}
    value = {
        "schema_version": 1,
        "kind": "pf.work.start-intent",
        "project_id": "test",
        "objective": name,
        "run": {**common, "id": run},
        "assignment": {
            **common,
            "id": name,
            "run_id": run,
            "stage": "do",
            "allowed_files": list(paths),
        },
        "stage_id": "do",
        "stages": ["do"],
        "stage_override": "",
        "request": {},
        "capsule_text": capsule,
    }
    return {**value, "checksum": fingerprint(value)}


def test_racing_writers_acquire_one_complete_scope(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    barrier = Barrier(2)
    a, b = plan("a", "src/shared.py", "a.txt"), plan("b", "src/*.py", "b.txt")

    def compete(intent):
        barrier.wait(5)
        try:
            store.prepare(intent, "")
        except ScopeOverlap as error:
            assert len(error.conflicts) == 1
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        won = list(pool.map(compete, [a, b]))
    assert sorted(won) == [False, True]
    winner, loser = (a, b) if won[0] else (b, a)
    assert store.pending(winner["objective"]) == winner
    with pytest.raises(StartIntentError, match="work_start_publication_pending"):
        store.pending(loser["objective"])
    store.prepare(winner, "")
    store.finish(winner)
    assert _audit(store, False) == {
        "status": "ready",
        "publications": 1,
        "pending": 0,
        "active_paths": 2,
    }
    terminal = {**winner["assignment"], "status": "done"}
    store.release(terminal)
    store.prepare(loser, "")
    store.finish(loser)
    store.release(terminal)
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("c", "src/shared.py"), "")
    assert _audit(store, False)["active_paths"] == 2
    with store.database.read() as sql:
        row = sql.fetch_one(SqlStatement("SELECT count(*) FROM start_declared_paths"))
        assert row is not None and row[0] == 4


def test_import_audit_and_rebuild(tmp_path):
    store = make_store(tmp_path)
    historical, pending = plan("old", "same.py"), plan("next", "same.py")
    target = store.flow / "assignments"
    target.mkdir()
    for intent in [historical, pending]:
        folder = store.flow / "runs" / intent["run"]["id"]
        folder.mkdir(parents=True)
        (folder / "start-intent.json").write_text(json.dumps(intent))
        if intent is historical:
            (folder / "start-applied.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "applied",
                        "checksum": intent["checksum"],
                    }
                )
            )
            (folder / "run.yaml").write_text(
                yaml.safe_dump({**intent["run"], "status": "completed"})
            )
            (target / "old.yaml").write_text(
                yaml.safe_dump({**intent["assignment"], "status": "done"})
            )
            capsule = (
                store.project / intent["run"]["process_execution"]["assignment_capsule"]
            )
            capsule.parent.mkdir(parents=True)
            capsule.write_text(intent["capsule_text"], encoding="utf-8")
    store.initialize()
    assert store.pending("next") == pending
    store.finish(pending)
    assert _audit(store, False)["active_paths"] == 1
    with store.database.transaction() as session:
        session.execute(SqlStatement("DELETE FROM start_active_paths"))
    with pytest.raises(StartIntentError, match="work_start_paths_invalid"):
        _audit(store, False)
    assert _audit(store, True)["active_paths"] == 1
    with store.database.transaction() as session:
        session.execute(SqlStatement("DELETE FROM start_storage_state"))
    with pytest.raises(StartIntentError, match="work_start_storage_unavailable"):
        store.initialize()


def test_indexed_pending_ignores_finished_files(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.initialize()
    with store.database.transaction() as session:
        for i in range(1000):
            store._insert(session, plan("old-" + str(i)), True, True)

    def unexpected(*args):
        raise AssertionError("ready pending lookup traversed historical files")

    monkeypatch.setattr(Path, "glob", unexpected)
    store.initialize()
    assert store.pending("new") is None
    with store.database.read() as session:
        with session.stream(
            SqlStatement(
                "EXPLAIN QUERY PLAN SELECT * FROM start_publications WHERE applied=0"
            )
        ) as rows:
            assert any("start_pending" in str(row["detail"]) for row in rows)


def test_public_work_owns_paths_through_transition_release_and_cancel():
    import processforge as core
    from process_execution_smoke_support import fixture, stage_evidence

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.continuation import ContinuationService

    def scope(*files):
        return {
            "schema_version": 1,
            "assignment": {
                "allowed_actions": ["read", "write_product"],
                "allowed_files": list(files),
                "allowed_read_files": list(files),
                "execution_mode": {
                    "kind": "implementation",
                    "code_changes_allowed": True,
                    "artifact_changes_allowed": False,
                },
            },
        }

    with fixture() as (workplace, project, _):
        events = ProcessEventRecorder()
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), events
        )
        owner = service.start(
            objective="own files", scope_intent=scope("src/**", "a.txt")
        )
        assert owner["write_scope_admission"] == "allowed", owner
        selectors = dict(
            run_id=owner["run_id"],
            assignment_id=owner["assignment_id"],
            context_id=owner["context"]["id"],
        )

        def other():
            return service.start(
                objective="use files", scope_intent=scope("src/future.py", "b.txt")
            )

        rejected = other()
        assert (
            rejected["action"],
            rejected["blocked_paths"],
            rejected["remediation"],
        ) == ("blocked", ["src/future.py"], "wait_or_revise_scope")
        assert rejected["conflicts"][0]["other_assignment"] == owner["assignment_id"]
        free = service.start(objective="independent", scope_intent=scope("b.txt"))
        assert free["action"] == "created_new"
        cancellation = ContinuationService(project, workplace, core, events=events)
        cancel = dict(
            run_id=free["run_id"],
            assignment_id=free["assignment_id"],
            context_id=free["context"]["id"],
            capsule_checksum=free["context"]["checksum"],
            reason="release independent scope",
            apply=True,
        )
        assert cancellation.cancel_work(**cancel)["action"] == "cancelled"
        for artifact, gate in [
            ("brief", "prepare-ready"),
            ("change", "build-ready"),
            ("report", "verify-ready"),
        ]:
            assert other()["blocked_paths"] == ["src/future.py"]
            result = service.transition(
                **selectors,
                outcome="completed",
                notes="verified",
                evidence=stage_evidence(artifact, gate),
            )
        assert result["action"] == "run_completed", result
        successor = other()
        assert successor["action"] == "created_new", successor
        cancellation.cancel_work(**cancel)
        assert service.start(objective="third writer", scope_intent=scope("b.txt"))[
            "blocked_paths"
        ] == ["b.txt"]


def test_external_reservations_are_project_local_and_release_with_owner(tmp_path):
    from processforge_core.work.reservation_paths import path_key

    external = tmp_path / "shared" / "new.php"
    project = tmp_path / "project"
    project.mkdir()
    store = make_store(project)
    store.initialize()
    owner = plan("owner", "src/a.php")
    owner["assignment"]["reservation_paths"] = [str(external)]
    owner.pop("checksum")
    owner["checksum"] = fingerprint(owner)
    store.prepare(owner, "")
    store.finish(owner)
    other = plan("other", "src/b/*", "src/c.php")
    other["assignment"]["reservation_paths"] = [str(external.parent / "*.php")]
    other.pop("checksum")
    other["checksum"] = fingerprint(other)
    with pytest.raises(ScopeOverlap) as error:
        store.prepare(other, "")
    assert [c["other_scope"] for c in error.value.conflicts] == [
        path_key(external.as_posix())
    ]
    free = plan("free", "src/b/*", "src/c.php")
    store.prepare(free, "")
    store.finish(free)
    store.release({**free["assignment"], "status": "done"})
    store.release({**owner["assignment"], "status": "done"})
    store.prepare(other, "")
    assert _audit(store, False)["active_paths"] == 3
    assert not external.parent.exists()


def test_existing_dotted_sql_claim_blocks_canonical_spelling(tmp_path):
    from processforge_core.work.context import ContextContractError

    store = make_store(tmp_path)
    store.initialize()
    old = plan("legacy", "src/./a.php")
    with store.database.transaction() as session:
        store._insert(session, old, True, False)
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("canonical", "src/a.php"), "")
    with pytest.raises(ContextContractError, match="reservation_path_invalid"):
        store.prepare(plan("invalid", "free.php", "src/./a.php"), "")
    assert _audit(store, False)["active_paths"] == 1
    store.release({**old["assignment"], "status": "done"})
    store.prepare(plan("canonical", "src/a.php"), "")


def test_public_reservation_paths_use_device_names_without_granting_access():
    from pf_runtime.mcp_server import runtime_bootstrap, tool_result
    from process_execution_smoke_support import fixture

    with fixture() as (workplace, project, _):
        external = project.parent / "shared" / "new.php"
        inside = project / "src" / "a.php"

        def start(name, paths):
            return tool_result(
                "pf.work.start",
                {
                    "objective": name,
                    "project_root": str(project),
                    "scope_intent": {
                        "schema_version": 1,
                        "assignment": {
                            "allowed_read_files": ["README.md"],
                            "allowed_actions": ["read"],
                            "forbidden_files": ["src/a.php"],
                            "execution_mode": "read_only",
                            "reservation_paths": paths,
                        },
                    },
                },
                workplace,
                "",
                runtime_bootstrap(),
            )

        for invalid in (
            "./src/a.php",
            "src/./a.php",
            "src/../b.php",
            inside.parent.as_posix() + "/./a.php",
        ):
            assert (
                start("invalid paths", ["free.php", invalid])["reason"]
                == "reservation_path_invalid"
            )
        owner = start("reserve names", [str(inside), str(external)])
        assert owner["action"] == "created_new", owner
        assert (
            start("reserve names", [str(external), "src/a.php"])["action"]
            == "continue_existing"
        )
        assert (
            start("reserve names", ["src/a.php"])["reason"] == "scope_intent_mismatch"
        )
        capsule = (
            project
            / ".pf/contexts/assignment-capsules"
            / (owner["assignment_id"] + ".capsule.yaml")
        ).read_text(encoding="utf-8")
        assert "new.php" not in capsule
        permitted = yaml.safe_load(capsule)["execution_contract"]["scope"]
        assert permitted["allowed_files"] == [] and permitted["allowed_read_files"] == [
            "README.md"
        ]
        assert start("internal collision", ["src/a.php"])["blocked_paths"] == [
            "src/a.php"
        ]
        assert (
            start("external collision", [str(external)])["reason"]
            == "write_scope_overlap"
        )
        assert (
            start("separate paths", ["src/b/*", "src/c.php", "free.php"])["action"]
            == "created_new"
        )
        # A concurrent project can hold the same external file while the first owner is active.
        with fixture() as (workplace, project, _):
            assert start("second project", [str(external)])["action"] == "created_new"


def test_physical_writer_and_late_launch_share_release_fence(tmp_path):
    from processforge_core.database import DatabaseError

    store = make_store(tmp_path)
    store.initialize()
    intent = plan("a", "file.txt")
    store.prepare(intent, "")
    store.finish(intent)
    with store.database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_attempts(project_id,run_id,task_id,attempt,revision,generation,phase,collection,payload_json) VALUES('test','run-a','a',1,1,1,'running','pending','{}')"
            )
        )
        session.execute(
            SqlStatement("INSERT INTO execution_current VALUES('test','run-a','a',1)")
        )
    terminal = {**intent["assignment"], "status": "done"}
    with pytest.raises(StartIntentError, match="worker_not_quiescent"):
        store.release(terminal)
    assert _audit(store, False)["active_paths"] == 1
    with store.database.transaction() as session:
        session.execute(SqlStatement("DELETE FROM execution_current"))
    store.release(terminal)
    with pytest.raises(DatabaseError):
        with store.database.transaction() as session:
            session.execute(
                SqlStatement(
                    "INSERT INTO execution_current VALUES('test','run-a','a',1)"
                )
            )


def test_corrupt_legacy_import_publishes_no_owner(tmp_path):
    store = make_store(tmp_path)
    first, broken = plan("a", "file.txt"), plan("b", "other.txt")
    broken["objective"] = "changed"
    for intent in [first, broken]:
        folder = store.flow / "runs" / intent["run"]["id"]
        folder.mkdir(parents=True)
        (folder / "start-intent.json").write_text(json.dumps(intent))
    with pytest.raises(StartIntentError, match="work_start_intent_invalid"):
        store.initialize()
    assert not store.ready()
    assert not store.fence.exists()
    with store.database.read() as session:
        row = session.fetch_one(SqlStatement("SELECT count(*) FROM start_active_paths"))
        assert row is not None and row[0] == 0


def test_verified_handoff_retires_prior_capsule_atomically(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    old = plan("old", "src/**")
    store.prepare(old, "")
    store.finish(old)
    new = plan("new", "src/change.py")
    prior = dict(
        run_id="run-old",
        assignment_id="old",
        capsule_checksum=old["assignment"]["process_execution"][
            "assignment_capsule_checksum"
        ],
    )
    new["assignment"]["coordination_requirements"] = {"scope_predecessor": prior}
    new["checksum"] = fingerprint({k: v for k, v in new.items() if k != "checksum"})
    store.prepare(new, "old")
    store.finish(new)
    old_path = store.flow / "runs/run-old/run.yaml"
    assert (
        store.pending_reason(old_path, old["assignment"], required=True, active=True)
        == "work_write_scope_released"
    )
    store.release({**old["assignment"], "status": "cancelled"})
    assert _audit(store, False)["active_paths"] == 1


def test_abrupt_exit_before_documents_recovers_without_waiting_for_lock_age(tmp_path):
    import subprocess
    import sys

    import processforge as core

    from processforge_core.process_execution import ProcessExecutionService

    store = make_store(tmp_path)
    (store.flow / "process-forge.yaml").write_text(
        "schema_version: 1\nproject:\n  id: test\n"
    )
    store.initialize()
    child = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from test_start_store import plan
import processforge as core
from processforge_core.database import Database, DatabaseIdentity, DatabaseTarget, SQLiteDriver
from processforge_core.process_execution import ProcessExecutionService
from processforge_core.work.start_store import StartStore
project = Path(sys.argv[1])
flow = project / ".pf"
db = Database(SQLiteDriver(), DatabaseTarget(flow / "project.db", DatabaseIdentity("a"*32, "project", "test")))
with ProcessExecutionService(project, None, core)._start_lock():
    StartStore(db, project, flow, "test").prepare(plan("crash", "file.py"), "")
    os._exit(73)
"""
    stopped = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(tmp_path),
            str(Path(__file__).parent.resolve()),
        ],
        check=False,
        timeout=30,
    )
    assert stopped.returncode == 73
    with ProcessExecutionService(tmp_path, None, core)._start_lock():
        assert store.pending("crash") == plan("crash", "file.py")
