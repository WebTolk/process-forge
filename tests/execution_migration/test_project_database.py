"""Cut over a populated, identity-bound project with a real interrupted import."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from processforge_core.composition import (
    build_journal_maintenance_service,
    build_storage_migration_host,
)
from processforge_core.database import SQLiteDriver
from processforge_core.maintenance import fresh_project as fresh
from processforge_core.maintenance import journal_scan, journals
from processforge_core.maintenance import project_database as migration
from processforge_core.maintenance.backup import SQLiteBackupService
from processforge_core.maintenance.contracts import JsonObject, MaintenanceError
from processforge_core.maintenance.first_write import ensure_execution_storage_ready
from processforge_core.maintenance.journals import JournalMaintenanceService
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.raw_hook_journal import RawHookJournal
from processforge_core.sqlite_storage import JournalMigrationRequired

from .test_fresh_project_domains import host_for, initialize, provider, target_for
from .test_fresh_project_domains import project as project


def store_host(project, *, confirmed=False):
    """Construct the real migration host for the fixture storage target."""
    return build_storage_migration_host(
        project_root=project,
        workplace_root=None,
        device_config_path=project.parent / "device.yaml",
        configuration=provider(),
        offline_confirmed=confirmed,
    )


def released_project(project, *, raw=True):
    """Create the fixture's released storage generation."""
    receipt = fresh._receipt(project)
    assert receipt is not None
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
    """Preserve history, pending dispatch and receipt paths during resume."""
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
    latest = events.latest(event_path)
    assert latest is not None and latest["event_id"] == "259"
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
    receipt = fresh._receipt(project)
    assert receipt is not None
    for kind in ("events", "raw"):
        target = target_for(host, kind)
        assert ids[kind] == fresh._domain(receipt, target)["store_id"]
        with closing(sqlite3.connect(target.target)) as old:
            assert old.execute(
                "SELECT value FROM journal_metadata WHERE key='migration_state'"
            ).fetchone() == ("consolidated",)


@pytest.mark.parametrize("already_switched", [False, True])
@pytest.mark.parametrize("has_raw_journal", [False, True])
def test_unimported_legacy_event_blocks_readiness_and_recovers_once(
    project, already_switched, has_raw_journal
):
    """Block until legacy events have been imported and recover only once."""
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
            ensure_execution_storage_ready(project, None, initialize=False)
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
    ensure_execution_storage_ready(project, None, initialize=False)
    assert journal.count(path) == 261
    again = importer.migrate(project, workplace, apply=True)
    assert again["applied"] and again["imported_counts"]["events"] == 0
    assert journal.count(path) == 261
    assert legacy.read_bytes() == original


@pytest.mark.parametrize("damaged", [False, True])
def test_invalid_or_conflicting_file_remains_recoverable(project, damaged):
    """Keep invalid or conflicting journal input available for recovery."""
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


@pytest.mark.parametrize("already_switched", [False, True])
def test_import_restores_history_for_previously_admitted_event(
    project, already_switched
):
    """Restore history for an event that was already admitted."""
    host = released_project(project)
    if already_switched:
        assert migration.consolidate(host, "apply")["state"] == "ready"
    path = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    event = {"event_id": "unrecorded", "event_type": "decision"}
    assert journal.append(path, event, record=False)
    assert journal.get(path, "unrecorded") is None
    database = target_for(host, "main").target if already_switched else path
    with closing(sqlite3.connect(database)) as conn:
        admission = conn.execute(
            "SELECT seq, payload_hash FROM admissions WHERE event_id='unrecorded'"
        ).fetchone()

    source = path.with_suffix(".ndjson")
    original = (json.dumps(event) + "\n").encode()
    source.write_bytes(original)
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    first = importer.migrate(project, workplace, apply=True)
    assert first["applied"] and first["imported_counts"]["events"] == 1
    again = importer.migrate(project, workplace, apply=True)
    assert again["applied"] and again["already_present_counts"]["events"] == 1
    assert journal.get(path, "unrecorded") == event
    assert journal.count(path) == 261
    with closing(sqlite3.connect(database)) as conn:
        assert (
            conn.execute(
                "SELECT a.seq, a.payload_hash FROM admissions a JOIN events e "
                "ON e.seq=a.seq AND e.event_id=a.event_id WHERE a.event_id='unrecorded'"
            ).fetchone()
            == admission
        )
    assert source.read_bytes() == original


