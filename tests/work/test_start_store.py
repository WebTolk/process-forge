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
    with database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_state VALUES(1,'test',0,'sql','ready','complete',0,1,NULL,NULL)"
            )
        )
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
        store = StartStore.open(project, workplace)
        with store.database.transaction() as session:
            session.execute(
                SqlStatement("UPDATE execution_state SET active_coverage='unknown'")
            )
        waiting = cancellation.request("cancel_work", **cancel)
        assert waiting["reason"] == "worker_quiescence_unknown", waiting
        assert (
            service._load_assignment(free["assignment_id"])["status"] == "in_progress"
        )
        with store.database.transaction() as session:
            session.execute(
                SqlStatement("UPDATE execution_state SET active_coverage='complete'")
            )
        assert cancellation.cancel_work(**cancel)["action"] == "cancelled"
        for command, selector, identifier in [
            ("task-complete", "--task", free["assignment_id"]),
            ("run-complete", "--run", free["run_id"]),
        ]:
            args = [command, "--project-root", str(project), selector, identifier]
            if command == "task-complete":
                args.extend(["--summary", "must preserve cancellation"])
            refusal = core.native_action_result(args)
            assert refusal.exit_code != 0 and "work_is_terminal" in refusal.output, (
                refusal
            )
        assert cancellation.cancel_work(**cancel)["already_applied"]
        for artifact, gate in [
            ("brief", "prepare-ready"),
            ("change", "build-ready"),
            ("report", "verify-ready"),
        ]:
            assert other()["blocked_paths"] == ["src/future.py"]
            if artifact == "report":
                store = StartStore.open(project, workplace)
                register_worker(store, selectors["run_id"], selectors["assignment_id"])
                refused = service.transition(
                    **selectors,
                    outcome="completed",
                    notes="verified",
                    evidence=stage_evidence(artifact, gate),
                )
                assert (refused["action"], refused["reason"]) == (
                    "blocked",
                    "worker_not_quiescent",
                )
                journal = (
                    store.flow / "runs" / selectors["run_id"] / "completion-intent.yaml"
                )
                assert journal.is_file()
                assert service.state(**selectors)["action"] != "run_completed"
                from process_execution_smoke_support import event_types

                assert "run.completed" not in event_types(project)
                assert other()["blocked_paths"] == ["src/future.py"]
                with store.database.transaction() as session:
                    session.execute(SqlStatement("DELETE FROM execution_current"))
            result = service.transition(
                **selectors,
                outcome="completed",
                notes="verified",
                evidence=stage_evidence(artifact, gate),
            )
        assert result["action"] == "run_completed", result
        assert not journal.exists()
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
        import runpy

        assert "new.php" not in capsule
        parsed = yaml.safe_load(capsule)
        contract = parsed["execution_contract"]
        assert contract["assignment_intent"]["reservation_paths_version"] == 2
        root = Path(__file__).resolve().parents[2]
        validate = runpy.run_path(
            str(root / "tools/validate-process-forge-schemas.py")
        )["validate_against_schema"]
        for schema_name, document in (
            ("execution-contract", contract),
            ("context-capsule", parsed),
        ):
            schema = json.loads(
                (root / "schemas" / (schema_name + ".schema.json")).read_text(
                    encoding="utf-8"
                )
            )
            validate(document, schema, schema_name)
        permitted = contract["scope"]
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
    from processforge_core.executions.composition import _ProjectExecutionRepository
    from processforge_core.executions.model import ExecutionError
    from tests.executions.test_repository import payload

    store = make_store(tmp_path)
    store.initialize()
    old = plan("old", "src/**")
    store.prepare(old, "")
    store.finish(old)
    repo = _ProjectExecutionRepository(
        store.database, store.project_id, tmp_path, store.flow
    )
    request = json.loads(payload("old"))
    request["run_id"] = "run-old"
    request["status"] = "planned"
    encoded = json.dumps(request)
    generation = repo.readiness().generation
    first = repo.allocate_attempt("run-old", "old", encoded, generation=generation)
    request["status"] = "manual_required"
    first = repo._finalize_prepared(first, json.dumps(request))
    collected = repo._collect_manual(first, "collected")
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
    with pytest.raises(ExecutionError, match="work_write_scope_released"):
        repo.allocate_attempt("run-old", "old", encoded, generation=generation)
    assert repo.load_latest("run-old", "old") == collected
    with store.database.read() as sql:
        head = sql.fetch_one(
            SqlStatement(
                "SELECT latest_attempt,next_attempt FROM execution_heads WHERE run_id='run-old' AND task_id='old'"
            )
        )
        assert head is not None and (head["latest_attempt"], head["next_attempt"]) == (
            1,
            2,
        )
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


def register_worker(store, run_id, assignment_id):
    owner = (store.project_id, run_id, assignment_id)
    with store.database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_attempts(project_id,run_id,task_id,attempt,revision,generation,phase,collection,payload_json) "
                "VALUES(?,?,?,1,1,1,'running','pending','{}')",
                owner,
            )
        )
        session.execute(
            SqlStatement("INSERT INTO execution_current VALUES(?,?,?,1)", owner)
        )


def signed(intent):
    intent["checksum"] = fingerprint(
        {k: v for k, v in intent.items() if k != "checksum"}
    )
    return intent


