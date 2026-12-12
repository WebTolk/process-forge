"""Exercise the published v1.3.1 storage layout and candidate CLI on a disposable project."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

RELEASE_SHA256 = "464329c6ad2da66ccc6a73bba2321f9df5fbea99215154732d2037015589f29a"


def run(distribution, *arguments, expect=0):
    """Run a command against the selected distribution and check its exit."""
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(str(distribution / p) for p in ("src", "tools")),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    result = subprocess.run(
        [sys.executable, "-B", *map(str, arguments)],
        cwd=distribution,
        env=env,
        encoding="utf-8",
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == expect, (result.stdout, result.stderr)
    return result.stdout


def exercise(project, workplace, phase):
    """Write or verify the project records for the selected migration phase."""
    from processforge_core.composition import build_storage_migration_host
    from processforge_core.configuration import ConfigurationProvider, PFConfig
    from processforge_core.process_event_journal import ProcessEventJournal
    from processforge_core.raw_hook_journal import RawHookJournal

    host = build_storage_migration_host(
        project_root=project,
        workplace_root=workplace,
        device_config_path=workplace / "device.yaml",
        configuration=ConfigurationProvider.pinned(PFConfig()),
    )
    paths = {t.kind: t.target for t in host.context.targets if t.scope == "project"}
    raw = RawHookJournal(storage_host=host)
    events = ProcessEventJournal(storage_host=host)
    record = {
        "raw_event_id": "release",
        "raw_payload_hash": "digest",
        "provider": "codex",
        "adapter": "fixture",
        "received_at": "2026-01-01T00:00:00Z",
        "payload": "original",
    }
    pending = {**record, "raw_event_id": "pending", "raw_payload_hash": "pending"}
    release_event_id = "release-event"
    event = {
        "event_id": release_event_id,
        "event_type": "worker.check",
        "data": {"verification_fingerprint": "verify"},
    }
    if phase == "before":
        assert raw.accept(paths["raw"], record)["accepted"]
        assert raw.accept(paths["raw"], pending, retain_raw=False)["accepted"]
        raw.finish(paths["raw"], "release", {"delivered": True})
        assert (
            raw.accept(paths["raw"], {**record, "raw_payload_hash": "conflict"})[
                "routing_status"
            ]
            == "quarantined"
        )
        assert events.append(paths["events"], event, queue_dispatch=True)
    elif phase == "recovered":
        for event_id in ("evt_legacy_before_cutover", "evt_legacy_after_cutover"):
            imported_event = events.get(paths["events"], event_id)
            assert imported_event is not None and imported_event["event_id"] == event_id
        assert events.get(paths["events"], "after-upgrade") is not None
    else:
        assert raw.accept(paths["raw"], record)["deduplicated"]
        assert raw.result(paths["raw"], "release") == {"delivered": True}
        assert [x["record"] for x in raw.records(paths["raw"])] == [record, pending]
        assert events.get(paths["events"], release_event_id) == event
        assert events.pending_dispatch(paths["events"], event_id=release_event_id) == [
            event
        ]
        assert events.append(paths["events"], {"event_id": "after-upgrade"})
        raw.finish(paths["raw"], "pending", {"done": True})
        assert [x["record"] for x in raw.records(paths["raw"])] == [record]


def qualify_receipt_recovery(released: Path, candidate: Path, scratch: Path) -> None:
    """Check candidate reads after each released receipt recovery scenario."""
    fixture = Path(__file__).with_name("qualify_journal_recovery.py")

    for scenario in (
        "recorded-tail",
        "recorded-tail-new-manifest",
        "unrecorded-first",
        "unrecorded-last",
        "interrupted",
    ):
        root = scratch / scenario
        interrupted = scenario == "interrupted"
        run(
            released,
            fixture,
            "produce",
            scenario,
            root,
            expect=79 if interrupted else 0,
        )
        project, workplace = root / "project", root / "workplace"
        flow = project / ".pf"
        db = flow / "runtime/events/events.sqlite3"
        source = db.with_suffix(".ndjson")
        original = source.read_bytes()
        command = (
            "tools/migrate-hook-journals.py",
            "--project-root",
            project,
            "--workplace",
            workplace,
            "--apply",
        )
        if interrupted:
            (before_import,) = (flow / "runtime/journal-maintenance").glob(
                "operation-*/backups/events/database.sqlite3"
            )
            refused = json.loads(run(candidate, *command, expect=1))
            assert refused["error"] == "migration_legacy_receipt_required", refused
            with closing(sqlite3.connect(db)) as connection:
                assert connection.execute("SELECT count(*) FROM events").fetchone() == (
                    501,
                )
                assert connection.execute(
                    "SELECT value FROM journal_metadata WHERE key='migration_state'"
                ).fetchone() == ("importing",)
                assert (
                    connection.execute(
                        "SELECT value FROM journal_metadata WHERE key='legacy_admission_time.receipts_checked'"
                    ).fetchone()
                    is None
                )
            # The operator restores the actual pre-import backup before retrying.
            with (
                closing(sqlite3.connect(before_import)) as src,
                closing(sqlite3.connect(db)) as dst,
            ):
                src.backup(dst)
        result = json.loads(run(candidate, *command))
        assert result["applied"] and result["imported_counts"]["events"] == (
            501 if interrupted else 0
        ), result
        run(candidate, fixture, "read", db)
        repeated = json.loads(run(candidate, *command))
        assert repeated["applied"] and repeated["imported_counts"]["events"] == 0
        assert source.read_bytes() == original
        print(f"{scenario} passed", flush=True)


def qualify(archive, scratch):
    """Migrate the published database layout inside a disposable project."""
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == RELEASE_SHA256
    scratch.mkdir(parents=True, exist_ok=False)
    released = scratch / "released"
    candidate = Path(__file__).resolve().parents[2]
    with zipfile.ZipFile(archive) as package:
        package.extractall(released)
    project, workplace = scratch / "project", scratch / "workplace"
    project.mkdir()
    run(
        released,
        "tools/processforge.py",
        "workplace-init",
        "--workplace",
        workplace,
        "--apply",
    )
    run(
        released,
        "bin/pf.py",
        "project-onboard",
        "--workplace",
        workplace,
        "--project-root",
        project,
        "--type",
        "generic",
        "--coordination-mode",
        "simple",
        "--apply",
    )
    run(released, __file__, "--exercise", project, workplace, "before")
    command = (
        "tools/migrate-storage.py",
        "--project-root",
        project,
        "--workplace-root",
        workplace,
        "--json",
    )
    assert (
        json.loads(run(candidate, *command, "--project-database", "--inspect"))["state"]
        == "migration_required"
    )
    denied = json.loads(
        run(candidate, *command, "--project-database", "--apply", expect=1)
    )
    assert denied["error"]["code"] == "storage_offline_confirmation_required", denied
    logical = project / ".pf/runtime/events/events.sqlite3"
    with closing(sqlite3.connect(logical)) as old_db:
        original = json.loads(
            old_db.execute("SELECT record FROM events ORDER BY seq LIMIT 1").fetchone()[
                0
            ]
        )
    legacy = logical.with_suffix(".ndjson")
    first_event = dict(original, event_id="evt_legacy_before_cutover")
    first_bytes = (json.dumps(first_event) + "\n").encode()
    legacy.write_bytes(first_bytes)
    pending = json.loads(run(candidate, *command, "--project-database", "--inspect"))
    assert pending["state"] == "journal_migration_required", pending
    refused = json.loads(
        run(
            candidate,
            *command,
            "--project-database",
            "--apply",
            "--offline-confirmed",
            expect=1,
        )
    )
    assert refused["error"]["code"] == "journal_migration_required", refused
    assert not (project / ".pf/maintenance/project-database-v1/plan.json").exists()
    import_args = ("--project-root", project, "--workplace", workplace, "--apply")
    imported = json.loads(
        run(candidate, "tools/migrate-hook-journals.py", *import_args)
    )
    assert imported["applied"] and imported["imported_counts"]["events"] == 1, imported
    assert legacy.read_bytes() == first_bytes
    migrated = json.loads(
        run(candidate, *command, "--project-database", "--apply", "--offline-confirmed")
    )
    assert migrated["verified_tables"]["receipts"]["count"] == 2, migrated
    assert migrated["verified_tables"]["quarantine"]["count"] == 1
    assert (
        json.loads(
            run(
                candidate,
                *command,
                "--project-database",
                "--resume",
                "--offline-confirmed",
            )
        )["state"]
        == "ready"
    )
    run(candidate, __file__, "--exercise", project, workplace, "after")
    second_event = dict(original, event_id="evt_legacy_after_cutover")
    original_bytes = first_bytes + (json.dumps(second_event) + "\n").encode() * 2
    legacy.write_bytes(original_bytes)
    pending = json.loads(run(candidate, *command, "--project-database", "--inspect"))
    assert pending["state"] == "journal_migration_required", pending
    public = ("bin/pf.py", "journal-maintenance", "import", *import_args, "--json")
    repaired = json.loads(run(candidate, *public))
    assert repaired["applied"] and repaired["imported_counts"]["events"] == 1, repaired
    replay = json.loads(run(candidate, *public))
    assert replay["applied"] and replay["imported_counts"]["events"] == 0, replay
    assert legacy.read_bytes() == original_bytes
    run(candidate, __file__, "--exercise", project, workplace, "recovered")
    main = project / ".pf/data/pf.sqlite3"
    with closing(sqlite3.connect(main)) as con:
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert con.execute(
            "SELECT COUNT(*) FROM project_journal_domains"
        ).fetchone() == (2,)
    selected = json.loads(run(candidate, *command, "--project-events", "--inspect"))
    assert selected["targets"][0]["target_relative_path"] == "data/pf.sqlite3"
    qualify_receipt_recovery(released, candidate, scratch / "receipt-recovery")
    print("Published v1.3.1 -> unified project database: passed", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Database qualification requires enabled assertions")
    if len(sys.argv) == 5 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--archive", required=True, type=Path)
        parser.add_argument("--scratch", required=True, type=Path)
        args = parser.parse_args()
        qualify(args.archive.resolve(), args.scratch.resolve())
