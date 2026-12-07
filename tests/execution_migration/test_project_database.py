"""Cut over a populated, identity-bound project with a real interrupted import."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from processforge_core.composition import build_storage_migration_host
from processforge_core.maintenance import fresh_project as fresh
from processforge_core.maintenance import project_database as migration
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.journals import JournalMaintenanceService
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.raw_hook_journal import RawHookJournal

from .test_fresh_project_domains import host_for, initialize, provider, target_for
from .test_fresh_project_domains import project as project


def store_host(project, *, confirmed=False):
    return build_storage_migration_host(
        project_root=project,
        workplace_root=None,
        device_config_path=project.parent / "device.yaml",
        configuration=provider(),
        offline_confirmed=confirmed,
    )


def released_project(project, *, raw=True):
    receipt = fresh._receipt(project)
    receipt["schema_version"] = 1
    (project / ".pf" / fresh.RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")
    initialize(project)
    host = host_for(project)
    events = target_for(host, "events")
    with closing(sqlite3.connect(events.target)) as sql, sql:
        for i in range(260):
            event = {
                "event_id": str(i),
                "event_type": "worker.check",
                "data": {"verification_fingerprint": str(i)},
            }
            ProcessEventJournal._append(
                sql, event, lambda e: e["event_id"], True, queue_dispatch=i == 259
            )
        sql.execute("UPDATE sqlite_sequence SET seq=400 WHERE name='admissions'")
    if raw:
        hook = target_for(host, "raw")
        with fresh.identity_access(host, hook):
            pass
        with closing(sqlite3.connect(hook.target)) as sql, sql:
            sql.row_factory = sqlite3.Row
            for i, retain in enumerate((True, False)):
                record = {
                    "raw_event_id": str(i),
                    "raw_payload_hash": str(i),
                    "provider": "codex",
                    "adapter": "fixture",
                    "received_at": "2026-01-01T00:00:00Z",
                    "payload": "body-" + str(i),
                }
                RawHookJournal._accept(sql, hook.target, record, retain_raw=retain)
                if retain:
                    RawHookJournal._accept(
                        sql,
                        hook.target,
                        {**record, "raw_payload_hash": "different"},
                        retain_raw=True,
                    )
    return store_host(project, confirmed=True)


def test_resume_preserves_history_pending_dispatch_and_receipt_locations(project):
    host = released_project(project)
    event_path = target_for(host, "events").target
    raw_path = target_for(host, "raw").target
    events, raw = (
        ProcessEventJournal(storage_host=host),
        RawHookJournal(storage_host=host),
    )
    assert migration.consolidate(host, "inspect")["state"] == "migration_required"
    with pytest.raises(MaintenanceError, match="storage_offline_confirmation_required"):
        migration.consolidate(store_host(project), "apply")
    original = migration._records
    interrupted = False

    def incomplete(con, table, after=None):
        nonlocal interrupted
        cursor = original(con, table, after)
        if (
            table != "admissions"
            or interrupted
            or not con.execute("PRAGMA database_list")
            .fetchone()[2]
            .endswith("database.sqlite3")
        ):
            return cursor

        class InterruptedCursor:
            def __init__(self):
                self.read = False

            def fetchmany(self, size):
                nonlocal interrupted
                if self.read:
                    interrupted = True
                    raise RuntimeError("interrupted import")
                self.read = True
                return cursor.fetchmany(size)

            def __iter__(self):
                return iter(cursor)

            def close(self):
                cursor.close()

        return InterruptedCursor()

    with (
        patch.object(migration, "_records", side_effect=incomplete),
        pytest.raises(RuntimeError, match="interrupted import"),
    ):
        migration.consolidate(host, "apply")
    assert migration.consolidate(host, "inspect")["state"] == "importing"
    with pytest.raises(MaintenanceError, match="project_journal_migration_required"):
        events.append(event_path, {"event_id": "premature"})
    main = target_for(host, "main").target
    with closing(sqlite3.connect(main)) as con:
        assert con.execute("SELECT COUNT(*) FROM admissions").fetchone() == (128,)
    assert migration.consolidate(host, "resume")["state"] == "ready"
    assert migration.consolidate(host, "resume")["state"] == "ready"
    assert events.count(event_path) == 260 and raw.count(raw_path) == 1
    assert events.latest(event_path)["event_id"] == "259"
    assert events.pending_dispatch(event_path)[0]["event_id"] == "259"
    assert events.verification_revision(event_path) == 260
    assert events.append(event_path, {"event_id": "new"})
    assert [r["raw_location"] for r in raw.records(raw_path)] == [
        "hooks.sqlite3:1",
        "hooks.sqlite3:2",
    ]
    raw.finish(raw_path, "1", {"done": True})
    assert raw.result(raw_path, "1") == {"done": True}
    assert [r["record"]["payload"] for r in raw.records(raw_path)] == ["body-0"]
    with closing(sqlite3.connect(main)) as con:
        assert con.execute(
            "SELECT seq FROM admissions WHERE event_id='new'"
        ).fetchone() == (401,)
        assert (
            con.execute("SELECT record FROM quarantine")
            .fetchone()[0]
            .startswith("sha256:")
        )
        assert (
            con.execute("SELECT record FROM raw_events")
            .fetchone()[0]
            .startswith("sha256:")
        )
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        ids = dict(con.execute("SELECT kind,store_id FROM project_journal_domains"))
    for kind in ("events", "raw"):
        target = target_for(host, kind)
        assert ids[kind] == fresh._domain(fresh._receipt(project), target)["store_id"]
        with closing(sqlite3.connect(target.target)) as old:
            assert old.execute(
                "SELECT value FROM journal_metadata WHERE key='migration_state'"
            ).fetchone() == ("consolidated",)


@pytest.mark.parametrize("already_switched", [False, True])
@pytest.mark.parametrize("has_raw_journal", [False, True])
def test_unimported_legacy_event_blocks_readiness_and_recovers_once(
    project, already_switched, has_raw_journal
):
    host = released_project(project, raw=has_raw_journal)
    if already_switched:
        assert migration.consolidate(host, "apply")["state"] == "ready"
    path = target_for(host, "events").target
    legacy = path.with_suffix(".ndjson")
    event = {"event_id": "file-event", "event_type": "decision"}
    original = (json.dumps(event) + "\n").encode() * 2
    legacy.write_bytes(original)
    journal = ProcessEventJournal(storage_host=host)
    if already_switched:
        assert (
            migration.consolidate(host, "inspect")["state"]
            == "journal_migration_required"
        )
        with pytest.raises(MaintenanceError, match="journal_migration_required"):
            journal.get(path, "file-event")
    with pytest.raises(MaintenanceError, match="journal_migration_required"):
        migration.consolidate(host, "apply")
    if not already_switched:
        assert not (project / ".pf/maintenance/project-database-v1/plan.json").exists()

    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    workplace = project.parent / "workplace"
    workplace.mkdir()
    first = importer.migrate(project, workplace, apply=True)
    assert first["applied"] and first["imported_counts"]["events"] == 1
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.get(path, "file-event") == event
    assert journal.count(path) == 261
    again = importer.migrate(project, workplace, apply=True)
    assert again["applied"] and again["imported_counts"]["events"] == 0
    assert journal.count(path) == 261
    assert legacy.read_bytes() == original


@pytest.mark.parametrize("damaged", [False, True])
def test_invalid_or_conflicting_file_remains_recoverable(project, damaged):
    from processforge_core.sqlite_storage import JournalError

    host = released_project(project)
    assert migration.consolidate(host, "apply")["state"] == "ready"
    event_path = target_for(host, "events").target
    source = event_path.with_suffix(".ndjson")
    original = b"invalid json\n" if damaged else b'{"event_id":"0","changed":true}\n'
    source.write_bytes(original)
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    workplace = project.parent / "workplace"
    workplace.mkdir()
    if damaged:
        assert importer.migrate(project, workplace, apply=True)["blocked"]
    else:
        with pytest.raises(JournalError, match="journal_migration_event_id_conflict"):
            importer.migrate(project, workplace, apply=True)
    assert migration.consolidate(host, "inspect")["state"] != "ready"
    assert source.read_bytes() == original
    main = target_for(host, "main").target
    with closing(sqlite3.connect(main)) as database:
        record = database.execute(
            "SELECT record FROM events WHERE event_id='0'"
        ).fetchone()
        assert json.loads(record[0])["data"]["verification_fingerprint"] == "0"


def test_absent_released_raw_store_cannot_be_recreated_after_cutover(project):
    host = released_project(project, raw=False)
    assert migration.consolidate(host, "apply")["state"] == "ready"
    target = target_for(host, "raw")
    assert not target.target.exists()
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        with fresh.identity_access(host, target):
            pytest.fail("released initializer recreated a retired project journal")
    assert not target.target.exists()
    inventory = host.service.inspect(host.context)
    assert not inventory["blocked"], inventory
    assert {
        t["kind"]
        for t in inventory["targets"]
        if t["target_relative_path"] == "data/pf.sqlite3"
    } == {"main", "raw", "events"}


def test_fresh_archiving_only_materializes_enabled_bodies(project):
    initialize(project)
    host = host_for(project)
    journal = RawHookJournal(storage_host=host)
    path = target_for(host, "raw").target
    record = {
        "raw_event_id": "0",
        "provider": "test",
        "adapter": "fixture",
        "raw_payload_hash": "0",
        "received_at": "2026-01-01T00:00:00Z",
        "payload": "private",
    }
    assert journal.accept(path, record, retain_raw=False)["accepted"]
    journal.finish(path, "0", {"done": True})
    assert not (path.parent / "raw-archive").exists()
    assert journal.count(path) == 0
    assert journal.result(path, "0") == {"done": True}
    enabled = {**record, "raw_event_id": "1"}
    assert journal.accept(path, enabled, retain_raw=True)["accepted"]
    assert list(journal.records(path))[0]["record"] == enabled
    assert journal.count(path) == 1 and not path.exists()


def test_native_ingress_uses_project_raw_override(project):
    from pf_runtime.raw_ingress_kernel import NativeAgentEvent, RawIngressKernel

    from processforge_core.composition import build_configuration_provider

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: local-test\n", encoding="utf-8"
    )
    (workplace / "configuration.yaml").write_text(
        "logging: {raw_hooks: false}\n", encoding="utf-8"
    )
    initialize(project, workplace)

    def kernel():
        configuration = build_configuration_provider(
            project_root=project,
            workplace_root=workplace,
            device_config_path=project.parent / "device.yaml",
        )
        return RawIngressKernel(
            workplace, flow_root=project / ".pf", configuration=configuration
        )

    disabled = kernel()
    first = NativeAgentEvent(
        "generic", "test", "reply", {"text": "first"}, source_project_ref=str(project)
    )
    receipt = disabled.ingest(first)
    assert receipt.accepted
    disabled.finish(receipt.raw_event_id, {"done": True})
    assert list(disabled.records()) == []
    (project / ".pf/configuration.yaml").write_text(
        "logging: {raw_hooks: true}\n", encoding="utf-8"
    )
    enabled = kernel()
    second = NativeAgentEvent(
        "generic", "test", "reply", {"text": "second"}, source_project_ref=str(project)
    )
    receipt = enabled.ingest(second)
    enabled.finish(receipt.raw_event_id, {"done": True})
    records = list(enabled.records())
    assert len(records) == 1 and records[0]["record"]["raw_payload"] == {
        "text": "second"
    }
    assert not (workplace / "runtime/agent-events/hooks.sqlite3").exists()


def test_released_writers_remain_available_until_explicit_consolidation(project):
    host = released_project(project, raw=False)
    journal = ProcessEventJournal(storage_host=host)
    path = target_for(host, "events").target
    assert journal.count(path) == 260
    assert journal.append(path, {"event_id": "before-cutover"})
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.get(path, "before-cutover") == {"event_id": "before-cutover"}
    assert journal.count(path) == 261