def test_rebuild_refuses_duplicate_owners_and_missing_cache_cannot_admit(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    old, new = plan("first", "src/**"), plan("second", "src/a.php")
    store.prepare(old, "")
    with store.database.transaction() as session:
        session.execute(SqlStatement("DELETE FROM start_active_paths"))
    with pytest.raises(ScopeOverlap):
        store.prepare(new, "")
    # Simulate the inconsistent persisted pair an earlier version could admit.
    with store.database.transaction() as session:
        store._insert(session, new, False, False)
    with pytest.raises(ScopeOverlap):
        _audit(store, True)
    with store.database.read() as session:
        row = session.fetch_one(SqlStatement("SELECT count(*) FROM start_active_paths"))
        assert row is not None and row[0] == 1


def test_marker_health_and_interrupted_publication(tmp_path, monkeypatch):
    from processforge_core.work import start_store

    store = make_store(tmp_path)
    publish = start_store.publish_capsule_bytes

    def interrupted(path, raw):
        if path == store.ready_stamp:
            raise OSError("interrupted")
        publish(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(start_store, "publish_capsule_bytes", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            store.initialize()
    assert store.fence.is_file() and not store.ready_stamp.exists()
    with pytest.raises(StartIntentError, match="work_start_storage_unavailable"):
        store.ready()
    store.initialize()
    marker = store.ready_stamp.read_bytes()
    store.ready_stamp.write_bytes(marker[:10])
    with pytest.raises(StartIntentError, match="work_start_storage_unavailable"):
        store.ready()
    store.initialize(repair_marker=True)
    assert store.ready() and store.ready_stamp.read_bytes() == marker
    store.ready_stamp.write_bytes(b'{"project_id":"foreign"}')
    with pytest.raises(StartIntentError, match="work_start_storage_unavailable"):
        store.initialize(repair_marker=True)


def test_handoff_requires_managed_owner_and_complete_execution_coverage(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    old, new = plan("old", "src/**"), plan("new", "src/a.php")
    new["assignment"]["coordination_requirements"] = {
        "scope_predecessor": {
            "assignment_id": "old",
            "run_id": "run-old",
            "capsule_checksum": old["assignment"]["process_execution"][
                "assignment_capsule_checksum"
            ],
        }
    }
    signed(new)
    with pytest.raises(StartIntentError, match="predecessor_not_managed"):
        store.prepare(new, "old")
    store.prepare(old, "")
    store.finish(old)
    with store.database.transaction() as session:
        session.execute(
            SqlStatement("UPDATE execution_state SET active_coverage='unknown'")
        )
    with pytest.raises(StartIntentError, match="worker_quiescence_unknown"):
        store.prepare(plan("disjoint", "another.txt"), "")
    with pytest.raises(StartIntentError, match="worker_quiescence_unknown"):
        store.prepare(new, "old")
    with pytest.raises(StartIntentError, match="worker_quiescence_unknown"):
        store.release({**old["assignment"], "status": "done"})
    assert _audit(store, False)["active_paths"] == 1


def test_two_implicit_readers_allow_writer_but_explicit_reservation_is_held(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    for name in ("reader-a", "reader-b"):
        reader = plan(name, "src/a.php")
        reader["assignment"].update(
            execution_mode={
                "kind": "read_only",
                "code_changes_allowed": False,
                "artifact_changes_allowed": False,
            },
            allowed_read_files=["src/a.php"],
            reservation_paths=[name + ".log"],
        )
        store.prepare(signed(reader), "")
        store.finish(reader)
    store.prepare(plan("writer", "src/a.php"), "")
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("logs", "reader-a.log"), "")


@pytest.mark.parametrize(
    "names,standalone,prior_successor",
    [
        (("aa", "zz"), False, False),
        (("zz", "aa"), False, False),
        (("aa", "zz"), True, False),
        (("aa", "zz"), False, True),
        (("zz", "aa"), True, True),
    ],
)
def test_import_retains_only_the_successor_of_a_signed_handoff(
    tmp_path, names, standalone, prior_successor
):
    store = make_store(tmp_path)
    old, new = (plan(name, "same.php") for name in names)
    note = store.flow / "handoffs" / "transfer.md"
    note.parent.mkdir()
    note.write_bytes(b"transfer writer")
    retired = plan("retired", "same.php")
    sequence = [old, retired, new] if prior_successor else [old, new]
    for item in sequence:
        assignment = item["assignment"]
        identity = dict(
            project_id="test",
            run_id=assignment["run_id"],
            assignment_id=assignment["id"],
        )
        raw = yaml.safe_dump({"execution_contract": {"identity": identity}})
        item["capsule_text"] = raw
        pin = assignment["process_execution"]
        pin["assignment_capsule_checksum"] = (
            "sha256:" + hashlib.sha256(raw.encode()).hexdigest()
        )
        cap = store.project / pin["assignment_capsule"]
        cap.parent.mkdir(parents=True, exist_ok=True)
        cap.write_bytes(raw.encode())
        if item is not old:
            assignment["coordination_requirements"] = {
                "scope_predecessor": dict(
                    assignment_id=names[0],
                    run_id=old["run"]["id"],
                    capsule_checksum=old["assignment"]["process_execution"][
                        "assignment_capsule_checksum"
                    ],
                ),
                "scope_handoff": dict(
                    path=".pf/handoffs/transfer.md",
                    checksum="sha256:" + hashlib.sha256(note.read_bytes()).hexdigest(),
                ),
            }
        signed(item)
        folder = store.flow / "runs" / item["run"]["id"]
        folder.mkdir(parents=True)
        (folder / "start-intent.json").write_text(json.dumps(item))
        (folder / "start-applied.json").write_text(
            json.dumps(
                {"schema_version": 1, "status": "applied", "checksum": item["checksum"]}
            )
        )
        (folder / "run.yaml").write_text(yaml.safe_dump(item["run"]))
        path = store.flow / "assignments" / (assignment["id"] + ".yaml")
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            yaml.safe_dump(
                {**assignment, "status": "done"} if item is retired else assignment
            )
        )
        if standalone and item is old:
            (folder / "start-intent.json").unlink()
            (folder / "start-applied.json").unlink()
    if standalone:
        predecessor = store.flow / "assignments" / (names[0] + ".yaml")
        original = predecessor.read_bytes()
        altered = yaml.safe_load(original)
        altered["process_execution"]["assignment_capsule_checksum"] = (
            "sha256:" + "0" * 64
        )
        predecessor.write_text(yaml.safe_dump(altered))
        with pytest.raises(StartIntentError, match="predecessor_changed"):
            store.initialize()
        predecessor.write_bytes(original)
    store.initialize()
    assert _audit(store, False) == {
        "status": "ready",
        "publications": len(sequence) - int(standalone),
        "pending": 0,
        "active_paths": 1,
    }
    with pytest.raises(ScopeOverlap) as blocked:
        store.prepare(plan("other", "same.php"), "")
    assert blocked.value.conflicts[0]["other_assignment"] == names[1]


def test_task_commands_cannot_change_a_pending_start(monkeypatch):
    from argparse import Namespace

    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, initial):
        service = ProcessExecutionService(project, workplace, core)
        objective = "recover pending identity"

        def stop_after_prepare(store, intent, predecessor):
            prepare(store, intent, predecessor)
            raise StartIntentError("interrupted")

        def stop_before_receipt(store, intent):
            raise StartIntentError("interrupted")

        prepare = StartStore.prepare
        for method, interrupt in [
            ("prepare", stop_after_prepare),
            ("finish", stop_before_receipt),
        ]:
            with monkeypatch.context() as patch:
                patch.setattr(StartStore, method, interrupt)
                result = service.start(objective=objective)
            assert result["reason"] == "interrupted", result
            pending = StartStore.open(project, workplace).pending(objective)
            assert pending is not None
            task = pending["assignment"]["id"]
            with pytest.raises(SystemExit, match="work_start_publication_pending"):
                core.command_task_create(
                    Namespace(project_root=project, run=initial["run_id"], id=task)
                )
            shadow = project / "shadow.md"
            shadow.write_text(
                f"---\nid: {task}\nrun_id: unrelated\n---\n", encoding="utf-8"
            )
            with pytest.raises(SystemExit, match="work_start_publication_pending"):
                core.command_assignment_capsule(
                    Namespace(project_root=project, assignment=shadow)
                )
            if method == "finish":
                path = project / ".pf/assignments" / (task + ".yaml")
                before = path.read_bytes()
                args = Namespace(project_root=project, task=task)
                for command in (core.command_task_start, core.command_task_complete):
                    with pytest.raises(
                        SystemExit, match="work_start_publication_pending"
                    ):
                        command(args)
                assert path.read_bytes() == before
        recovered = service.start(objective=objective)
        assert recovered["action"] == "created_new"
        assert recovered["assignment_id"] == task


def test_sql_upgrade_recomputes_existing_read_only_declarations(tmp_path):
    from processforge_core.work.start_schema import LEGACY_PATH_INDEX, START_SCHEMA

    store = make_store(tmp_path)
    SchemaManager().apply(store.database, (START_SCHEMA, LEGACY_PATH_INDEX))
    reader = plan("reader", "shared.php")
    reader["assignment"]["execution_mode"] = {
        "kind": "read_only",
        "code_changes_allowed": False,
        "artifact_changes_allowed": False,
    }
    signed(reader)
    with store.database.transaction() as session:
        store._insert(session, reader, True, False)
        session.execute(
            SqlStatement(
                "INSERT INTO start_declared_paths VALUES('run-reader','shared.php','shared.php')"
            )
        )
        session.execute(
            SqlStatement(
                "INSERT INTO start_active_paths VALUES('run-reader','shared.php','shared.php',0)"
            )
        )
        session.execute(
            SqlStatement("INSERT INTO start_storage_state VALUES(1,'test')")
        )
    marker = json.dumps(store.fence_record(), sort_keys=True).encode() + b"\n"
    store.fence.parent.mkdir(parents=True)
    store.fence.write_bytes(marker)
    store.ready_stamp.write_bytes(marker)
    store.initialize()
    store.prepare(plan("writer", "shared.php"), "")
    assert _audit(store, False) == {
        "status": "ready",
        "publications": 2,
        "pending": 1,
        "active_paths": 1,
    }


def test_upgrade_rekeys_historical_declarations_without_losing_their_owner(
    tmp_path, monkeypatch
):
    import os

    from processforge_core.work import start_store
    from processforge_core.work.start_schema import (
        ACTIVE_OWNER_INDEX,
        LEGACY_PATH_INDEX,
        START_SCHEMA,
        TERMINAL_SCHEMA,
    )

    store = make_store(tmp_path)
    SchemaManager().apply(
        store.database,
        (START_SCHEMA, LEGACY_PATH_INDEX, ACTIVE_OWNER_INDEX, TERMINAL_SCHEMA),
    )
    owner = plan("older", "src/İ.py")
    request = plan("next", "src/İ.py")["assignment"]
    with monkeypatch.context() as patch, store.database.transaction() as session:
        if os.name == "nt":
            patch.setattr(start_store, "path_key", str.lower)
        store._insert(session, owner, True, False)
        session.execute(
            SqlStatement("INSERT INTO start_storage_state VALUES(1,'test')")
        )
    marker = json.dumps(store.fence_record(), sort_keys=True).encode() + b"\n"
    store.fence.parent.mkdir(parents=True)
    store.fence.write_bytes(marker)
    store.ready_stamp.write_bytes(marker)
    with store.database.read() as session:
        if os.name == "nt":
            with pytest.raises(StartIntentError, match="work_start_paths_invalid"):
                store.conflicts(session, request, "")
        else:
            assert store.conflicts(session, request, "")
    store.initialize()
    with store.database.read() as session:
        assert store.conflicts(session, request, "")[0]["other_assignment"] == "older"
        assert store.conflicts(session, plan("mask", "src/?.py")["assignment"], "")
    assert _audit(store, False)["active_paths"] == 1


def test_failed_upgrade_fences_both_existing_workers_until_one_retires(
    tmp_path, monkeypatch
):
    from processforge_core.executions.model import ExecutionError
    from processforge_core.work.start_boundaries import (
        begin_terminal_members,
        check_publication,
        release_paths,
    )
    from processforge_core.work.start_intent import storage_owner
    from processforge_core.work.start_schema import (
        ACTIVE_OWNER_INDEX,
        LEGACY_PATH_INDEX,
        START_SCHEMA,
        TERMINAL_SCHEMA,
    )

    store = make_store(tmp_path)
    SchemaManager().apply(
        store.database,
        (START_SCHEMA, LEGACY_PATH_INDEX, ACTIVE_OWNER_INDEX, TERMINAL_SCHEMA),
    )
    marker = json.dumps(store.fence_record(), sort_keys=True).encode() + b"\n"
    store.fence.parent.mkdir(parents=True)
    store.fence.write_bytes(marker)
    store.ready_stamp.write_bytes(marker)
    monkeypatch.setattr(StartStore, "open", classmethod(lambda cls, project: store))
    owners = [plan("mask", "src/?.py"), plan("literal", "src/İ.py")]
    with store.database.transaction() as session:
        session.execute(
            SqlStatement("INSERT INTO start_storage_state VALUES(1,'test')")
        )
        for intent in owners:
            task = intent["assignment"]
            task["allowed_actions"] = ["read", "write_product"]
            task["execution_mode"] = {
                "kind": "implementation",
                "code_changes_allowed": True,
            }
            task["start_storage"] = storage_owner(task)
            store._insert(session, signed(intent), True, False)
    with pytest.raises(ScopeOverlap):
        store.initialize()
    for intent in owners:
        task = intent["assignment"]
        run_path = store.flow / "runs" / task["run_id"] / "run.yaml"
        assert (
            check_publication(tmp_path, run_path, "test", task, executing=True)
            == "work_start_paths_migration_required"
        )
        with (
            pytest.raises(ExecutionError, match="work_start_paths_migration_required"),
            store.database.transaction() as session,
        ):
            store.admit_execution(session, task["run_id"], task["id"])
    retiring, survivor = (intent["assignment"] for intent in owners)
    run_path = store.flow / "runs" / retiring["run_id"] / "run.yaml"
    begin_terminal_members(tmp_path, run_path, [retiring])
    release_paths(tmp_path, run_path, {**retiring, "status": "cancelled"})
    store.initialize()
    with store.database.transaction() as session:
        store.admit_execution(session, survivor["run_id"], survivor["id"])
        with pytest.raises(ExecutionError, match="work_write_scope_released"):
            store.admit_execution(session, retiring["run_id"], retiring["id"])
        history = session.fetch_one(
            SqlStatement("SELECT count(*) FROM start_declared_paths")
        )
        assert history is not None and history[0] == 2


def test_legacy_explicit_reservation_preserves_possible_spellings_and_exact_retry(
    tmp_path,
):
    import os

    from processforge_core.work.reservation_paths import (
        RESERVATION_PATHS_VERSION,
        explicit_paths,
        retry_reservation_scope,
    )

    store = make_store(tmp_path)
    store.initialize()
    old = plan("older")
    saved = "src/i\u0307.py"
    old["assignment"].update(
        execution_mode={"kind": "read_only"}, reservation_paths=[saved]
    )
    signed(old)
    store.prepare(old, "")
    store.finish(old)
    for raw in ("src/İ.py", saved, "src/?.py"):
        desired = {"reservation_paths": [raw]}
        canonical = explicit_paths(tmp_path, desired)
        scope = {"assignment": {"reservation_paths": canonical}}
        expected = [saved] if os.name == "nt" and raw == "src/İ.py" else canonical
        retry = retry_reservation_scope(tmp_path, scope, [raw], old["assignment"])
        assert (
            retry is not None and retry["assignment"]["reservation_paths"] == expected
        )
        if os.name == "nt" or raw == saved:
            with pytest.raises(ScopeOverlap):
                store.prepare(plan("other", raw), "")
    store.prepare(plan("unrelated", "src/free.py"), "")
    store.release({**old["assignment"], "status": "cancelled"})
    for name, path in (("expanded", saved), ("single", "src/İ.py")):
        current = plan(name)
        current["assignment"].update(
            reservation_paths=[path],
            reservation_paths_version=RESERVATION_PATHS_VERSION,
        )
        store.prepare(signed(current), "")


def test_legacy_retry_normalizes_each_path_in_a_mixed_scope(tmp_path):
    import os

    from processforge_core.work.reservation_paths import (
        explicit_paths,
        retry_reservation_scope,
    )

    def request(paths):
        normalized = explicit_paths(tmp_path, {"reservation_paths": paths})
        return {"assignment": {"reservation_paths": normalized}}

    original = ["src/[A].py", "src/**/İ.py"]
    current = request(original)
    for old_class in ("[A]", "[a]"):
        stored = ["src/**/i\u0307.py", f"src/{old_class}.py"]
        retried = retry_reservation_scope(
            tmp_path, current, original, {"reservation_paths": stored}
        )
        assert retried is not None
        assert retried["assignment"]["reservation_paths"] == (
            stored if os.name == "nt" else current["assignment"]["reservation_paths"]
        )
    changed = ["src/[B].py", "src/**/İ.py"]
    new_scope = request(changed)
    assert (
        retry_reservation_scope(
            tmp_path, new_scope, changed, {"reservation_paths": stored}
        )
        == new_scope
    )


def test_archived_ids_cannot_be_reallocated_with_original_files_offline(capsys):
    from argparse import Namespace

    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.work.history_catalog import WorkHistoryCatalog

    with fixture() as (workplace, project, initial):
        store = StartStore.open(project, workplace)
        history = WorkHistoryCatalog(store.database, store.flow)
        old_run, old_task = "garage-a-7", "a-7"
        run_path = store.flow / "runs" / old_run / "run.yaml"
        task_path = store.flow / "assignments" / (old_task + ".yaml")
        archived_goal = "Historical release"
        core.write_yaml_file_atomic(
            run_path,
            {
                "id": old_run,
                "status": "completed",
                "objective": archived_goal,
                "tasks": [{"id": old_task, "status": "done"}],
            },
        )
        core.write_yaml_file_atomic(
            task_path,
            {
                "id": old_task,
                "run_id": old_run,
                "objective": archived_goal,
                "status": "done",
            },
        )
        original = (run_path.read_bytes(), task_path.read_bytes())
        history.synchronize()
        run_path.parent.rename(project / "offline-run")
        task_path.rename(project / "offline-assignment.yaml")

        args = Namespace(project_root=project, run=old_run)
        assert core.command_run_list(args) == 0
        assert old_run + "\tcompleted" in capsys.readouterr().out
        assert core.command_run_status(args) == 0
        assert old_task in capsys.readouterr().out
        assert core.command_task_list(args) == 0
        assert old_task + "\tdone" in capsys.readouterr().out

        with pytest.raises(SystemExit, match="work_start_assignment_reserved"):
            core.command_task_create(
                Namespace(project_root=project, run=initial["run_id"], id=old_task)
            )
        with pytest.raises(SystemExit, match="work_start_run_reserved"):
            core.command_run_create(
                Namespace(
                    project_root=project,
                    id=old_run,
                    title="Replacement",
                    objective="Replacement",
                    process="declarative-smoke",
                    status="open",
                )
            )
        service = core.process_execution_service(project, str(workplace))
        created = service.start(
            objective="A 7", process_id="", security=None, scope_intent=None
        )
        assert created["action"] == "created_new"
        assert (created["run_id"], created["assignment_id"]) == (
            old_run + "-2",
            old_task + "-2",
        )
        result = service.start(
            objective=archived_goal, process_id="", security=None, scope_intent=None
        )
        assert result["reason"] == "completed_historical_work_matches_objective"
        assert [(r["run_id"], r["assignment_id"]) for r in result["historical"]] == [
            (old_run, old_task)
        ]
        with store.database.read() as sql:
            run = sql.fetch_one(
                SqlStatement("SELECT source FROM journal_runs WHERE id=?", (old_run,))
            )
            task = sql.fetch_one(
                SqlStatement(
                    "SELECT run_id,source FROM journal_assignments WHERE id=?",
                    (old_task,),
                )
            )
            assert run is not None and task is not None
            assert (
                task["run_id"] == old_run
                and (run["source"], task["source"]) == original
            )


@pytest.mark.parametrize("adapter", ["port", "yaml_subclass", "metadata"])
def test_start_uses_explicit_record_reader_for_historical_objectives(adapter):
    from unittest.mock import Mock

    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.composition import build_process_execution_service
    from processforge_core.ports import WorkRecordReadPort
    from processforge_core.work.metadata import WorkMetadataReadPass
    from processforge_core.work.records import YamlWorkRecordReader

    with fixture() as (workplace, project, _):
        run_id, task_id = "partner-run", "partner-task"
        reader = Mock(spec=WorkRecordReadPort)
        reader.runs.return_value = [
            (
                project / run_id / "run.yaml",
                {
                    "id": run_id,
                    "status": "completed",
                    "tasks": [{"id": task_id, "status": "done"}],
                },
            )
        ]
        reader.load_assignment.return_value = {
            "id": task_id,
            "run_id": run_id,
            "status": "done",
            "objective": "Import July",
        }

        class PartnerReader(YamlWorkRecordReader):
            def runs(self):
                return iter(reader.runs())

            def load_assignment(self, assignment_id):
                return reader.load_assignment(assignment_id)

        class PartnerMetadata(WorkMetadataReadPass):
            def runs(self):
                return iter(reader.runs())

            def assignment(self, assignment_id):
                return reader.load_assignment(assignment_id)

        if adapter == "metadata":
            service = build_process_execution_service(
                project, workplace, core, work_metadata=lambda: PartnerMetadata(project)
            )
        else:
            source = PartnerReader(project) if adapter == "yaml_subclass" else reader
            service = build_process_execution_service(
                project, workplace, core, records=source
            )
        result = service.start(
            objective="  IMPORT july ",
            process_id="",
            security=None,
            scope_intent=None,
        )
        assert result["reason"] == "completed_historical_work_matches_objective"
        assert [(r["run_id"], r["assignment_id"]) for r in result["historical"]] == [
            (run_id, task_id)
        ]
        reader.runs.assert_called_once_with()
        reader.load_assignment.assert_called_once_with(task_id)
        store = StartStore.open(project, workplace)
        with store.database.read() as sql:
            assert (
                sql.fetch_one(
                    SqlStatement(
                        "SELECT 1 FROM start_publications WHERE objective=?",
                        ("IMPORT july",),
                    )
                )
                is None
            )


def test_corrupt_declared_path_cannot_authorize_a_second_writer(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    store.prepare(plan("first", "src/a.php"), "")
    with store.database.transaction() as session:
        session.execute(
            SqlStatement("UPDATE start_declared_paths SET path='elsewhere'")
        )
    with pytest.raises(StartIntentError, match="work_start_paths_invalid"):
        store.prepare(plan("second", "src/a.php"), "")
    assert _audit(store, True)["active_paths"] == 1
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("second", "src/a.php"), "")


def test_reviewers_only_hold_their_reports(tmp_path):
    store = make_store(tmp_path)
    store.initialize()
    for name in ("left", "right"):
        report = f".pf/artifacts/{name}/report.md"
        reviewer = plan(name, "src/model.py", report)
        reviewer["assignment"].update(
            execution_mode={"kind": "read_only", "artifact_changes_allowed": True},
            allowed_read_files=["src/model.py"],
        )
        store.prepare(signed(reviewer), "")
        store.finish(reviewer)
    store.prepare(plan("developer", "src/model.py"), "")
    assert _audit(store, False)["active_paths"] == 3
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("other", ".pf/artifacts/left/report.md"), "")


def test_standalone_writer_keeps_its_scope_through_physical_completion():
    from argparse import Namespace

    import processforge as core
    from process_execution_smoke_support import cli, fixture

    from processforge_core.database import DatabaseError

    with fixture() as (workplace, project, initial):
        store = StartStore.open(project, workplace)
        task_id = "standalone"
        run_id = initial["run_id"]
        args = (
            "task-create",
            "--project-root",
            str(project),
            "--run",
            run_id,
            "--id",
            task_id,
            "--title",
            "standalone writer",
            "--apply",
            "--process",
            "declarative-smoke",
            "--execution-mode",
            "implementation",
            "--allowed-file",
        )
        with pytest.raises(AssertionError, match="reservation_path_invalid"):
            cli(*args, "src/./share.php")
        cli(*args, "src/share.php")
        register_worker(store, run_id, task_id)
        finish = Namespace(
            project_root=project, task=task_id, summary="finished", artifact=[]
        )
        with pytest.raises(SystemExit, match="worker_not_quiescent"):
            core.command_task_complete(finish)
        task = store.flow / "assignments" / (task_id + ".yaml")
        assert yaml.safe_load(task.read_bytes())["status"] != "done"
        service = core.process_execution_service(project, str(workplace))

        def competing():
            return service.start(
                objective="claim standalone path",
                process_id="declarative-smoke",
                security=None,
                scope_intent={
                    "schema_version": 1,
                    "assignment": {
                        "allowed_files": ["src/share.php"],
                        "allowed_read_files": ["src/share.php"],
                        "allowed_actions": ["read", "write_product"],
                        "execution_mode": {
                            "kind": "implementation",
                            "code_changes_allowed": True,
                            "artifact_changes_allowed": False,
                        },
                    },
                },
            )

        assert competing()["blocked_paths"] == ["src/share.php"]
        with store.database.transaction() as session:
            session.execute(SqlStatement("DELETE FROM execution_current"))
        core.command_task_complete(finish)
        assert competing()["write_scope_admission"] == "allowed"
        with pytest.raises(DatabaseError):
            with store.database.transaction() as session:
                session.execute(
                    SqlStatement(
                        "INSERT INTO execution_current VALUES(?,?,?,1)",
                        (store.project_id, run_id, task_id),
                    )
                )


@pytest.mark.parametrize(
    ("reservation", "competing"),
    [
        ("src/a.php", "src/a.php"),
        ("src/[!A].py", "src/a.py"),
        ("src/a.py", "src/[!A].py"),
        ("src/[!A].py", "src/İ.py"),
        ("src/İ.py", "src/[!A].py"),
    ],
)
def test_physical_admission_rechecks_standalone_paths_in_the_sql_transaction(
    reservation, competing
):
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.executions.composition import select_execution_storage
    from processforge_core.executions.model import ExecutionError
    from tests.executions.test_repository import payload

    with fixture() as (workplace, project, initial):
        service = core.process_execution_service(project, str(workplace))

        def request(objective, path):
            return service.start(
                objective=objective,
                process_id="declarative-smoke",
                security=None,
                scope_intent={
                    "schema_version": 1,
                    "assignment": {
                        "allowed_read_files": ["README.md"],
                        "allowed_actions": ["read"],
                        "execution_mode": "read_only",
                        "reservation_paths": [path],
                    },
                },
            )

        owner = request("own external resource", reservation)
        assert owner["action"] == "created_new"
        refused = request("competing resource", competing)
        assert refused["reason"] == "write_scope_overlap" and refused[
            "blocked_paths"
        ] == [competing]
        assert refused["conflicts"][0]["other_assignment"] == owner["assignment_id"]
        store = StartStore.open(project, workplace)
        route = select_execution_storage(project, workplace)
        repo = route.repository
        assert repo is not None
        generation = repo.readiness().generation
        assert generation is not None
        run_id = initial["run_id"]
        for name, path in [("conflicting", competing), ("free", "src/b.php")]:
            task = {
                "id": name,
                "run_id": run_id,
                "status": "in_progress",
                "allowed_files": [path],
            }
            (store.flow / "assignments" / (name + ".yaml")).write_text(
                yaml.safe_dump(task), encoding="utf-8"
            )
            raw = json.loads(payload(name))
            raw["run_id"] = run_id
            record = repo.allocate_attempt(
                run_id, name, json.dumps(raw), generation=generation
            )

            def reserve():
                return repo.reserve_start(
                    record.key,
                    expected_revision=record.revision,
                    generation=generation,
                    launch_token="b" * 32,
                )

            if name == "conflicting":
                with pytest.raises(ExecutionError, match="write_scope_overlap"):
                    reserve()
            else:
                assert reserve().phase == "starting"


def test_restricted_artifact_patterns_preserve_matching_paths():
    import fnmatch

    from processforge_core.work.reservation_paths import _artifact_paths

    for pattern in (
        "**",
        "*.md",
        "src/**",
        ".pf/**/report*.md",
        ".pf/artifacts/*",
        "[.]*/*.md",
        "?pf/*/report.md",
    ):
        restricted = _artifact_paths(pattern)
        for value in (
            "src/a.md",
            ".pf/artifacts/report.md",
            ".pf/artifacts/a/report7.md",
            ".pf/artifacts/foo.py",
        ):
            expected = value.startswith(".pf/artifacts/") and fnmatch.fnmatchcase(
                value, pattern
            )
            assert (
                any(fnmatch.fnmatchcase(value, item) for item in restricted) == expected
            )


def test_import_and_admission_respect_physical_standalone_writers(tmp_path):
    from processforge_core.executions.model import ExecutionError

    store = make_store(tmp_path)
    assignments = store.flow / "assignments"
    assignments.mkdir()

    def task(name, status):
        return {
            "id": name,
            "run_id": "run-" + name,
            "status": status,
            "allowed_files": ["src/a.php"],
        }

    for name, status in [("prior", "done"), ("another", "in_progress")]:
        (assignments / (name + ".yaml")).write_text(yaml.safe_dump(task(name, status)))
    register_worker(store, "run-prior", "prior")
    with (
        store.database.read() as session,
        pytest.raises(ExecutionError, match="write_scope_overlap"),
    ):
        store.admit_execution(session, "run-another", "another")
    owner = plan("managed", "src/a.php")
    folder = store.flow / "runs/run-managed"
    folder.mkdir(parents=True)
    (folder / "start-intent.json").write_text(json.dumps(owner))
    with pytest.raises(ScopeOverlap):
        store.initialize()
    assert not store.ready_stamp.exists()
    with store.database.transaction() as session:
        session.execute(SqlStatement("DELETE FROM execution_current"))
    store.initialize()
    store.finish(owner)
    register_worker_again = ("test", "run-prior", "prior")
    with store.database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_current VALUES(?,?,?,1)", register_worker_again
            )
        )
        for name in ("managed", "another"):
            with pytest.raises(ExecutionError, match="write_scope_overlap"):
                store.admit_execution(session, "run-" + name, name)
    _, overlaps = store.overlap_candidates(task("another", "in_progress"), "")
    assert any(item["other_assignment"] == "prior" for item in overlaps)


