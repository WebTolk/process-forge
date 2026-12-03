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
    event = {
        "event_id": "release-event",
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
    else:
        assert raw.accept(paths["raw"], record)["deduplicated"]
        assert raw.result(paths["raw"], "release") == {"delivered": True}
        assert [x["record"] for x in raw.records(paths["raw"])] == [record, pending]
        assert events.get(paths["events"], event["event_id"]) == event
        assert events.pending_dispatch(paths["events"], event_id=event["event_id"]) == [
            event
        ]
        assert events.append(paths["events"], {"event_id": "after-upgrade"})
        raw.finish(paths["raw"], "pending", {"done": True})
        assert [x["record"] for x in raw.records(paths["raw"])] == [record]


def qualify(archive, scratch):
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
    main = project / ".pf/data/pf.sqlite3"
    with closing(sqlite3.connect(main)) as con:
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert con.execute(
            "SELECT COUNT(*) FROM project_journal_domains"
        ).fetchone() == (2,)
    selected = json.loads(run(candidate, *command, "--project-events", "--inspect"))
    assert selected["targets"][0]["target_relative_path"] == "data/pf.sqlite3"
    print("Published v1.3.1 -> unified project database: passed", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--archive", required=True, type=Path)
        parser.add_argument("--scratch", required=True, type=Path)
        args = parser.parse_args()
        qualify(args.archive.resolve(), args.scratch.resolve())