def test_import_resumes_partly_published_lazy_raw_journal(project):
    """Resume a lazy raw journal whose publication stopped partway through."""
    from processforge_core.maintenance.storage_migration import _slot

    host = released_project(project, raw=False)
    raw = target_for(host, "raw")
    publish = fresh._publish_pin

    def interrupt(root, target, store_id, checksum, state):
        if target == raw and state == "ready":
            raise RuntimeError("interrupted publication")
        return publish(root, target, store_id, checksum, state)

    with (
        patch.object(fresh, "_publish_pin", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupted publication"),
        fresh.identity_access(host, raw),
    ):
        pytest.fail("the ready binding was published")
    assert raw.target.is_file()
    before = _slot(project / ".pf", raw)
    assert before is not None and before["state"] == "pending"

    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    result = importer.migrate(project, workplace, apply=True)
    assert result["applied"]
    assert _slot(project / ".pf", raw) == {**before, "state": "ready"}
    assert RawHookJournal(storage_host=host).count(raw.target) == 0


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize(
    ("current_outcome", "historical_outcome", "historical_time"),
    [
        ("passed", "passed", "2026-04-04T10:00:00+02:00"),
        ("passed", "failed", "2026-04-04T10:00:00+02:00"),
        ("passed", "passed", "2026-04-04T09:00:00.123100Z"),
        ("failed", "passed", "2026-04-04T11:00:00.123100+02:00"),
        ("failed", "failed", "2026-04-04T11:00:00.123900+02:00"),
        ("failed", "passed", "2026-04-04T11:00:00.123900+02:00"),
    ],
)
def test_imported_history_preserves_current_verification(
    project, record, current_outcome, historical_outcome, historical_time
):
    """Keep live verification authoritative across historical timestamp variants."""
    host = released_project(project)
    assert migration.consolidate(host, "apply")["state"] == "ready"
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    current: JsonObject = {
        "event_id": "current",
        "event_type": f"task.doctor.{current_outcome}",
        "time": "2026-04-04T09:00:00.123400Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "current"},
    }
    assert journal.append(events, current, record=record)
    legacy = dict(
        current,
        event_id="historical",
        event_type=f"task.doctor.{historical_outcome}",
        time=historical_time,
        data={"verification_fingerprint": "historical"},
    )
    events.with_suffix(".ndjson").write_text(
        json.dumps(legacy) + "\n", encoding="utf-8"
    )
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    result = importer.migrate(project, workplace, apply=True)
    assert result["applied"] and result["imported_counts"]["events"] == 1
    assert journal.get(events, "historical") == legacy
    event_types = {"task.doctor.passed", "task.doctor.failed"}
    assert journal.latest_assignment_event(events, "verify", event_types) == current
    assert (
        journal.latest_assignment_event(events, "verify", {current["event_type"]})
        == current
    )


def test_imported_verification_order_survives_consolidation(project):
    """Preserve the order proved by the imported history after database consolidation."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    newest: JsonObject = {
        "event_id": "legacy-pass",
        "event_type": "task.doctor.passed",
        "time": "2026-04-04T09:00:00.123400Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "historical"},
    }
    older_failure = dict(
        newest,
        event_id="legacy-failure",
        event_type="task.doctor.failed",
        time="2026-04-04T11:00:00.123100+02:00",
    )
    older_pass = dict(newest, event_id="earlier-pass", time=older_failure["time"])
    events.with_suffix(".ndjson").write_text(
        "".join(
            json.dumps(event) + "\n" for event in (newest, older_failure, older_pass)
        ),
        encoding="utf-8",
    )
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    result = importer.migrate(project, workplace, apply=True)
    assert result["applied"] and result["imported_counts"]["events"] == 3
    event_types = {newest["event_type"], older_failure["event_type"]}
    assert journal.latest_assignment_event(events, "verify", event_types) == newest
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", event_types) == newest

    live = dict(older_failure, event_id="live-failure", time="2026-04-04T08:00:00Z")
    assert journal.append(events, live, record=False)
    assert journal.latest_assignment_event(events, "verify", event_types) == live
    assert (
        journal.latest_assignment_event(events, "verify", {newest["event_type"]})
        == newest
    )


@pytest.mark.parametrize("record", [False, True])
def test_current_verification_uses_admission_order_after_clock_moves_back(
    tmp_path, record
):
    """Verify event order by admission even if the wall clock moves backwards."""
    journal = ProcessEventJournal()
    events = tmp_path / "events.sqlite3"
    passed: JsonObject = {
        "event_id": "initial-pass",
        "event_type": "task.doctor.passed",
        "time": "2026-04-04T10:00:00Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "current"},
    }
    failed = dict(
        passed,
        event_id="subsequent-failure",
        event_type="task.doctor.failed",
        time="2026-04-04T09:00:00Z",
    )
    assert journal.append(events, passed, record=record)
    assert journal.append(events, failed, record=record)
    assert (
        journal.latest_assignment_event(
            events, "verify", {passed["event_type"], failed["event_type"]}
        )
        == failed
    )


def test_import_recovers_provenance_from_previous_verification_import(project):
    """Reconstruct verification provenance from the previously verified receipts."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    passed: JsonObject = {
        "event_id": "previous-import",
        "event_type": "task.doctor.passed",
        "time": "2026-04-04T09:00:00Z",
        "assignment": {"id": "historical"},
        "data": {"verification_fingerprint": "same"},
    }
    live = dict(
        passed,
        event_id="live",
        assignment={"id": "active"},
        time="2026-04-04T08:00:00Z",
    )
    assert journal.append(events, live)
    source = events.with_suffix(".ndjson")
    old_history = "".join(json.dumps(event) + "\n" for event in (live, passed))
    source.write_text(old_history, encoding="utf-8")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    old_result = importer.migrate(project, workplace, apply=True)
    assert old_result["applied"] and old_result["imported_counts"]["events"] == 1
    old_history += json.dumps({"event_id": "unrelated-archive"}) + "\n"
    source.write_text(old_history, encoding="utf-8")
    old_again = importer.migrate(project, workplace, apply=True)
    assert old_again["applied"] and old_again["imported_counts"]["events"] == 1
    # Older versions recorded the migration receipt without admission provenance.
    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )
    failed = dict(
        passed,
        event_id="historical-failure",
        event_type="task.doctor.failed",
        time="2026-04-04T10:00:00Z",
    )
    active_archive = dict(
        failed, event_id="active-archive", assignment=live["assignment"]
    )
    source.write_text(
        old_history
        + "".join(json.dumps(event) + "\n" for event in (failed, active_archive)),
        encoding="utf-8",
    )
    original = source.read_bytes()
    result = importer.migrate(project, workplace, apply=True)
    assert result["applied"] and result["imported_counts"]["events"] == 2
    assert source.read_bytes() == original
    event_types = {passed["event_type"], failed["event_type"]}
    assert journal.latest_assignment_event(events, "historical", event_types) == failed
    assert journal.latest_assignment_event(events, "active", event_types) == live
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "historical", event_types) == failed
    assert journal.latest_assignment_event(events, "active", event_types) == live