def test_report_reservations_collapse_native_keys_after_intersection(tmp_path):
    import os

    from processforge_core.work.reservation_paths import declared_paths, path_key

    metadata = {
        "allowed_files": [
            ".PF/ARTIFACTS/R.md",
            ".pf/artifacts/r.md",
            "*.MD",
            ".pf/artifacts/*.md",
        ],
        "allowed_actions": ["read", "write_artifact"],
        "execution_mode": {"kind": "read_only", "artifact_changes_allowed": True},
    }
    paths = declared_paths(tmp_path, metadata)
    assert ".pf/artifacts/r.md" in paths
    assert len({path_key(k) for k in paths}) == len(paths)
    if os.name == "nt":
        assert len(paths) == 2


def test_direct_terminal_commands_require_owned_journal_capsule_and_release():
    from argparse import Namespace

    import processforge as core
    from process_execution_smoke_support import event_types, fixture

    with fixture() as (workplace, project, _):
        service = core.process_execution_service(project, str(workplace))
        owner = service.start(
            objective="direct terminal authority",
            process_id="declarative-smoke",
            security=None,
            scope_intent={
                "schema_version": 1,
                "assignment": {
                    "allowed_read_files": ["README.md"],
                    "allowed_actions": ["read"],
                    "execution_mode": "read_only",
                    "reservation_paths": ["owned.php"],
                },
            },
        )
        assert owner["action"] == "created_new", owner
        task_id, run_id = owner["assignment_id"], owner["run_id"]
        store = StartStore.open(project, workplace)
        finish = Namespace(
            project_root=project, task=task_id, summary="done", artifact=[]
        )
        task_path = store.flow / "assignments" / (task_id + ".yaml")
        run_path = store.flow / "runs" / run_id / "run.yaml"
        assignment = yaml.safe_load(task_path.read_bytes())
        cap = project / assignment["process_execution"]["assignment_capsule"]
        original = cap.read_bytes()
        cap.write_bytes(original + b"\n")
        with pytest.raises(SystemExit, match="immutable_context_changed"):
            core.command_task_complete(finish)
        cap.write_bytes(original)
        for filename, reason in [
            ("cancellation-test.yaml", "cancellation_recovery_pending"),
            ("completion-intent.yaml", "completion_recovery_pending"),
        ]:
            journal = run_path.with_name(filename)
            journal.write_text("pending")
            with pytest.raises(SystemExit, match=reason):
                core.command_task_complete(finish)
            journal.unlink()
        assert yaml.safe_load(task_path.read_bytes())["status"] == "in_progress"
        assignment["status"] = "done"
        task_path.write_text(yaml.safe_dump(assignment), encoding="utf-8")
        run = yaml.safe_load(run_path.read_bytes())
        next(item for item in run["tasks"] if item["id"] == task_id)["status"] = "done"
        run_path.write_text(yaml.safe_dump(run), encoding="utf-8")
        with store.database.transaction() as session:
            session.execute(
                SqlStatement("UPDATE execution_state SET active_coverage='unknown'")
            )
        with pytest.raises(SystemExit, match="worker_quiescence_unknown"):
            core.command_run_complete(Namespace(project_root=project, run=run_id))
        assert yaml.safe_load(run_path.read_bytes())["status"] != "completed"
        assert "run.completed" not in event_types(project)
        run["status"] = "completed"
        run_path.write_text(yaml.safe_dump(run), encoding="utf-8")
        stamp = store.ready_stamp.read_bytes()
        store.ready_stamp.unlink()
        state = service.state(
            run_id=run_id,
            assignment_id=task_id,
            context_id=owner["context"]["id"],
            session_id="",
        )
        assert state["action"] == "work_blocked", state
        store.ready_stamp.write_bytes(stamp)
        with store.database.transaction() as session:
            session.execute(
                SqlStatement("UPDATE execution_state SET active_coverage='complete'")
            )
        core.command_run_complete(Namespace(project_root=project, run=run_id))
        assert "run.completed" in event_types(project)
        assert _audit(store, False)["active_paths"] == 0


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("directory", ["src", ".pf/artifacts"])
@pytest.mark.parametrize("basename", ["a", "İ"])
def test_native_bracket_globs_reserve_every_authorized_spelling(
    tmp_path, reverse, directory, basename
):
    store = make_store(tmp_path)
    store.initialize()
    pattern, filename = f"{directory}/[!A].py", f"{directory}/{basename}.py"
    first, second = (filename, pattern) if reverse else (pattern, filename)
    owner = plan("first", first)
    store.prepare(owner, "")
    store.finish(owner)
    with pytest.raises(ScopeOverlap):
        store.prepare(plan("second", second), "")
    store.release({**owner["assignment"], "status": "done"})
    store.prepare(plan("digits", f"{directory}/[0-3].txt"), "")
    store.prepare(plan("eight", f"{directory}/8.txt"), "")


