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
            assert sql.fetch_one(SqlStatement("SELECT count(*) FROM " + table))[0] == 0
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