@pytest.mark.parametrize("evidence_mode", ["default", "custom", "custom-with-replay"])
def test_previous_import_requires_provenance_before_ordinary_read(
    project, evidence_mode
):
    """Keep ordinary journal reads gated until prior import order is established."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    live: JsonObject = {
        "event_id": "current-failure",
        "event_type": "task.doctor.failed",
        "time": "2026-04-04T10:00:00Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    assert journal.append(events, live, record=False)
    archived = dict(
        live,
        event_id="archived-pass",
        event_type="task.doctor.passed",
        time="2026-04-04T09:00:00Z",
    )
    source = events.with_suffix(".ndjson")
    source.write_text(json.dumps(archived) + "\n", encoding="utf-8")
    original = source.read_bytes()
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    evidence = (
        None if evidence_mode == "default" else project.parent / "earlier-receipts"
    )
    result = importer.migrate(project, workplace, apply=True, evidence_dir=evidence)
    assert result["applied"] and result["imported_counts"]["events"] == 1
    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )
    if evidence_mode == "custom-with-replay":
        # Reproduce the earlier importer, which published a zero-row receipt
        # without the admission-origin check introduced by this migration.
        with (
            patch.object(JournalMaintenanceService, "_restore_previous_import_order"),
            patch(
                "processforge_core.sqlite_storage.legacy_events_pending",
                return_value=False,
            ),
        ):
            replay = importer.migrate(project, workplace, apply=True)
        assert replay["applied"] and replay["imported_counts"]["events"] == 0
    event_types = {live["event_type"], archived["event_type"]}
    if evidence is not None:
        with pytest.raises(MaintenanceError, match="migration_legacy_receipt_required"):
            importer.migrate(project, workplace, apply=True)
        assert source.read_bytes() == original
    else:
        with pytest.raises(
            JournalMigrationRequired, match="journal_migration_required"
        ):
            journal.latest_assignment_event(events, "verify", event_types)
        assert (
            migration.consolidate(host, "inspect")["state"]
            == "journal_migration_required"
        )
    repaired = importer.migrate(project, workplace, apply=True, evidence_dir=evidence)
    assert repaired["applied"] and repaired["imported_counts"]["events"] == 0
    assert source.read_bytes() == original
    assert journal.latest_assignment_event(events, "verify", event_types) == live
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", event_types) == live


def test_previous_zero_row_import_with_no_ancestor_preserves_live_history(project):
    """Preserve live history after an empty earlier import without an ancestor."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    live = {"event_id": "already-live", "event_type": "decision"}
    assert journal.append(events, live)
    source = events.with_suffix(".ndjson")
    source.write_text(json.dumps(live) + "\n", encoding="utf-8")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    old = importer.migrate(project, workplace, apply=True)
    assert old["applied"] and old["imported_counts"]["events"] == 0
    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )
    repaired = importer.migrate(project, workplace, apply=True)
    assert repaired["applied"] and repaired["imported_counts"]["events"] == 0
    assert journal.get(events, "already-live") == live
    with closing(sqlite3.connect(events)) as database:
        assert database.execute(
            "SELECT COUNT(*) FROM journal_metadata WHERE key GLOB 'legacy_admission_time.[0-9]*'"
        ).fetchone() == (0,)