def test_repeat_admission_observes_physical_writers_and_native_failures():
    import processforge as core
    from process_execution_smoke_support import fixture

    with fixture() as (workplace, project, initial):
        service = core.process_execution_service(project, str(workplace))
        store = StartStore.open(project, workplace)

        def start():
            return service.start(
                objective="repeat reservation",
                process_id="declarative-smoke",
                security=None,
                scope_intent={
                    "schema_version": 1,
                    "assignment": {
                        "reservation_paths": ["src/a.php"],
                        "allowed_actions": ["read"],
                        "allowed_read_files": ["README.md"],
                        "execution_mode": "read_only",
                    },
                },
            )

        owner = start()
        assert owner["write_scope_admission"] == "allowed"
        assert start()["write_scope_admission"] == "allowed"
        other = {
            "id": "legacy",
            "run_id": initial["run_id"],
            "status": "done",
            "allowed_files": ["src/a.php"],
        }
        (store.flow / "assignments/legacy.yaml").write_text(yaml.safe_dump(other))
        register_worker(store, other["run_id"], other["id"])
        rejected = start()
        assert (
            rejected["blocked_paths"] == ["src/a.php"]
            and rejected["conflicts"][0]["other_assignment"] == "legacy"
        )
        with store.database.transaction() as session:
            session.execute(SqlStatement("DELETE FROM execution_current"))
            session.execute(
                SqlStatement("UPDATE execution_state SET active_coverage='unknown'")
            )
        for args in [
            [
                "task-create",
                "--run",
                initial["run_id"],
                "--id",
                "future",
                "--title",
                "future",
                "--process",
                "declarative-smoke",
                "--execution-mode",
                "implementation",
                "--allowed-file",
                "src/free.php",
                "--apply",
            ],
            ["task-start", "--task", "legacy"],
        ]:
            result = core.native_action_result([*args, "--project-root", str(project)])
            assert (
                result.exit_code == 1 and "worker_quiescence_unknown" in result.output
            ), result
        assert not (store.flow / "assignments/future.yaml").exists()
        assert (
            yaml.safe_load((store.flow / "assignments/legacy.yaml").read_bytes())
            == other
        )


