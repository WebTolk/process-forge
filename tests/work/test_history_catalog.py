"""Lossless Work upgrade and indexed selection with direct and interrupted writers."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from test_start_store import make_store

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.database import SqlStatement
from processforge_core.work.history_catalog import HistorySnapshot, WorkHistoryCatalog
from processforge_core.work.start_intent import StartIntentError


def legacy_history(project: Path):
    store = make_store(project)
    flow = store.flow
    tasks = flow / "assignments"
    tasks.mkdir()
    folder = flow / "runs" / "old"
    folder.mkdir(parents=True)
    members = [
        {"id": name, "status": "done"} for name in ("own", "inherit", "unrelated")
    ]
    run = {
        "id": "old",
        "status": "completed",
        "objective": " fallback  GOAL ",
        "tasks": members,
    }
    (folder / "run.yaml").write_bytes(yaml.safe_dump(run).encode())
    for name, goal in (("own", "Éditée"), ("inherit", ""), ("unrelated", "other")):
        document = {
            "id": name,
            "run_id": "old",
            "status": "done",
            "objective": goal,
            "stage": "delivery",
            "evidence": {"custom": [1, 2, "retained"]},
        }
        (tasks / (name + ".yaml")).write_bytes(
            b"# Original comments and exact line endings\r\n"
            + yaml.safe_dump(document, allow_unicode=True).encode()
        )
    detached = {
        "id": "standalone",
        "status": "in_progress",
        "allowed_files": ["src/b.php"],
    }
    (tasks / "standalone.yaml").write_bytes(yaml.safe_dump(detached).encode())
    store.initialize()
    return store, WorkHistoryCatalog(store.database, flow)


def test_archive_keeps_originals_and_reads_only_matching_members(tmp_path):
    store, catalog = legacy_history(tmp_path)
    path = store.flow / "assignments" / "own.yaml"
    expected = path.read_bytes()
    catalog.synchronize()
    with store.database.read() as sql:
        row = sql.fetch_one(
            SqlStatement("SELECT source FROM journal_assignments WHERE id='own'")
        )
        assert row is not None and row["source"] == expected
        [(source, task)] = catalog.standalone_assignments(sql, ("in_progress",))
        assert source == store.flow / "assignments/standalone.yaml" and task[
            "allowed_files"
        ] == ["src/b.php"]
    assert path.read_bytes() == expected
    # After upgrade an archived Work remains queryable with its exact source offline.
    path.rename(path.with_suffix(".offline"))
    for goal, target in [
        (" éditée  ", "own"),
        ("Fallback goal", "inherit"),
        ("other", "unrelated"),
    ]:
        with catalog.snapshot(goal) as snapshot:
            [(source, run)] = list(snapshot.runs())
            assert source == store.flow / "runs/old/run.yaml"
            [member] = snapshot.members("old", run)
            assert member["id"] == target
            assert snapshot.load_assignment(target)["evidence"]["custom"] == [
                1,
                2,
                "retained",
            ]
    with catalog.snapshot("not present") as snapshot:
        assert list(snapshot.runs()) == []


@pytest.mark.parametrize("rescan", [False, True])
def test_closed_run_retires_unlisted_owners_by_assignment_run_id(tmp_path, rescan):
    store, catalog = legacy_history(tmp_path)
    run_path = store.flow / "runs/old/run.yaml"
    run = yaml.safe_load(run_path.read_bytes())
    owners = ["own", "inherit"]
    tasks = []
    for name in owners:
        path = store.flow / f"assignments/{name}.yaml"
        task = {**yaml.safe_load(path.read_bytes()), "status": "in_progress"}
        write_yaml_file(path, task)
        tasks.append(task)
    write_yaml_file(run_path, {**run, "tasks": []})
    active = {
        **run,
        "status": "in_progress",
        "tasks": [{"id": name, "status": "in_progress"} for name in owners],
    }
    catalog.synchronize(rescan=rescan)
    write_yaml_file(run_path, active)
    catalog.synchronize(rescan=rescan)
    for task in tasks:
        assert (
            store.pending_reason(
                run_path, task, required=False, active=True, executing=True
            )
            == "work_write_scope_released"
        )
    store.resume_standalone(tasks[0])
    assert (
        store.pending_reason(
            run_path, tasks[0], required=False, active=True, executing=True
        )
        == ""
    )
    assert (
        store.pending_reason(
            run_path, tasks[1], required=False, active=True, executing=True
        )
        == "work_write_scope_released"
    )


@pytest.mark.parametrize("previously_active", [False, True])
@pytest.mark.parametrize(
    "restored", ["closed-member", "closed-run", "missing-member", "changed-assignment"]
)
def test_readmission_confirms_current_run_and_assignment_before_releasing(
    tmp_path, restored, previously_active
):
    from processforge_core.executions.model import ExecutionError

    store, catalog = legacy_history(tmp_path)
    run_path = store.flow / "runs/old/run.yaml"
    task_path = store.flow / "assignments/own.yaml"
    run = yaml.safe_load(run_path.read_bytes())
    run["status"] = "in_progress"
    write_yaml_file(run_path, run)
    catalog.synchronize()
    task = yaml.safe_load(task_path.read_bytes())
    task["status"] = "in_progress"
    run["tasks"][0]["status"] = "in_progress"
    write_yaml_file(task_path, task)
    write_yaml_file(run_path, run)
    if previously_active:
        store.resume_standalone(task)
        with store.database.read() as sql:
            store.admit_allocation(sql, "old", "own")

    if restored == "changed-assignment":
        write_yaml_file(task_path, {**task, "allowed_files": ["other-output.md"]})
    elif restored == "closed-run":
        write_yaml_file(run_path, {**run, "status": "completed"})
    else:
        members = run["tasks"][1:]
        if restored == "closed-member":
            members = [{**run["tasks"][0], "status": "done"}, *members]
        write_yaml_file(run_path, {**run, "tasks": members})
    with pytest.raises(StartIntentError, match="work_write_scope_released"):
        store.resume_standalone(task)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == "work_write_scope_released"
    )
    with store.database.read() as sql:
        row = sql.fetch_one(
            SqlStatement("SELECT source FROM journal_runs WHERE id='old'")
        )
        assert row is not None
        member = yaml.safe_load(row["source"])["tasks"][0]
        assert member["status"] == ("in_progress" if previously_active else "done")

    write_yaml_file(task_path, task)
    write_yaml_file(run_path, run)
    with (
        store.database.read() as sql,
        pytest.raises(ExecutionError, match="work_write_scope_released"),
    ):
        store.admit_allocation(sql, "old", "own")
    store.resume_standalone(task)
    catalog.synchronize(rescan=True)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == ""
    )


@pytest.mark.parametrize("rescan", [False, True], ids=["pending-files", "full-import"])
def test_terminal_member_survives_late_assignment_restore(tmp_path, rescan):
    store, catalog = legacy_history(tmp_path)
    assignment = store.flow / "assignments/own.yaml"
    task = yaml.safe_load(assignment.read_bytes())
    assignment.rename(assignment.with_suffix(".offline"))
    run_path = store.flow / "runs/old/run.yaml"
    run = yaml.safe_load(run_path.read_bytes())
    run["status"] = "in_progress"
    run["tasks"][1]["status"] = "in_progress"
    write_yaml_file(run_path, run)
    catalog.synchronize()

    fence = SqlStatement(
        "SELECT capsule_checksum,handoff FROM start_terminal_fences WHERE run_id='old' AND assignment_id='own'"
    )
    with store.database.read() as sql:
        row = sql.fetch_one(fence)
        assert row is not None and (row["capsule_checksum"], row["handoff"]) == ("", 0)

    run["tasks"][0]["status"] = "in_progress"
    write_yaml_file(run_path, run)
    catalog.synchronize(rescan=rescan)
    with store.database.read() as sql:
        row = sql.fetch_one(fence)
        assert row is not None and (row["capsule_checksum"], row["handoff"]) == ("", 0)
    checksum = "sha256:" + "1" * 64
    task.update(
        status="in_progress",
        process_execution={"assignment_capsule_checksum": checksum},
    )
    write_yaml_file(assignment, task)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == "work_write_scope_released"
    )
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True, reopening=True
        )
        == ""
    )
    catalog.synchronize(rescan=rescan)
    with store.database.read() as sql:
        row = sql.fetch_one(fence)
        assert row is not None and (row["capsule_checksum"], row["handoff"]) == (
            checksum,
            0,
        )
        assert (
            dict(catalog.standalone_assignments(sql, ("in_progress",)))[assignment]
            == task
        )
    store.resume_standalone(task)
    catalog.synchronize(rescan=True)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == ""
    )


def test_offline_cached_assignment_retains_new_run_member_completion(tmp_path):
    store, catalog = legacy_history(tmp_path)
    assignment = store.flow / "assignments/own.yaml"
    task = yaml.safe_load(assignment.read_bytes())
    task["status"] = "in_progress"
    write_yaml_file(assignment, task)
    run_path = store.flow / "runs/old/run.yaml"
    run = yaml.safe_load(run_path.read_bytes())
    run["status"] = run["tasks"][0]["status"] = "in_progress"
    write_yaml_file(run_path, run)
    catalog.synchronize()
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == ""
    )

    offline = assignment.with_suffix(".offline")
    assignment.rename(offline)
    run["tasks"][0]["status"] = "done"
    write_yaml_file(run_path, run)
    catalog.synchronize()
    offline.rename(assignment)
    run["tasks"][0]["status"] = "in_progress"
    write_yaml_file(run_path, run)
    catalog.synchronize(rescan=True)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == "work_write_scope_released"
    )
    store.resume_standalone(task)
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == ""
    )


def test_import_recovers_terminal_member_after_partial_legacy_start(tmp_path):
    import json

    from processforge_core.executions.composition import _ProjectExecutionRepository
    from processforge_core.executions.model import ExecutionError
    from tests.executions.test_repository import payload

    store, catalog = legacy_history(tmp_path)
    assignment = store.flow / "assignments/own.yaml"
    task = yaml.safe_load(assignment.read_bytes())
    task["status"] = "in_progress"
    write_yaml_file(assignment, task)
    run = store.flow / "runs/old/run.yaml"
    document = yaml.safe_load(run.read_bytes())
    document["status"] = "in_progress"
    write_yaml_file(run, document)

    catalog.synchronize()
    assert (
        store.pending_reason(run, task, required=False, active=True, executing=True)
        == "work_write_scope_released"
    )
    repo = _ProjectExecutionRepository(
        store.database, store.project_id, tmp_path, store.flow
    )
    planned = json.loads(payload("own"))
    planned["run_id"] = "old"
    with pytest.raises(ExecutionError, match="work_write_scope_released"):
        repo.allocate_attempt(
            "old", "own", json.dumps(planned), generation=repo.readiness().generation
        )
    assert repo.load_latest("old", "own") is None
    with store.database.read() as sql:
        # A cold archive has no prior bytes proving who published this active file.
        assert (
            dict(catalog.standalone_assignments(sql, ("in_progress",)))[assignment]
            == task
        )

    # A distinct external publication is still a live owner after the upgrade.
    external = {**task, "allowed_files": ["src/external.py"]}
    write_yaml_file(assignment, external)
    catalog.synchronize(mode="admission")
    with store.database.read() as sql:
        assert (
            dict(catalog.standalone_assignments(sql, ("in_progress",)))[assignment]
            == external
        )


def test_first_import_preserves_paths_declared_by_an_external_assignment(tmp_path):
    store, catalog = legacy_history(tmp_path)
    path = store.flow / "assignments/own.yaml"
    run_path = store.flow / "runs/old/run.yaml"
    run = yaml.safe_load(run_path.read_bytes())
    write_yaml_file(run_path, {**run, "status": "in_progress"})
    external = {
        **yaml.safe_load(path.read_bytes()),
        "status": "open",
        "allowed_files": ["src/external.py"],
    }
    write_yaml_file(path, external)

    catalog.synchronize(mode="admission")
    with store.database.read() as sql:
        owners = dict(catalog.standalone_assignments(sql, ("open", "in_progress")))
    assert owners[path] == external


def test_public_context_shares_migrated_history_with_current_work(monkeypatch):
    from types import SimpleNamespace

    import processforge as core
    from pf_runtime import host, mcp_server
    from process_execution_smoke_support import fixture

    from processforge_core.work.start_store import StartStore

    with fixture() as (workplace, project, started):
        store = StartStore.open(project, workplace)
        archive = WorkHistoryCatalog(store.database, store.flow)
        run = store.flow / "runs" / "archived" / "run.yaml"
        assignment = store.flow / "assignments" / "archived.yaml"
        run.parent.mkdir()
        write_yaml_file(
            run,
            {"id": "archived", "status": "completed", "tasks": [{"id": "archived"}]},
        )
        write_yaml_file(
            assignment, {"id": "archived", "run_id": "archived", "status": "done"}
        )
        archive.synchronize(rescan=True)

        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            assert path not in (run, assignment), f"Archived YAML reopened: {path.name}"
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", guarded_open)
        for offline in (False, True):
            if offline:
                for path in (run, assignment):
                    path.rename(path.with_suffix(".offline"))
            result = mcp_server.tool_result(
                "pf.context",
                {"project_root": str(project)},
                workplace,
                "",
                SimpleNamespace(host=host, core=core),
            )
            [active] = result["work"]["active_work"]
            current = result["work"]["current"]
            assert active["run_id"] == current["run"]["id"] == started["run_id"]
            assert (
                active["assignment_id"]
                == current["assignment"]["id"]
                == started["assignment_id"]
            )
            assert current["action"] == "work_incomplete"
            assert current["stage"]["id"] == "prepare"


def test_corrupt_migration_rolls_back_whole_archive_and_retries(tmp_path):
    store, catalog = legacy_history(tmp_path)
    bad = store.flow / "assignments/unrelated.yaml"
    raw = bad.read_bytes()
    bad.write_bytes(b"id: [unterminated")
    with pytest.raises(StartIntentError, match="work_history_source_invalid"):
        catalog.synchronize()
    with store.database.read() as sql:
        for table in (
            "journal_history_state",
            "journal_runs",
            "journal_members",
            "journal_assignments",
        ):
            count = sql.fetch_one(SqlStatement("SELECT count(*) FROM " + table))
            assert count is not None and count[0] == 0
    assert not (catalog.root / "ready").exists()
    bad.write_bytes(raw)
    catalog.synchronize()
    catalog.synchronize()
    with catalog.snapshot() as snapshot:
        assert snapshot.load_assignment("unrelated")["objective"] == "other"


def test_recovery_keeps_dirty_sources_and_read_after_write(tmp_path, monkeypatch):
    store, catalog = legacy_history(tmp_path)
    catalog.synchronize()
    path = store.flow / "assignments/own.yaml"
    before = yaml.safe_load(path.read_bytes())
    changed = {**before, "objective": "updated goal", "stage": "review"}
    write_yaml_file(path, changed)
    with catalog.snapshot("updated goal") as current:
        [(_, run)] = list(current.runs())
        assert current.load_assignment("own") == changed
        assert current.members("old", run)[0]["id"] == "own"
    original = WorkHistoryCatalog._archive

    def interrupt(self, sql, kind, source):
        original(self, sql, kind, source)
        raise RuntimeError("interrupted before commit")

    with monkeypatch.context() as patch:
        patch.setattr(WorkHistoryCatalog, "_archive", interrupt)
        with pytest.raises(RuntimeError, match="before commit"):
            catalog.synchronize()
    assert (catalog.root / "assignment/own").is_file()
    with store.database.read() as sql:
        assert HistorySnapshot(sql, store.flow, None).load_assignment("own") == before
    catalog.synchronize()
    assert not (catalog.root / "assignment/own").exists()
    with catalog.snapshot() as snapshot:
        assert snapshot.load_assignment("own") == changed


def test_catalog_readers_see_pending_writes_and_offline_terminal_documents(
    tmp_path, monkeypatch
):
    from processforge_core.work.records import CurrentWorkService, YamlWorkRecordReader
    from processforge_core.work.start_store import StartStore

    store, catalog = legacy_history(tmp_path)
    catalog.synchronize()
    monkeypatch.setattr(StartStore, "open", classmethod(lambda cls, *args: store))
    project = CurrentWorkService(tmp_path)
    reader = YamlWorkRecordReader(tmp_path)
    task_path = store.flow / "assignments/own.yaml"
    task = yaml.safe_load(task_path.read_bytes())
    write_yaml_file(
        task_path,
        {**task, "objective": "rename before another start", "stage": "accepted"},
    )
    [record] = project.find_by_objective("RENAME before another start")["historical"]
    assert record["assignment_id"] == "own" and record["stage"] == "accepted"
    catalog.synchronize()
    (store.flow / "runs/old/run.yaml").rename(tmp_path / "offline-run")
    task_path.rename(tmp_path / "offline-task")
    assert reader.load_run("old")["status"] == "completed"
    assert reader.load_assignment("own")["stage"] == "accepted"
    (store.flow / "assignments/standalone.yaml").rename(tmp_path / "offline-active")
    assert reader.load_assignment("standalone") == {}

    # An explicitly supplied document source controls even an empty result.
    from dataclasses import replace
    from unittest.mock import Mock

    from processforge_core.composition import build_current_work_service
    from processforge_core.documents.reader import YamlDocumentReader

    default_documents = build_current_work_service(tmp_path).documents
    for explicit in (default_documents, replace(default_documents)):
        assert explicit.load(task_path) == {}
        assert list(YamlWorkRecordReader(tmp_path, explicit).runs()) == []
        assert YamlWorkRecordReader(tmp_path, explicit).load_assignment("own") == {}
        assert build_current_work_service(tmp_path, documents=explicit).items() == []

    documents = Mock(spec=YamlDocumentReader)
    documents.load.return_value = {}
    external = YamlWorkRecordReader(tmp_path, documents)
    assert list(external.runs()) == []
    assert external.load_assignment("own") == {}
    documents.load.assert_called_once_with(task_path)
    assert CurrentWorkService(tmp_path, documents).items() == []


@pytest.mark.parametrize(
    "relative",
    ["runs", "runs/old", "assignments", "runs/.work-start-storage/history/assignment"],
)
def test_failed_directory_enumeration_never_commits_partial_history(
    tmp_path, monkeypatch, relative
):
    import os

    store, catalog = legacy_history(tmp_path)
    denied = store.flow / relative
    denied.mkdir(parents=True, exist_ok=True)
    original = os.scandir

    def restrict(directory):
        if directory == denied:
            raise PermissionError("test ACL")
        return original(directory)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", restrict)
        with pytest.raises(StartIntentError, match="work_history_source_unavailable"):
            catalog.synchronize()
    assert not (catalog.root / "ready").exists()
    with store.database.read() as sql:
        for table in (
            "journal_history_state",
            "journal_runs",
            "journal_assignments",
            "journal_members",
            "journal_assignment_files",
        ):
            count = sql.fetch_one(SqlStatement("SELECT count(*) FROM " + table))
            assert count is not None and count[0] == 0
    catalog.synchronize()
    assert catalog.status() == {
        "status": "ready",
        "runs": 1,
        "assignments": 4,
        "members": 3,
        "pending_documents": 0,
    }


def test_external_standalone_publications_release_and_reacquire_scope(
    tmp_path, monkeypatch
):
    store, catalog = legacy_history(tmp_path)
    catalog.synchronize()
    path = store.flow / "assignments/external.yaml"
    staged = path.with_suffix(".tmp")
    active = {
        "id": "external",
        "status": "in_progress",
        "objective": "first",
        "allowed_files": ["src/a.php"],
    }
    staged.write_text(yaml.safe_dump(active), encoding="utf-8")
    staged.replace(path)
    original = Path.read_bytes
    opened = []

    def observe(source):
        if source.suffix == ".yaml":
            opened.append(source)
        return original(source)

    monkeypatch.setattr(Path, "read_bytes", observe)

    def verify(expected, *, unchanged=False):
        catalog.synchronize()
        with store.database.read() as sql:
            selected = dict(catalog.standalone_assignments(sql, ("in_progress",)))
            assert selected.get(path) == expected
        assert set(opened) == (set() if unchanged else {path})
        opened.clear()

    verify(active)
    # A legacy writer overwrites an already-known live source without changing the directory.
    updated = {
        **active,
        "objective": "edited",
        "allowed_files": ["src/new.php"],
        "ownership": {"owner_id": "partner"},
    }
    path.write_text(yaml.safe_dump(updated), encoding="utf-8")
    verify(updated)
    done = {**updated, "status": "done"}
    staged.write_text(yaml.safe_dump(done), encoding="utf-8")
    staged.replace(path)
    verify(None)
    verify(None, unchanged=True)
    write_yaml_file(path, active)
    verify(active)
    write_yaml_file(path, done)
    verify(None)
    staged.write_text(yaml.safe_dump(updated), encoding="utf-8")
    staged.replace(path)
    verify(updated)
    with catalog.snapshot() as snapshot:
        assert snapshot.load_assignment("external") == updated


def test_rebinding_or_corrupting_archived_assignment_preserves_accepted_bytes(tmp_path):
    store, catalog = legacy_history(tmp_path)
    catalog.synchronize()
    path = store.flow / "assignments/own.yaml"
    raw = path.read_bytes()
    task = yaml.safe_load(raw)
    for replacement, reason in [
        (
            yaml.safe_dump({**task, "run_id": "another-run"}).encode(),
            "work_history_identity_mismatch",
        ),
        (b"id: [broken", "work_history_source_invalid"),
    ]:
        staged = path.with_suffix(".new")
        staged.write_bytes(replacement)
        staged.replace(path)
        with pytest.raises(StartIntentError, match=reason):
            catalog.synchronize()
        with store.database.read() as sql:
            row = sql.fetch_one(
                SqlStatement(
                    "SELECT source,run_id FROM journal_assignments WHERE id='own'"
                )
            )
            assert row["source"] == raw and row["run_id"] == "old"
        assert path.read_bytes() == replacement
    path.write_bytes(raw)
    catalog.synchronize()
    with catalog.snapshot("Éditée") as snapshot:
        [(_, run)] = snapshot.runs()
        assert snapshot.members("old", run)[0]["id"] == "own"


def test_concurrent_directory_change_rolls_back_observation(tmp_path, monkeypatch):
    from processforge_core.work import history_catalog

    store, catalog = legacy_history(tmp_path)
    catalog.synchronize()
    stamp = catalog.root / "assignments.stamp"
    previous = stamp.read_bytes()
    a = store.flow / "assignments/standalone.yaml"
    saved = yaml.safe_load(a.read_bytes())
    write_yaml_file(a, {**saved, "stage": "changed"})
    b = a.with_name("new-partner.yaml")
    inspect = history_catalog.changed_files

    def change_after_scan(directory, known):
        result = inspect(directory, known)
        b.write_text("id: new-partner\nstatus: in_progress\n", encoding="utf-8")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(history_catalog, "changed_files", change_after_scan)
        with pytest.raises(StartIntentError, match="work_history_source_changed"):
            catalog.synchronize()
    assert stamp.read_bytes() == previous
    assert (catalog.root / "assignment/standalone").is_file()
    with store.database.read() as sql:
        assert (
            HistorySnapshot(sql, store.flow, None).load_assignment("standalone")
            == saved
        )
    catalog.synchronize()
    with catalog.snapshot() as snapshot:
        assert snapshot.load_assignment("new-partner")["status"] == "in_progress"
        assert snapshot.load_assignment("standalone")["stage"] == "changed"


def test_first_external_owner_blocks_physical_start_before_work_initialization(
    tmp_path,
):
    from processforge_core.executions.model import ExecutionError

    store = make_store(tmp_path)
    assignments = store.flow / "assignments"
    assignments.mkdir()
    for name in ("contender", "first-external-owner"):
        (assignments / (name + ".yaml")).write_text(
            yaml.safe_dump(
                {
                    "id": name,
                    "run_id": "run-" + name,
                    "status": "in_progress",
                    "allowed_files": ["src/a.php"],
                }
            ),
            encoding="utf-8",
        )
    with (
        store.database.transaction() as sql,
        pytest.raises(ExecutionError, match="write_scope_overlap"),
    ):
        store.admit_execution(sql, "run-contender", "contender")


def test_archived_assignment_without_explicit_owner_keeps_legacy_membership(tmp_path):
    store, catalog = legacy_history(tmp_path)
    path = store.flow / "assignments/own.yaml"
    task = yaml.safe_load(path.read_bytes())
    del task["run_id"]
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    catalog.synchronize()
    write_yaml_file(path, {**task, "run_id": "unexpected"})
    with pytest.raises(StartIntentError, match="work_history_identity_mismatch"):
        catalog.synchronize()
    write_yaml_file(path, {**task, "run_id": "old"})
    catalog.synchronize()
    with catalog.snapshot("éditée") as snapshot:
        [(_, run)] = snapshot.runs()
        assert snapshot.members("old", run)[0]["id"] == "own"
        assert snapshot.load_assignment("own")["run_id"] == "old"


def test_public_start_tracks_standalone_completion_and_reopening_during_core_write(
    monkeypatch,
):
    import os

    import processforge as core
    from process_execution_smoke_support import fixture

    with fixture() as (workplace, project, _):
        service = core.process_execution_service(project, str(workplace))
        from processforge_core.work import history_catalog, history_changes
        from processforge_core.work.start_store import StartStore

        store = StartStore.open(project, workplace)
        observed = (
            history_changes.history_root(store.flow) / "assignments.stamp"
        ).read_text(encoding="ascii")
        monkeypatch.setattr(history_changes, "assignment_stamp", lambda flow: observed)
        monkeypatch.setattr(history_catalog, "assignment_stamp", lambda flow: observed)
        source = project / ".pf/assignments/external-task.yaml"
        staged = source.with_suffix(".pending")
        task = {
            "id": "external-task",
            "status": "in_progress",
            "objective": "External task",
            "execution_mode": {"kind": "implementation", "code_changes_allowed": True},
            "allowed_actions": ["read", "write_product"],
            "allowed_files": ["src/finalized.php"],
        }

        def publish(status):
            staged.write_text(
                yaml.safe_dump({**task, "status": status}), encoding="utf-8"
            )
            staged.replace(source)

        def compete(objective="claim external path", paths=("src/finalized.php",)):
            return service.start(
                objective=objective,
                process_id="",
                security=None,
                scope_intent={
                    "schema_version": 1,
                    "assignment": {
                        "execution_mode": "read_only",
                        "allowed_actions": ["read"],
                        "allowed_read_files": ["README.md"],
                        "reservation_paths": list(paths),
                    },
                },
            )

        publish("in_progress")
        blocked = compete()
        assert blocked.get("reason") == "write_scope_overlap", blocked
        assert blocked["blocked_paths"] == ["src/finalized.php"]
        assert any(
            row["other_assignment"] == "external-task" for row in blocked["conflicts"]
        )
        publish("done")
        admitted = compete()
        assert (
            admitted["action"] == "created_new"
            and admitted["write_scope_admission"] == "allowed"
        ), admitted

        # Reopen an archived owner without any concurrent Core publication.
        publish("in_progress")
        import json

        from processforge_core.executions.composition import select_execution_storage
        from processforge_core.executions.model import ExecutionError
        from tests.executions.test_repository import payload

        repo = select_execution_storage(project, workplace).repository
        assert repo is not None
        generation = repo.readiness().generation
        raw = json.loads(payload(admitted["assignment_id"]))
        raw["run_id"] = admitted["run_id"]
        record = repo.allocate_attempt(
            admitted["run_id"],
            admitted["assignment_id"],
            json.dumps(raw),
            generation=generation,
        )
        with pytest.raises(ExecutionError, match="write_scope_overlap"):
            repo.reserve_start(
                record.key,
                expected_revision=record.revision,
                generation=generation,
                launch_token="c" * 32,
            )
        with store.database.read() as sql:
            count = sql.fetch_one(
                SqlStatement("SELECT count(*) FROM execution_current")
            )
            assert count is not None and count[0] == 0
        repeated = compete()
        assert repeated.get("reason") == "write_scope_overlap", repeated
        publish("done")
        assert compete()["action"] == "continue_existing"

        # The external writer commits B after Core has marked A dirty and before
        # Core publishes A. Both writes finish before the next admission.
        core_task = source.parent / (admitted["assignment_id"] + ".yaml")
        original_replace = os.replace
        reopened, free = "src/a.php", "src/c.php"

        def interleave(src, dst, *args, **kwargs):
            if Path(dst) == core_task:
                task["allowed_files"] = [reopened]
                publish("in_progress")
            return original_replace(src, dst, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", interleave)
            write_yaml_file(
                core_task, {**yaml.safe_load(core_task.read_bytes()), "note": "updated"}
            )
        reopened_result = compete("claim reopened path", (reopened, free))
        assert reopened_result.get("reason") == "write_scope_overlap", reopened_result
        assert reopened_result["blocked_paths"] == [reopened]
        assert any(
            row["other_assignment"] == "external-task"
            for row in reopened_result["conflicts"]
        )
        independent = compete("claim free path", (free,))
        assert (
            independent["action"] == "created_new"
            and independent["write_scope_admission"] == "allowed"
        ), independent