@pytest.mark.parametrize(
    ("imports", "elsewhere", "needs_receipts", "retries"),
    [
        pytest.param("ABA", (), False, (), id="complete"),
        pytest.param("ABA", (), False, ("before",), id="ordinary-retry-before-suffix"),
        pytest.param("AB", (), False, ("before", "after"), id="two-row-replay-bound"),
        pytest.param(
            "AB", (), False, ("before", "between", "after"), id="separate-retries"
        ),
        pytest.param("ABA", (1,), True, (), id="missing-middle"),
        pytest.param("ABA", (2,), True, (), id="missing-last"),
        pytest.param("ABA", (1, 2), True, (), id="missing-last-two"),
        pytest.param("ABBA", (1, 3), True, (), id="later-zero-row-receipt"),
        pytest.param("ABABA", (1, 2), True, (), id="unproven-gap-in-snapshot"),
        pytest.param("BCABA", (1,), False, (), id="alternate-same-count-proof"),
    ],
)
def test_previous_manifest_return_follows_verified_receipts(
    project, imports, elsewhere, needs_receipts, retries
):
    """Reconstruct a repeated manifest through its verified import receipts."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    live: JsonObject = {
        "event_id": "current-failure",
        "event_type": "task.doctor.failed",
        "time": "2026-04-04T10:00:00Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    assert journal.append(events, live)
    archived = dict(
        live,
        event_id="archived-pass",
        event_type="task.doctor.passed",
        time="2026-04-04T09:00:00Z",
    )
    initial_source = (json.dumps(live) + "\n").encode()
    expanded_source = initial_source + (json.dumps(archived) + "\n").encode()
    sources = {
        "A": initial_source,
        "B": expanded_source,
        "C": (json.dumps(archived) + "\n").encode(),
    }
    source = events.with_suffix(".ndjson")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    evidence = project.parent / "earlier-receipts"
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    saved_manifests = {}
    with (
        patch.object(JournalMaintenanceService, "_restore_previous_import_order"),
        patch(
            "processforge_core.sqlite_storage.legacy_events_pending",
            return_value=False,
        ),
        patch(
            "processforge_core.maintenance.journals.uuid4",
            side_effect=(UUID(int=number) for number in range(1, len(imports) + 1)),
        ),
    ):
        for index, name in enumerate(imports):
            source.write_bytes(sources[name])
            result = importer.migrate(
                project,
                workplace,
                apply=True,
                evidence_dir=evidence if index in elsewhere else None,
            )
            assert result["applied"]
            first_archive = name == "B" and name not in saved_manifests
            assert result["imported_counts"]["events"] == int(first_archive)
            if name not in saved_manifests:
                saved_manifests[name] = result["sources"]
                continue
            # Model the saved manifest returning with its original file signature.
            result_path = Path(result["evidence_dir"]) / "result.json"
            durable = json.loads(result_path.read_text(encoding="utf-8"))
            previous = saved_manifests[name]
            assert durable["sources"][0]["sha256"] == previous[0]["sha256"]
            durable["sources"] = previous
            result_path.write_text(json.dumps(durable), encoding="utf-8")
            with closing(sqlite3.connect(events)) as database, database:
                database.execute(
                    "UPDATE journal_metadata SET value=? WHERE key='legacy_source_manifest'",
                    (json.dumps(previous),),
                )
        if "before" in retries:
            assert not journal.append(events, live)
        suffix = {"event_id": "later-live-event", "event_type": "worker.check"}
        assert journal.append(events, suffix)
        later = {"event_id": "another-live-event", "event_type": "worker.check"}
        if "between" in retries:
            assert not journal.append(events, live)
            assert journal.append(events, later)
        if "after" in retries:
            assert not journal.append(events, live)

    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )
    if needs_receipts:
        with pytest.raises(MaintenanceError, match="migration_legacy_receipt_required"):
            importer.migrate(project, workplace, apply=True)
        with pytest.raises(MaintenanceError, match="journal_migration_incomplete"):
            journal.get(events, suffix["event_id"])
    restored = importer.migrate(
        project,
        workplace,
        apply=True,
        evidence_dir=evidence if needs_receipts else None,
    )
    assert restored["applied"]
    assert restored["imported_counts"]["events"] == 0
    assert source.read_bytes() == sources[imports[-1]]
    assert journal.get(events, suffix["event_id"]) == suffix
    if "between" in retries:
        assert journal.get(events, later["event_id"]) == later
    event_types = {live["event_type"], archived["event_type"]}
    assert journal.latest_assignment_event(events, "verify", event_types) == live
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", event_types) == live


def test_previous_receipts_cannot_publish_conflicting_history_after_restore(project):
    """Keep verification history fenced while receipts describe a discarded branch."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    passed: JsonObject = {
        "event_id": "older-pass",
        "event_type": "task.doctor.passed",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    live = dict(passed, event_id="live-fail", event_type="task.doctor.failed")
    assert journal.append(events, passed)
    source = events.with_suffix(".ndjson")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    with (
        patch.object(JournalMaintenanceService, "_restore_previous_import_order"),
        patch(
            "processforge_core.sqlite_storage.legacy_events_pending", return_value=False
        ),
    ):
        source.write_text(json.dumps(passed) + "\n", encoding="utf-8")
        assert importer.migrate(project, workplace, apply=True)["applied"]
        source.write_text(json.dumps(live) + "\n", encoding="utf-8")
        discarded = importer.migrate(project, workplace, apply=True)
        assert discarded["imported_counts"]["events"] == 1
        operation = Path(discarded["evidence_dir"])
        with (
            closing(
                sqlite3.connect(operation / "backups/events/database.sqlite3")
            ) as backup,
            closing(sqlite3.connect(events)) as destination,
        ):
            backup.backup(destination)
        assert journal.append(events, live)
        current = importer.migrate(project, workplace, apply=True)
        assert current["applied"] and current["imported_counts"]["events"] == 0

    with pytest.raises(MaintenanceError, match="migration_legacy_receipt_required"):
        importer.migrate(project, workplace, apply=True)
    with closing(sqlite3.connect(events)) as database:
        assert (
            database.execute(
                "SELECT value FROM journal_metadata WHERE key='legacy_admission_time.receipts_checked'"
            ).fetchone()
            is None
        )

    operation.rename(project.parent / "discarded-history-evidence")
    assert importer.migrate(project, workplace, apply=True)["applied"]
    types = {passed["event_type"], live["event_type"]}
    assert journal.latest_assignment_event(events, "verify", types) == live
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", types) == live