def test_work_complete_checks_all_required_workers_and_selectors(monkeypatch):
    import processforge as core
    from process_execution_smoke_support import (
        cli,
        event_types,
        fixture,
        stage_evidence,
    )

    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, initial):
        service = core.process_execution_service(project, str(workplace))
        assert isinstance(service, ProcessExecutionService)
        store = StartStore.open(project, workplace)
        run_id, task_id = initial["run_id"], initial["assignment_id"]
        selected = dict(run_id=run_id, assignment_id=task_id)
        for artifact, gate in [("brief", "prepare-ready"), ("change", "build-ready")]:
            assert (
                service.transition(
                    **selected,
                    outcome="completed",
                    evidence=stage_evidence(artifact, gate),
                )["action"]
                == "stage_transitioned"
            )
        sibling = "required-sibling"
        cli(
            "task-create",
            "--project-root",
            str(project),
            "--run",
            run_id,
            "--id",
            sibling,
            "--title",
            sibling,
            "--process",
            "declarative-smoke",
            "--apply",
        )
        # A previous release could record 'done' while its worker was still current.
        task_path = store.flow / "assignments" / (sibling + ".yaml")
        task = yaml.safe_load(task_path.read_bytes())
        task["status"] = "done"
        task_path.write_text(yaml.safe_dump(task))
        run_path = store.flow / "runs" / run_id / "run.yaml"
        run = yaml.safe_load(run_path.read_bytes())
        next(t for t in run["tasks"] if t["id"] == sibling).update(
            status="done", blocking=True
        )
        run_path.write_text(yaml.safe_dump(run))
        register_worker(store, run_id, sibling)
        finish = dict(**selected, evidence=stage_evidence("report", "verify-ready"))
        assert service.complete(**finish)["reason"] == "worker_not_quiescent"
        assert yaml.safe_load(run_path.read_bytes())["status"] != "completed"
        with store.database.transaction() as session:
            assert (
                session.fetch_one(
                    SqlStatement(
                        "SELECT 1 FROM start_terminal_fences WHERE run_id=?", (run_id,)
                    )
                )
                is None
            )
            session.execute(SqlStatement("DELETE FROM execution_current"))

        fence = StartStore.begin_terminal

        def interrupt_after_fences(self, members):
            fence(self, members)
            raise StartIntentError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(StartStore, "begin_terminal", interrupt_after_fences)
            assert service.complete(**finish)["reason"] == "interrupted"
        assert yaml.safe_load(run_path.read_bytes())["status"] != "completed"
        for identifier in (task_id, sibling):
            assert (
                service.state(run_id=run_id, assignment_id=identifier)["action"]
                == "work_blocked"
            )

        def interrupt_release(self, assignment):
            raise StartIntentError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(StartStore, "release", interrupt_release)
            assert service.complete(**finish)["reason"] == "interrupted"
        for identifier in (task_id, sibling):
            state = service.state(run_id=run_id, assignment_id=identifier)
            assert (
                state["action"] == "work_blocked"
                and state["context"]["validation"]["reason"]
                == "work_terminal_release_pending"
            ), state
        assert "run.completed" not in event_types(project)
        assert service.complete(**finish)["action"] == "run_completed"
        for identifier in (task_id, sibling):
            assert (
                service.state(run_id=run_id, assignment_id=identifier)["action"]
                == "run_completed"
            )
        assert event_types(project).count("run.completed") == 1
