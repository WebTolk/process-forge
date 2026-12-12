"""Check receipt recovery with databases and backups written by the released importer."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


def copy_database(source: Path, destination: Path) -> None:
    """Copy the SQLite contents through the backup API."""
    with (
        closing(sqlite3.connect(source)) as src,
        closing(sqlite3.connect(destination)) as dst,
    ):
        src.backup(dst)


def produce(scenario: str, root: Path) -> None:
    """Prepare a released journal and its backup for one recovery case."""
    from processforge_core.maintenance.journals import JournalMaintenanceService
    from processforge_core.process_event_journal import ProcessEventJournal

    project, workplace = root / "project", root / "workplace"
    workplace.mkdir(parents=True)
    flow = project / ".pf"
    database = flow / "runtime/events/events.sqlite3"
    database.parent.mkdir(parents=True)
    (flow / "process-forge.yaml").write_text(
        "project: {id: recovery-probe}\n", encoding="utf-8"
    )
    source = database.with_suffix(".ndjson")
    journal = ProcessEventJournal()
    importer = JournalMaintenanceService()
    passed = {
        "event_id": "older-pass",
        "event_type": "task.doctor.passed",
        "assignment": {"id": "verify"},
        "data": {"verification_fingerprint": "same"},
    }
    live = dict(passed, event_id="live-fail", event_type="task.doctor.failed")

    if scenario == "interrupted":
        assert journal.append(database, live)
        rows = [
            dict(passed, event_id="archived-pass"),
            *({"event_id": f"file-{i}"} for i in range(500)),
        ]
        source.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        flush = JournalMaintenanceService._flush

        def stop_after_commit(*args):
            flush(*args)
            os._exit(79)

        with patch.object(
            JournalMaintenanceService, "_flush", staticmethod(stop_after_commit)
        ):
            importer.migrate(project, workplace, apply=True)
        raise AssertionError("published importer did not commit its first batch")

    assert journal.append(database, passed)
    hidden = scenario.startswith("unrecorded")
    if hidden:
        source.write_text(json.dumps(passed) + "\n", encoding="utf-8")
        assert (
            importer.migrate(project, workplace, apply=True)["imported_counts"][
                "events"
            ]
            == 0
        )
    file_event = (
        dict(live, event_id="archived-fail") if hidden else {"event_id": "file-event"}
    )
    branch = root / "branch.sqlite3"
    copy_database(database, branch)
    if hidden:
        assert not journal.append(database, passed)
    else:
        assert journal.append(database, live)
    source.write_text(json.dumps(file_event) + "\n", encoding="utf-8")
    discarded = importer.migrate(project, workplace, apply=True)
    assert discarded["imported_counts"]["events"] == 1
    copy_database(branch, database)
    if hidden:
        assert journal.append(database, live, record=False)
    if scenario == "recorded-tail-new-manifest":
        stamp = source.stat()
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
    assert (
        importer.migrate(project, workplace, apply=True)["imported_counts"]["events"]
        == 1
    )
    if not hidden:
        assert journal.append(database, live)
    old_result = Path(discarded["evidence_dir"])
    old_result.rename(
        old_result.with_name("operation-" + ("z" if scenario.endswith("last") else "0"))
    )


def read_current(database: Path) -> None:
    """Verify that the current assignment still exposes its live failure."""
    from processforge_core.process_event_journal import ProcessEventJournal

    journal = ProcessEventJournal()
    latest = journal.latest_assignment_event(
        database, "verify", {"task.doctor.passed", "task.doctor.failed"}
    )
    assert latest is not None and latest["event_id"] == "live-fail", latest


if __name__ == "__main__":
    if sys.argv[1] == "produce":
        produce(sys.argv[2], Path(sys.argv[3]))
    else:
        assert sys.argv[1] == "read"
        read_current(Path(sys.argv[2]))