@pytest.mark.parametrize("same_manifest", [True, False])
def test_previous_imports_preserve_an_intervening_live_event(project, same_manifest):
    """Keep an ordinary verification written between two imported snapshots."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    archived: JsonObject = {
        "event_id": "archived-pass",
        "event_type": "task.doctor.passed",
        "time": "2026-04-04T09:00:00Z",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    live = dict(
        archived,
        event_id="intervening-failure",
        event_type="task.doctor.failed",
        time="2026-04-04T10:00:00Z",
    )
    source = events.with_suffix(".ndjson")
    source.write_text(json.dumps(archived) + "\n", encoding="utf-8")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    with (
        patch.object(JournalMaintenanceService, "_restore_previous_import_order"),
        patch(
            "processforge_core.sqlite_storage.legacy_events_pending", return_value=False
        ),
    ):
        assert importer.migrate(project, workplace, apply=True)["applied"]
        assert journal.append(events, live)
        if not same_manifest:
            with source.open("a", encoding="utf-8") as incoming:
                incoming.write(
                    '{"event_id":"another-archive","event_type":"worker.check"}\n'
                )
        previous = importer.migrate(project, workplace, apply=True)
        assert previous["applied"]
        assert previous["imported_counts"]["events"] == int(not same_manifest)
    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )

    original = source.read_bytes()
    restored = importer.migrate(project, workplace, apply=True)
    assert restored["applied"] and restored["imported_counts"]["events"] == 0
    assert source.read_bytes() == original
    types = {archived["event_type"], live["event_type"]}
    assert journal.get(events, archived["event_id"]) == archived
    assert journal.get(events, live["event_id"]) == live
    assert journal.latest_assignment_event(events, "verify", types) == live
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", types) == live


@pytest.mark.parametrize("condition", ["with-source", "archived-source", "later-live"])
def test_previous_import_preserves_unrecorded_verification(project, condition):
    """Recover the ordering of unrecorded verification results."""
    host = released_project(project)
    events = target_for(host, "events").target
    journal = ProcessEventJournal(storage_host=host)
    passed: JsonObject = {
        "event_id": "older-pass",
        "event_type": "task.doctor.passed",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    failed = dict(passed, event_id="current-fail", event_type="task.doctor.failed")
    archived = dict(failed, event_id="archived-fail")
    assert journal.append(events, passed)
    assert journal.append(events, failed, record=False)
    assert journal.get(events, failed["event_id"]) is None

    source = events.with_suffix(".ndjson")
    source.write_text(json.dumps(archived) + "\n", encoding="utf-8")
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    with (
        patch.object(JournalMaintenanceService, "_restore_previous_import_order"),
        patch(
            "processforge_core.sqlite_storage.legacy_events_pending", return_value=False
        ),
    ):
        assert importer.migrate(project, workplace, apply=True)["applied"]
    with closing(sqlite3.connect(events)) as database, database:
        # Older importers overwrote the verification state with the archived row.
        database.execute(
            "UPDATE verification_state SET (seq, record) = "
            "(SELECT seq, record FROM events WHERE event_id = ?) "
            "WHERE assignment_id = ? AND event_type = ?",
            (archived["event_id"], "verify", failed["event_type"]),
        )
        database.execute(
            "DELETE FROM journal_metadata WHERE key LIKE 'legacy_admission_time.%'"
        )

    expected = failed
    if condition == "archived-source":
        source.rename(source.with_suffix(".saved"))
        assert (
            migration.consolidate(host, "inspect")["state"]
            == "journal_migration_required"
        )
    if condition == "later-live":
        expected = dict(failed, event_id="later-fail")
        with patch(
            "processforge_core.sqlite_storage.legacy_events_pending", return_value=False
        ):
            assert journal.append(events, expected, record=False)

    assert importer.migrate(project, workplace, apply=True)["applied"]
    event_types = {passed["event_type"], failed["event_type"]}
    assert journal.latest_assignment_event(events, "verify", event_types) == expected
    assert journal.get(events, expected["event_id"]) is None
    assert journal.get(events, archived["event_id"]) == archived
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.latest_assignment_event(events, "verify", event_types) == expected


@pytest.mark.parametrize(
    ("attempts", "gaps", "proven"),
    [
        pytest.param(2, (1, 1), True, id="raw-only-second-batch"),
        pytest.param(501, (300, 201), True, id="full-event-batch-does-not-fit"),
        pytest.param(501, (1, 500), True, id="partial-gap-precedes-full-batch"),
        pytest.param(501, (500, 1), False, id="replay-could-span-two-gaps"),
        pytest.param(501, (501,), False, id="both-batches-could-share-one-gap"),
    ],
)
def test_previous_replay_must_fit_complete_event_batches(
    tmp_path, attempts, gaps, proven
):
    """Verify prior replay against complete event batches."""
    events = tmp_path / "events.sqlite3"
    journal = ProcessEventJournal()
    assert journal.append(events, {"event_id": "before-import"})
    with closing(sqlite3.connect(events)) as database, database:
        database.execute(
            "UPDATE sqlite_sequence SET seq=seq+? WHERE name='admissions'",
            (attempts,),
        )
    assert journal.append(events, {"event_id": "first-live"})
    for index, gap in enumerate(gaps):
        with closing(sqlite3.connect(events)) as database, database:
            database.execute(
                "UPDATE sqlite_sequence SET seq=seq+? WHERE name='admissions'",
                (gap,),
            )
        assert journal.append(events, {"event_id": f"later-live-{index}"})

    receipt_dir = tmp_path / "operation-import"
    receipt_dir.mkdir()
    receipt = {
        "applied": True,
        "status": "ready",
        "migration_state": "ready",
        "sources": [{"path": str(events.with_suffix(".ndjson"))}],
        "verification": {"source_hashes": "verified"},
        "backups": [{"kind": "events", "status": "verified", "database": str(events)}],
        "before_counts": {"events": 1},
        "imported_counts": {"events": 0},
        "already_present_counts": {"events": attempts},
        "events_rows": attempts,
        "raw_rows": 500,
        "valid_rows": attempts + 500,
    }
    (receipt_dir / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
    history_count = 2 + len(gaps)
    (previous,) = journals._previous_import_receipts(
        {tmp_path}, {events}, history_count
    )
    with closing(sqlite3.connect(events)) as database:
        assert (
            journals._live_tail_proven(database, previous, 1, history_count) is proven
        )


def test_previous_import_receipt_search_does_not_repeat_cycles(tmp_path):
    """Bound receipt comparisons when several predecessors lead to the same state."""
    comparisons = 0

    class CountedManifest(list):
        def __ne__(self, other):
            nonlocal comparisons
            comparisons += 1
            if comparisons > 384:
                pytest.fail("receipt search revisited too many equivalent choices")
            return super().__ne__(other)

    receipts = []
    preceding: dict[Path, list[object]] = {}
    for pair in range(12):
        for earlier, later in (("A", "B"), ("B", "A"), ("C", "B"), ("B", "C")):
            path = tmp_path / f"operation-{pair}-{earlier}-{later}" / "result.json"
            receipts.append(
                journals._PreviousImport(
                    path, 2, 2, "events", CountedManifest([later]), 1
                )
            )
            preceding[path] = [earlier]
    driver = SQLiteDriver()
    with (
        closing(sqlite3.connect(":memory:")) as database,
        patch.object(
            journals,
            "_snapshot_before_import",
            side_effect=lambda receipt, *_: journals._ImportSnapshot(
                receipt.result, (0, 0, 0, 0, 0), preceding[receipt.result], 2
            ),
        ) as verify,
    ):
        with pytest.raises(MaintenanceError, match="migration_legacy_receipt_required"):
            journals._previous_import_chain(
                receipts, ["B"], 2, SQLiteBackupService(driver=driver), driver, database
            )
    assert verify.call_count <= len(receipts)


@pytest.mark.parametrize("already_switched", [False, True])
def test_read_and_inspect_reject_same_signature_with_changed_event_file(
    project, already_switched
):
    """Refuse changed journal bytes even if their file signature matches."""
    host = released_project(project)
    if already_switched:
        assert migration.consolidate(host, "apply")["state"] == "ready"
    events = target_for(host, "events").target
    source = events.with_suffix(".ndjson")
    source.write_bytes(b'{"event_id":"valid-a"}\n')
    workplace = project.parent / "workplace"
    workplace.mkdir()
    importer = JournalMaintenanceService(configuration=provider(), storage_host=host)
    assert importer.migrate(project, workplace, apply=True)["applied"]
    journal = ProcessEventJournal(storage_host=host)
    assert journal.get(events, "valid-a") is not None
    get_signature = journal_scan._signature
    signature = get_signature(source)
    original_times = source.stat()
    source.write_bytes(b'{"event_id":"valid-b"}\n')
    os.utime(source, ns=(original_times.st_atime_ns, original_times.st_mtime_ns))
    with patch.object(
        journal_scan,
        "_signature",
        side_effect=lambda path: signature if path == source else get_signature(path),
    ):
        assert (
            migration.consolidate(host, "inspect")["state"]
            == "journal_migration_required"
        )
        with pytest.raises(
            (MaintenanceError, JournalMigrationRequired),
            match="journal_migration_required",
        ):
            journal.get(events, "valid-a")
        if already_switched:
            with pytest.raises(MaintenanceError, match="journal_migration_required"):
                host.service.project_journals(host.context)
    assert source.read_bytes() == b'{"event_id":"valid-b"}\n'


@pytest.mark.parametrize("kind", ["events", "raw"])
def test_consolidation_checks_both_pinned_journal_identities(project, kind):
    """Check the pinned identities of both journals during consolidation."""
    host = released_project(project)
    assert migration.consolidate(host, "apply")["state"] == "ready"
    main = target_for(host, "main").target
    with closing(sqlite3.connect(main)) as database, database:
        database.execute(
            "UPDATE project_journal_domains SET store_id=? WHERE kind=?",
            (uuid4().hex, kind),
        )
    for action in ("inspect", "apply"):
        with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
            migration.consolidate(host, action)
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        host.service.project_journals(host.context)
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        ensure_execution_storage_ready(project, None, initialize=False)


def test_consolidation_refuses_legacy_identity_different_from_creation_receipt(project):
    """Refuse a legacy identity different from the creation receipt."""
    host = released_project(project)
    receipt = fresh._receipt(project)
    assert receipt is not None
    expected = next(item for item in receipt["domains"] if item["kind"] == "events")
    expected["store_id"] = uuid4().hex
    (project / ".pf" / fresh.RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        migration.consolidate(host, "apply")
    assert not (project / ".pf/maintenance/project-database-v1/plan.json").exists()


@pytest.mark.parametrize("kind", ["events", "raw"])
def test_public_import_checks_both_creation_ids_before_recording_barriers(
    project, kind
):
    """Verify both creation IDs before recording public import barriers."""
    host = released_project(project)
    receipt = fresh._receipt(project)
    assert receipt is not None
    next(item for item in receipt["domains"] if item["kind"] == kind)["store_id"] = (
        uuid4().hex
    )
    (project / ".pf" / fresh.RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")
    events = target_for(host, "events").target
    raw = target_for(host, "raw").target
    source = events.with_suffix(".ndjson")
    original = b'{"event_id":"must-not-import"}\n'
    source.write_bytes(original)
    workplace = project.parent / "legacy-inputs"
    workplace.mkdir()
    source_tree = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "bin/pf.py",
            "journal-maintenance",
            "import",
            "--json",
            "--project-root",
            str(project),
            "--workplace",
            str(workplace),
            "--apply",
        ],
        cwd=source_tree,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["error"] == "storage_identity_conflict"
    assert source.read_bytes() == original
    for path, table, count in ((events, "events", 260), (raw, "raw_events", 1)):
        with closing(sqlite3.connect(path)) as database:
            assert database.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (
                count,
            )
            assert database.execute(
                "SELECT value FROM journal_metadata WHERE key='migration_state'"
            ).fetchone() == ("ready",)


@pytest.mark.parametrize(
    "command",
    [
        ("tools/migrate-hook-journals.py",),
        ("bin/pf.py", "journal-maintenance", "import", "--json"),
    ],
)
def test_public_import_recovers_unbound_project_after_cutover(project, command):
    """Recover an unbound project after public journal cutover."""
    host = released_project(project)
    assert migration.consolidate(host, "apply")["state"] == "ready"
    events = target_for(host, "events").target
    original = b'{"event_id":"standalone-recovery"}\n'
    source = events.with_suffix(".ndjson")
    source.write_bytes(original)
    workplace = project.parent / "legacy-inputs"
    workplace.mkdir()
    source_tree = Path(__file__).resolve().parents[2]
    args = [
        sys.executable,
        "-B",
        *command,
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--apply",
    ]
    for imported in (1, 0):
        result = subprocess.run(
            args, cwd=source_tree, capture_output=True, text=True, timeout=90
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        receipt = json.loads(result.stdout)
        assert receipt["applied"] and receipt["imported_counts"]["events"] == imported
    assert ProcessEventJournal(storage_host=host).get(
        events, "standalone-recovery"
    ) == {"event_id": "standalone-recovery"}
    assert source.read_bytes() == original


def test_import_rejects_another_workplace_for_bound_project(project):
    """Refuse import through a different Workplace for a bound project."""
    workplace = project.parent / "owner"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: owner}\n", encoding="utf-8"
    )
    initialize(project, workplace)
    other = project.parent / "other"
    other.mkdir()
    with pytest.raises(MaintenanceError, match="storage_fresh_target_conflict"):
        build_journal_maintenance_service(project, other, configuration=provider())


def test_absent_released_raw_store_cannot_be_recreated_after_cutover(project):
    """Keep an absent released raw journal from being recreated after cutover."""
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
    """Materialize only enabled journal bodies during fresh archiving."""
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
    """Apply the project's raw hook logging override to native ingress."""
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
    """Keep released writers available until consolidation is requested."""
    host = released_project(project, raw=False)
    journal = ProcessEventJournal(storage_host=host)
    path = target_for(host, "events").target
    assert journal.count(path) == 260
    assert journal.append(path, {"event_id": "before-cutover"})
    assert migration.consolidate(host, "apply")["state"] == "ready"
    assert journal.get(path, "before-cutover") == {"event_id": "before-cutover"}
    assert journal.count(path) == 261
