"""Exercise scoped history through the real writers, readers and migration."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from processforge_core.accounting.composition import WorkplaceAccounting
from processforge_core.accounting.storage import (
    SchemaVersionError,
    SQLiteAccountingRepository,
)
from processforge_core.chat.export import ChatExportService
from processforge_core.chat.transcripts import ChatTranscriptReader
from processforge_core.chat.writer import ChatTranscriptWriter
from processforge_core.composition import build_configuration_provider
from processforge_core.database import DatabaseError
from processforge_core.history.migration import migrate
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.fresh_project import initialize_project_storage
from processforge_core.raw_hook_journal import RawHookJournal
from processforge_core.runtime.host_registry import HostRegistry

from .test_fresh_project_domains import host_for, initialize, target_for
from .test_fresh_project_domains import project as project

ROOT = Path(__file__).resolve().parents[2]


def message(session, key, text, role="assistant", redaction="none"):
    """Build a synthetic conversation message for migration."""
    return {
        "session_id": session,
        "message_id": key,
        "turn_id": "turn",
        "message": {"content": text, "role": role, "redaction": redaction},
    }


def seed(path, *records):
    """Write the fixture's legacy records to the selected source."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"".join(
        (json.dumps(row, ensure_ascii=False) + "\r\n").encode() for row in records
    )
    path.write_bytes(data)
    return data


def test_workplace_ledger_waits_for_a_short_host_reader(tmp_path):
    """Allow a concurrent reader to finish without replaying a ledger write."""
    workplace = tmp_path / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: host-readers}\n", encoding="utf-8"
    )
    history = History(workplace, "workplace")
    history.append("ledger", "", {"session_id": "first"})
    committing = threading.Event()

    def register():
        with history.write_connection() as con:
            history.insert(con, "ledger", "", {"session_id": "parallel-9"})
            con.set_trace_callback(
                lambda sql: committing.set() if sql == "COMMIT" else None
            )

    path = HostRegistry(workplace).path
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader,
    ):
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM history_records").fetchone() == (1,)
        # Diagnostic writes keep their short cap and still report real contention.
        with pytest.raises(DatabaseError, match="database_busy"):
            history.append("ledger", "", {"session_id": "diagnostic"}, diagnostic=True)
        writer = pool.submit(register)
        try:
            assert committing.wait(5)
            with pytest.raises(TimeoutError):
                writer.result(timeout=0.25)
        finally:
            reader.rollback()
        writer.result(timeout=5)
    assert list(history.entries("ledger")) == [
        {"session_id": "first"},
        {"session_id": "parallel-9"},
    ]


@pytest.mark.parametrize("configured", [False, True], ids=["default", "workplace"])
def test_chat_read_and_write_use_selected_project_main(
    project, monkeypatch, configured
):
    """Use the selected project's main store for chat reads and writes."""
    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: chat-workplace}\n", encoding="utf-8"
    )
    (project / ".pf/process-forge.local.yaml").write_text(
        'workplace: {manifest: "../workplace/workplace.yaml"}\n', encoding="utf-8"
    )
    device = project.parent / "device"
    monkeypatch.setenv("LOCALAPPDATA", str(device))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(device))
    default_database = project / ".pf/data/pf.sqlite3"
    database = default_database
    if configured:
        (workplace / "configuration.yaml").write_text(
            "database:\n  profiles:\n    project_main:\n"
            "      {scope: project, driver: sqlite, path: data/chat.sqlite3}\n",
            encoding="utf-8",
        )
        database = project / ".pf/data/chat.sqlite3"
    provider = build_configuration_provider(
        project_root=project, workplace_root=workplace
    )
    assert initialize_project_storage(project, workplace, configuration=provider)

    def record():
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools/processforge.py"),
                "chat-record",
                "--project-root",
                str(project),
                "--session-id",
                "chat-session",
                "--participant",
                "operator",
                "--role",
                "user",
                "--content",
                "stored in project_main",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    saved = database.with_suffix(".offline")
    database.rename(saved)
    refused = record()
    assert refused.returncode == 1
    assert "execution_storage_not_ready" in refused.stdout + refused.stderr
    assert not database.exists()
    saved.rename(database)

    written = record()
    assert written.returncode == 0, written.stdout + written.stderr
    assert f"TRANSCRIPT: {database.relative_to(project).as_posix()}" in written.stdout
    with closing(sqlite3.connect(database)) as store:
        rows = store.execute(
            "SELECT stream,record FROM history_records WHERE kind='chat'"
        ).fetchall()
    assert len(rows) == 1 and rows[0][0] == "chat-session"
    expected = json.loads(rows[0][1])
    assert expected["message"]["content"] == "stored in project_main"
    assert default_database.exists() is not configured

    reader = ChatTranscriptReader(project, workplace=workplace)
    assert reader.page("chat-session", set(), "", 10) == ([expected], None)
    exported = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "bin/pf.py"),
            "chat-export",
            "--project-root",
            str(project),
            "--session-id",
            "chat-session",
            "--target",
            "wtaicc",
            "--outbox",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert exported.returncode == 0, exported.stdout + exported.stderr


def test_new_message_retry_recovers_metadata_event_and_exports_entire_body(project):
    """Recover message metadata on retry and retain the complete export body."""
    initialize(project)
    history = History(project, "project")
    reader = ChatTranscriptReader(project)
    writer = ChatTranscriptWriter()
    content = "Первая строка\n" + "Привет 🌎\n" * 8000 + "token=abcDEFG12345678\nКонец"
    expected = content.replace("token=abcDEFG12345678", "<redacted>")
    append = partial(
        writer.append_chat_message,
        project,
        session_id="private/session",
        participant_id="operator",
        participant_role="operator",
        message_role="user",
        message_id="stable",
        content=content,
    )
    with (
        patch.object(
            writer.events, "emit_process_event", side_effect=OSError("interrupted")
        ),
        pytest.raises(OSError),
    ):
        append()
    result, record, _ = append()
    database = history.database()
    assert database is not None and result == database.target.path
    assert record["message"]["content"] == expected
    assert (
        record["message"]["content_hash"]
        == "sha256:" + hashlib.sha256(expected.encode()).hexdigest()
    )
    assert record["message"]["redaction"] == "redacted"
    assert reader.messages("private/session") == [record]
    latest = writer.events.latest_process_event(project)
    assert latest is not None
    assert latest["data"]["message"]["content_ref"]["message_id"] == "stable"
    assert "content" not in latest["data"]["message"]
    exports = ChatExportService()
    assert (
        "content"
        not in exports.chat_export_messages([record], include_content=False)[0][
            "message"
        ]
    )
    assert (
        exports.chat_export_messages([record], include_content=True)[0]["message"][
            "content"
        ]
        == expected
    )
    assert not reader.path("private/session").exists()


def test_upgrade_preserves_both_names_order_duplicates_and_retired_bytes(project):
    """Preserve both legacy names, ordering, duplicates and retired bytes."""
    initialize(project)
    history = History(project, "project")
    reader = ChatTranscriptReader(project)
    session = "сложная/session"
    a, b = reader.legacy_path(session), reader.path(session)
    first = message(session, "one", "old saved portion", redaction="truncated")
    second = message(session, "two", "second\nline")
    del second["message"]["redaction"]  # Early transcripts omitted this optional field.
    third = message(session, "three", "third", role="user")
    old = {a: seed(a, first, second), b: seed(b, second, third)}
    other = message("neighbor", "one", "elsewhere")
    seed(reader.path("neighbor"), other)
    assert migrate(history, apply=False)["status"] == "migration_required"
    with pytest.raises(MaintenanceError, match="history_migration_required"):
        history.append("telemetry", "s", {"message": "new"})
    original_rename = Path.rename

    def interrupt(path, target):
        if path == b:
            raise OSError("offline interruption")
        return original_rename(path, target)

    with (
        patch.object(Path, "rename", interrupt),
        pytest.raises(OSError, match="offline interruption"),
    ):
        migrate(history, apply=True)
    with pytest.raises(MaintenanceError, match="history_migration_incomplete"):
        reader.messages(session)
    backup = (
        history.directory
        / "maintenance/history-v1/originals"
        / hashlib.sha256(old[a]).hexdigest()
    )
    backup.write_bytes(b"damaged")
    with pytest.raises(MaintenanceError, match="history_backup_invalid"):
        migrate(history, apply=True)
    with pytest.raises(MaintenanceError, match="history_migration_incomplete"):
        reader.messages(session)
    backup.write_bytes(old[a])
    assert migrate(history, apply=True)["records"] == 5
    assert migrate(history, apply=True)["records"] == 5
    assert migrate(history, apply=False)["status"] == "ready"
    assert reader.messages(session) == [first, second, third]
    exported = ChatExportService().chat_export_messages(
        reader.messages(session), include_content=True
    )
    assert [row["message"]["content_mode"] for row in exported] == [
        "truncated",
        "full",
        "full",
    ]
    assert reader.messages("neighbor") == [other]
    assert reader.page(session, {"assistant"}, "", 1) == ([second], "two")
    assert reader.page(session, {"assistant"}, "two", 1) == ([first], None)
    with pytest.raises(KeyError):
        reader.page(session, {"assistant"}, "three", 10)
    for path, data in old.items():
        retired = (
            history.directory
            / "maintenance/history-v1/retired"
            / path.relative_to(history.directory)
        )
        assert not path.exists() and retired.read_bytes() == data
        assert (
            history.directory
            / "maintenance/history-v1/originals"
            / hashlib.sha256(data).hexdigest()
        ).read_bytes() == data
    with history.connection() as db:
        assert db is not None
        assert db.execute("SELECT COUNT(*) FROM history_source_lines").fetchone() == (
            5,
        )
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_conflicting_import_rolls_back_without_removing_originals(project):
    """Roll back a conflicting import while preserving the original files."""
    initialize(project)
    history = History(project, "project")
    reader = ChatTranscriptReader(project)
    a, b = reader.legacy_path("test"), reader.path("test")
    first = message("test", "same", "original")
    seed(a, first)
    seed(b, message("test", "same", "different"))
    with pytest.raises(MaintenanceError, match="history_identity_conflict"):
        migrate(history, apply=True)
    assert a.is_file() and b.is_file()
    seed(b, first)
    migrate(history, apply=True)
    assert reader.messages("test") == [first]
    late = message("late", "one", "received after publication")
    seed(reader.path("late"), late)
    assert any(
        error == "history_migration_required" for _, _, error in reader.validate_rows()
    )
    with pytest.raises(MaintenanceError, match="history_migration_required"):
        reader.messages("late")
    migrate(history, apply=True)
    assert all(error is None for _, _, error in reader.validate_rows())
    assert reader.messages("late") == [late]


def test_detached_runtime_preserves_early_failure_output(tmp_path):
    """Keep bounded bootstrap diagnostics in SQL even if serve cannot be imported."""
    import argparse
    from types import SimpleNamespace

    from pf_runtime.service import command_start

    from processforge_core.history.output import CHUNK, tail

    workplace = tmp_path / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: startup-errors}\n", encoding="utf-8"
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "processforge.py").write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'bootstrap')\n"
        "sys.stderr.buffer.write(b'x' * 200000 + b'early failure')\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    core = SimpleNamespace(ROOT=tmp_path, resolve_workplace_root=Path)
    with pytest.raises(SystemExit, match="runtime exited during startup with code 7"):
        command_start(argparse.Namespace(workplace=str(workplace), timeout=10), core)
    owner = History(workplace, "workplace")
    assert tail(owner, "runtime/stdout", CHUNK) == b"bootstrap"
    error = tail(owner, "runtime/stderr", CHUNK * 2)
    assert len(error) == CHUNK and error.endswith(b"early failure")


def test_binary_runtime_and_worker_output_survives_cutover(project, tmp_path):
    """Retain binary Runtime and worker output across cutover."""
    import sys

    from processforge_core.history.output import archive_attempt, detached_output, tail

    workplace = tmp_path / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: stable-workplace\n", encoding="utf-8"
    )
    initialize(project, workplace)
    source = workplace / "runtime/pf-runtime/logs/runtime.stderr.log"
    source.parent.mkdir(parents=True)
    data = b"\x00\xff" * 80000
    source.write_bytes(data)
    local = History(workplace, "workplace")
    migrate(local, apply=True, host=host_for(project, workplace))
    with detached_output(local):
        sys.stderr.buffer.write(b"more\n")
        print("ответ", flush=True)
    assert tail(local, "runtime/stderr", len(data) + 10) == data + b"more\n"
    assert tail(local, "runtime/stdout", 100) == "ответ\n".encode()
    assert not source.exists()
    history = History(project, "project")
    attempt = history.directory / "runtime/agent-runs/run/task/attempts/2"
    attempt.mkdir(parents=True)
    fixture = attempt / "stdout.log"
    fixture.write_bytes(data)
    archive_attempt(history, "run", "task", 2)
    archive_attempt(history, "run", "task", 2)
    stream = fixture.relative_to(history.directory).as_posix()
    assert tail(history, stream, 1000000) == data
    assert fixture.read_bytes() == data
    assert tail(local, stream, 1000000) == b""


def test_project_diagnostics_survive_migration_and_use_the_configured_quota(
    project, tmp_path, monkeypatch
):
    """Keep project diagnostics intact and enforce the configured quota."""
    from processforge_core import diagnostics
    from processforge_core.history.diagnostic import DiagnosticSink

    initialize(project)
    history = History(project, "project")
    old = history.directory / "runtime/diagnostics/diagnostics.jsonl"
    record = {
        "timestamp": "2026-01-01T00:00:00Z",
        "identity": {"run_id": "test-run"},
        "code": "old",
    }
    clock = diagnostics._epoch(record["timestamp"])
    monkeypatch.setattr(diagnostics.time, "time", lambda: clock)
    seed(old, record)
    migrate(history, apply=True)
    assert not old.exists()
    limits = {
        **diagnostics.DEFAULTS,
        "file_bytes": len(diagnostics.encode(record)) + 1,
        "files": 2,
    }
    sink = DiagnosticSink(project, limits)
    sink({**record, "code": "A"})
    bundle = tmp_path / "first.json"
    diagnostics.export_bundle(project, bundle, run_id="test-run")
    assert {row["code"] for row in json.loads(bundle.read_bytes())["records"]} == {
        "old",
        "A",
    }
    sink({**record, "code": "B"})
    bundle = tmp_path / "second.json"
    diagnostics.export_bundle(project, bundle, run_id="test-run")
    assert {row["code"] for row in json.loads(bundle.read_bytes())["records"]} == {
        "A",
        "B",
    }
    assert not old.exists()


def test_large_session_paging_uses_scoped_sql_indexes(project):
    """Page a large session using its scoped SQL indexes."""
    initialize(project)
    history = History(project, "project")
    with history.connection(write=True) as db:
        assert db is not None
        row = message("busy", "id", "body")
        db.executemany(
            "INSERT INTO history_records(kind,stream,position,item_id,role,record) VALUES('chat','busy',?,?,'assistant',?)",
            (
                (i, str(i), json.dumps({**row, "message_id": str(i)}))
                for i in range(1, 100001)
            ),
        )
        plan = list(
            db.execute(
                "EXPLAIN QUERY PLAN SELECT record FROM history_records WHERE kind='chat' AND stream=? AND role=? ORDER BY position DESC LIMIT 3",
                ("busy", "assistant"),
            )
        )
        assert any("history_roles" in part[-1] for part in plan)
    reader = ChatTranscriptReader(project)
    rows, cursor = reader.page("busy", {"assistant"}, "90000", 2)
    assert [r["message_id"] for r in rows] == ["89998", "89999"] and cursor == "89998"


def _offline_workplace_host(workplace):
    from processforge_core.composition import build_storage_migration_host

    device = workplace.parent / "unused-device.yaml"
    return build_storage_migration_host(
        workplace_root=workplace,
        project_root=None,
        device_config_path=device,
        configuration=build_configuration_provider(
            device_config_path=device, workplace_root=workplace
        ),
        offline_confirmed=True,
    )


def _occupy_retirement_during_import(workplace, destination):
    from processforge_core.history import registry_checkpoint

    def interrupt(*args):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"occupied")
        raise OSError("interrupted before registry checkpoint")

    with (
        patch.object(registry_checkpoint, "bind", side_effect=interrupt),
        pytest.raises(OSError, match="before registry checkpoint"),
    ):
        migrate(
            History(workplace, "workplace"),
            apply=True,
            host=_offline_workplace_host(workplace),
        )


@pytest.mark.parametrize("registered", [False, True], ids=["no-host", "legacy-host"])
def test_workplace_ledger_migration_verifies_and_resumes(project, registered):
    """Verify and resume the real Workplace Ledger migration."""
    workplace = project.parent / "workplace"
    workplace.mkdir()
    manifest = workplace / "workplace.yaml"
    manifest.write_text("workplace: {id: ledger-workplace}\n", encoding="utf-8")
    manifest_bytes = manifest.read_bytes()
    registry = HostRegistry(workplace)
    if registered:
        routes = [{"project_root": str(project), "project_id": "fresh-owner"}]
        sessions = {"registered-session": {"agent_id": "registered-agent"}}
        registry.selector.parent.mkdir(parents=True)
        registry.selector.write_text(
            json.dumps({"projects": routes, "sessions": sessions}), encoding="utf-8"
        )
    else:
        routes, sessions = [], {}
    source = workplace / "runtime/agent-ledger/sessions.ndjson"
    records = [
        {
            "schema_version": 1,
            "event": event,
            "agent_id": "stable-agent",
            "session_id": "ledger-session",
            "recorded_at": timestamp,
        }
        for event, timestamp in [
            ("agent.checked_in", "2026-01-01T10:00:00Z"),
            ("agent.checked_out", "2026-01-01T10:01:00Z"),
        ]
    ]
    original = seed(source, *records)
    presence = workplace / "runtime/agent-presence/stable-agent.json"
    presence.parent.mkdir(parents=True)
    presence.write_bytes(b'{"agent_id":"stable-agent","session_id":"ledger-session"}')
    original_presence = presence.read_bytes()
    relative = source.relative_to(workplace)
    evidence = workplace / "maintenance/history-v1"
    retired = evidence / "retired" / relative
    digest = hashlib.sha256(original).hexdigest()

    def run(*options):
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools/migrate-storage.py"),
                "--workplace-root",
                str(workplace),
                "--device-config",
                str(project.parent / "unused-device.yaml"),
                "--history",
                "workplace",
                "--json",
                *options,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.stdout, result.stderr
        return result.returncode, json.loads(result.stdout)

    code, report = run("--inspect")
    assert code == 0 and report["status"] == "migration_required"
    code, report = run("--apply")
    assert code == 1 and "storage_offline_confirmation_required" in json.dumps(report)
    assert not registry.path.exists()
    assert source.read_bytes() == original
    if not registered:
        with pytest.raises(ValueError, match="missing host registry"):
            History(workplace, "workplace").append("ledger", "", records[0])
        witness = registry.directory / "registration-established.json"
        witness.parent.mkdir(parents=True, exist_ok=True)
        witness.write_bytes(b"{}")
        code, report = run("--apply", "--offline-confirmed")
        assert code == 1 and report["error"]["code"] == "storage_operation_failed"
        assert not registry.path.exists()
        assert witness.read_bytes() == b"{}"
        assert source.read_bytes() == original
        witness.unlink()

    # Block retirement after the SQL import. A resume must keep the original
    # store and row identities and finish using the already-committed import.
    _occupy_retirement_during_import(workplace, retired)
    code, report = run("--apply", "--offline-confirmed")
    assert code == 1 and "history_retirement_conflict" in json.dumps(report), report
    assert source.read_bytes() == original
    assert (evidence / "originals" / digest).read_bytes() == original
    identity = registry.witness.read_bytes()
    with closing(sqlite3.connect(registry.path)) as store:
        before = store.execute(
            "SELECT seq,record FROM history_records WHERE kind='ledger' ORDER BY position"
        ).fetchall()
    assert [json.loads(payload) for _, payload in before] == records

    retired.unlink()
    for mode in ("--resume", "--apply"):
        code, report = run(mode, "--offline-confirmed")
        assert code == 0, report
        assert (report["status"], report["records"]) == ("ready", 2)
        assert registry.witness.read_bytes() == identity
    assert list(History(workplace, "workplace").entries("ledger")) == records
    with closing(sqlite3.connect(registry.path)) as store:
        assert (
            store.execute(
                "SELECT seq,record FROM history_records WHERE kind='ledger' ORDER BY position"
            ).fetchall()
            == before
        )
        assert store.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    state = registry.snapshot(sessions=True)
    assert state["projects"] == routes
    assert state["sessions"] == sessions
    assert not source.exists()
    assert retired.read_bytes() == original
    assert presence.read_bytes() == original_presence
    assert manifest.read_bytes() == manifest_bytes


def test_workplace_ledger_resume_after_host_selector_publication(project):
    """Resume a Ledger upgrade after publishing its host selector."""
    from processforge_core.runtime.execution_admission import ExecutionAdmission
    from processforge_core.runtime_service_state import RuntimeServiceStateWriter

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: ledger-resume}\n", encoding="utf-8"
    )
    registry = HostRegistry(workplace)
    source = workplace / "runtime/agent-ledger/sessions.ndjson"
    rows = [
        {"session_id": "first", "event": "agent.checked_in"},
        {"session_id": "second", "event": "agent.checked_out"},
    ]
    original = seed(source, *rows)
    write = RuntimeServiceStateWriter.write_text

    def interrupt(writer, path, text):
        write(writer, path, text)
        if path == registry.selector:
            raise OSError("interrupted after selector publication")

    with (
        ExecutionAdmission().workplace(workplace),
        patch.object(RuntimeServiceStateWriter, "write_text", interrupt),
        pytest.raises(OSError, match="after selector publication"),
    ):
        registry.ensure(legacy_ledger_migration=True)
    identity = registry.witness.read_bytes()
    assert json.loads(registry.selector.read_bytes())[1] == identity.decode("ascii")
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT published FROM host_control").fetchone() == (0,)
    assert source.read_bytes() == original
    trusted_host = workplace.parent / "verified-host.sqlite3"
    shutil.copy2(registry.path, trusted_host)
    command = [
        sys.executable,
        str(ROOT / "tools/migrate-storage.py"),
        "--workplace-root",
        str(workplace),
        "--device-config",
        str(project.parent / "unused-device.yaml"),
        "--history",
        "workplace",
        "--resume",
        "--offline-confirmed",
        "--json",
    ]
    for _ in range(2):
        refused = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert refused.returncode == 1
        assert json.loads(refused.stdout)["error"]["code"] == "history_backup_invalid"
        assert source.read_bytes() == original
    command.extend(
        [
            "--verified-host-backup",
            str(trusted_host),
            "--verified-journal-backup",
            str(_journal_backup(workplace, source)),
        ]
    )
    for _ in range(2):
        completed = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert json.loads(completed.stdout)["status"] == "ready"
        assert registry.witness.read_bytes() == identity
        assert list(History(workplace, "workplace").entries("ledger")) == rows
    backup = (
        workplace
        / "maintenance/history-v1/originals"
        / hashlib.sha256(original).hexdigest()
    )
    retired = (
        workplace / "maintenance/history-v1/retired" / source.relative_to(workplace)
    )
    assert backup.read_bytes() == retired.read_bytes() == original
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT published FROM host_control").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def _journal_backup(workplace, *journals):
    root = workplace.parent / "original-workplace"
    root.mkdir()
    shutil.copy2(workplace / "workplace.yaml", root / "workplace.yaml")
    for path in journals:
        copy = root / path.relative_to(workplace)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, copy)
    return root


def _workplace_history_command(workplace, action, *options):
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/migrate-storage.py"),
            "--workplace-root",
            str(workplace),
            "--device-config",
            str(workplace.parent / "unused-device.yaml"),
            "--history",
            "workplace",
            action,
            "--offline-confirmed",
            "--json",
            *options,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("before_retirement", "registry_state", "backup_fault"),
    [
        (True, "missing", None),
        (False, "missing", None),
        (False, "stale", None),
        (True, "stale", None),
        (False, "exact", "missing"),
        (False, "exact", "corrupt"),
        (False, "exact", "retired-missing"),
        (False, "stale-unpublished", None),
        (False, "stale-unselected", None),
    ],
)
def test_workplace_resume_requires_registry_at_import_checkpoint(
    project, before_retirement, registry_state, backup_fault
):
    """Require the registry at the retained import checkpoint."""
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: host-lost}\n", encoding="utf-8"
    )
    registry = HostRegistry(workplace)
    resource = workplace / "runtime/events/events.ndjson"
    resource_row = {"event_id": "resource-history", "event_type": "fixture"}
    resource_bytes = seed(resource, resource_row)
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    ledger_row = {"session_id": "retained", "event": "agent.checked_in"}
    ledger_bytes = seed(ledger, ledger_row)
    evidence = workplace / "maintenance/history-v1"
    retired_resource = evidence / "retired" / resource.relative_to(workplace)
    retired_ledger = evidence / "retired" / ledger.relative_to(workplace)
    occupied = retired_resource if before_retirement else retired_ledger
    earlier = registry.directory.with_name("before-history-registry")
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
        if registry_state.startswith("stale"):
            shutil.copytree(registry.directory, earlier)
        registry.merge({"sessions": {"kept": {"agent_id": "stable-agent"}}})

    _occupy_retirement_during_import(workplace, occupied)
    interrupted = _workplace_history_command(workplace, "--apply")
    assert interrupted.returncode == 1
    assert (
        json.loads(interrupted.stdout)["error"]["code"] == "history_retirement_conflict"
    )
    occupied.unlink()
    resource_copy = evidence / "originals" / hashlib.sha256(resource_bytes).hexdigest()
    resource_location = resource if before_retirement else retired_resource
    assert (
        resource_copy.read_bytes() == resource_location.read_bytes() == resource_bytes
    )
    identity = registry.witness.read_bytes()
    saved_registry = registry.directory.with_name("saved-host-registry")
    if registry_state != "exact":
        registry.directory.rename(saved_registry)
    if registry_state.startswith("stale"):
        earlier.rename(registry.directory)
        assert registry.witness.read_bytes() == identity
    if registry_state in {"stale-unpublished", "stale-unselected"}:
        with closing(sqlite3.connect(registry.path)) as db, db:
            db.execute("UPDATE host_control SET published=0")
    if registry_state == "stale-unselected":
        registry.selector.unlink()
    if backup_fault == "missing":
        resource_copy.unlink()
    elif backup_fault == "corrupt":
        resource_copy.write_bytes(b"damaged")
    elif backup_fault == "retired-missing":
        retired_resource.unlink()

    expected_error = (
        "history_workplace_registry_missing"
        if registry_state == "missing"
        else "history_backup_invalid"
    )
    for _ in range(2):
        refused = _workplace_history_command(workplace, "--resume")
        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert json.loads(refused.stdout)["error"]["code"] == expected_error
        assert ledger.read_bytes() == ledger_bytes
        if backup_fault == "retired-missing":
            assert not resource_location.exists()
        else:
            assert resource_location.read_bytes() == resource_bytes
        if registry_state in {"stale-unpublished", "stale-unselected"}:
            with closing(sqlite3.connect(registry.path)) as db:
                assert db.execute("SELECT published FROM host_control").fetchone() == (
                    0,
                )
            assert registry.selector.exists() == (registry_state == "stale-unpublished")
    if registry_state.startswith("stale"):
        registry.directory.rename(earlier)
    if registry_state == "missing":
        assert not registry.directory.exists()
    if registry_state != "exact":
        saved_registry.rename(registry.directory)
    if backup_fault == "retired-missing":
        retired_resource.write_bytes(resource_bytes)
    elif backup_fault:
        resource_copy.write_bytes(resource_bytes)

    for _ in range(2):
        resumed = _workplace_history_command(workplace, "--resume")
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        report = json.loads(resumed.stdout)
        assert (report["status"], report["records"]) == ("ready", 2)
    assert registry.witness.read_bytes() == identity
    assert registry.snapshot(sessions=True)["sessions"] == {
        "kept": {"agent_id": "stable-agent"}
    }
    history = History(workplace, "workplace")
    assert list(history.entries("resource")) == [resource_row]
    assert list(history.entries("ledger")) == [ledger_row]
    assert resource_copy.read_bytes() == retired_resource.read_bytes() == resource_bytes
    assert retired_ledger.read_bytes() == ledger_bytes


@pytest.mark.parametrize(
    ("cut", "restore"),
    [
        ("receipt-publication", "exact"),
        ("receipt-publication", "earlier"),
        ("receipt-publication", "missing"),
        ("preparation", "exact"),
        ("preparation", "earlier"),
        ("source-backup", "exact"),
    ],
)
def test_workplace_resume_before_history_transaction_commits(project, cut, restore):
    """Resume before an interrupted history transaction commits."""
    from processforge_core.database import DatabaseError
    from processforge_core.history import migration, registry_checkpoint
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: resume}\n", encoding="utf-8"
    )
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    source = seed(ledger, record)
    registry = HostRegistry(workplace)
    earlier = workplace.parent / "earlier-host"
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
        if restore == "earlier":
            shutil.copytree(registry.directory, earlier)
        registry.merge({"sessions": {"kept": {"agent_id": "stable-agent"}}})

    backup = migration._backup
    publish = registry_checkpoint.publish_immutable_bytes

    def interrupt_publication(path, data):
        if cut == "receipt-publication" and path.name == "registry-checkpoint":
            raise OSError("interrupted during import")
        publish(path, data)
        if cut == "preparation" and path.name == "registry-preparation":
            raise OSError("interrupted during import")

    def stop_after_backup(path, directory):
        backup(path, directory)
        raise OSError("interrupted during import")

    fault = (
        patch.object(
            registry_checkpoint,
            "publish_immutable_bytes",
            side_effect=interrupt_publication,
        )
        if cut != "source-backup"
        else patch.object(migration, "_backup", side_effect=stop_after_backup)
    )
    error, message = {
        "preparation": (ValueError, "database_io_failed"),
        "receipt-publication": (OSError, "interrupted during import"),
        "source-backup": (DatabaseError, "database_io_failed"),
    }[cut]
    with fault, pytest.raises(error, match=message):
        migrate(
            History(workplace, "workplace"),
            apply=True,
            host=host_for(project, workplace),
        )
    assert ledger.read_bytes() == source
    receipt = workplace / "maintenance/history-v1/registry-checkpoint"
    preparation = receipt.with_name("registry-preparation")
    proof = preparation.read_bytes()
    assert receipt.exists() == (cut == "source-backup")
    with registry._open(registry._marker()) as con:
        token = registry_checkpoint._token(con)
    assert token == (None if cut == "preparation" else proof.decode("ascii"))
    if restore != "exact":
        saved = workplace.parent / "complete-host"
        registry.directory.rename(saved)
        if restore == "earlier":
            earlier.rename(registry.directory)
        for _ in range(2):
            rejected = _workplace_history_command(workplace, "--resume")
            assert rejected.returncode == 1, rejected.stdout
            assert json.loads(rejected.stdout)["error"]["code"] == (
                "history_workplace_registry_missing"
                if restore == "missing"
                else "history_backup_invalid"
            )
            assert preparation.read_bytes() == proof
            assert not receipt.exists()
            assert ledger.read_bytes() == source
        if restore == "earlier":
            registry.directory.rename(earlier)
        saved.rename(registry.directory)
    for _ in range(2):
        resumed = _workplace_history_command(workplace, "--resume")
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
        assert json.loads(resumed.stdout)["records"] == 1
    assert receipt.read_bytes() == proof
    assert preparation.read_bytes() == proof
    with registry._open(registry._marker()) as con:
        assert registry_checkpoint._token(con) == proof.decode("ascii")
    assert list(History(workplace, "workplace").entries("ledger")) == [record]
    assert registry.snapshot(sessions=True)["sessions"] == {
        "kept": {"agent_id": "stable-agent"}
    }


@pytest.mark.parametrize("published", [2, None])
def test_workplace_resume_refuses_invalid_registry_publication(project, published):
    """Refuse resume with an invalid Workplace registry publication."""
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: host-publication}\n", encoding="utf-8"
    )
    registry = HostRegistry(workplace)
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    original = seed(ledger, {"session_id": "kept", "event": "agent.checked_in"})
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
    identity = registry.witness.read_bytes()
    expected = None if published is None else (published,)
    with closing(sqlite3.connect(registry.path)) as db, db:
        if published is None:
            db.execute("DELETE FROM host_control WHERE singleton=1")
        else:
            assert expected is not None
            db.execute(
                "UPDATE host_control SET published=? WHERE singleton=1", expected
            )

    refused = _workplace_history_command(workplace, "--resume")
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert (
        json.loads(refused.stdout)["error"]["code"]
        == "history_workplace_registry_incomplete"
    )
    assert registry.witness.read_bytes() == identity
    assert ledger.read_bytes() == original
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT published FROM host_control").fetchone() == expected


@pytest.mark.parametrize("change", ["missing", "replaced"])
@pytest.mark.parametrize("lose_file_inventory", [False, True])
def test_workplace_resume_checks_source_backed_up_before_sql_commit(
    project, change, lose_file_inventory
):
    """Verify the retained source backup before committing SQL changes."""
    from processforge_core.database import DatabaseError
    from processforge_core.history import migration
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: saved-input}\n", encoding="utf-8"
    )
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    original = seed(ledger, record)
    registry = HostRegistry(workplace)
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
        registry.merge({"sessions": {"kept": {"agent_id": "stable-agent"}}})
    backup = migration._backup

    def interrupt(source, directory):
        backup(source, directory)
        raise OSError("interrupted after original")

    with (
        patch.object(migration, "_backup", side_effect=interrupt),
        pytest.raises(DatabaseError),
    ):
        migrate(
            History(workplace, "workplace"),
            apply=True,
            host=host_for(project, workplace),
        )
    if change == "missing":
        ledger.unlink()
    else:
        seed(ledger, {"session_id": "other", "event": "agent.checked_out"})
    archive = workplace / "maintenance/history-v1"
    if lose_file_inventory:
        (archive / "initial-source-set").unlink()
    with pytest.raises(MaintenanceError, match="history_backup_invalid"):
        migrate(History(workplace, "workplace"), apply=False)
    for _ in range(2):
        refused = _workplace_history_command(workplace, "--resume")
        assert refused.returncode == 1
        assert json.loads(refused.stdout)["error"]["code"] == "history_backup_invalid"
        assert not (archive / "retired" / ledger.relative_to(workplace)).exists()
        assert (
            archive / "originals" / hashlib.sha256(original).hexdigest()
        ).read_bytes() == original
    ledger.write_bytes(original)
    for _ in range(2):
        resumed = _workplace_history_command(workplace, "--resume")
        assert resumed.returncode == 0, resumed.stdout
        assert json.loads(resumed.stdout)["records"] == 1
    assert list(History(workplace, "workplace").entries("ledger")) == [record]
    assert registry.snapshot(sessions=True)["sessions"] == {
        "kept": {"agent_id": "stable-agent"}
    }


@pytest.mark.parametrize("has_original", [False, True])
def test_legacy_uncommitted_host_needs_an_independent_matching_copy(
    project, has_original
):
    """Require an independent matching copy for an uncommitted legacy host."""
    from processforge_core.history.migration import _backup
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: legacy-host}\n", encoding="utf-8"
    )
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    original = seed(ledger, record)
    registry = HostRegistry(workplace)
    early, exact = (
        workplace.parent / name for name in ("early.sqlite3", "exact.sqlite3")
    )
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
        shutil.copy2(registry.path, early)
        registry.merge({"sessions": {"kept": {"agent_id": "stable-agent"}}})
        shutil.copy2(registry.path, exact)
    bundle = workplace / "maintenance/history-v1"
    if has_original:
        _backup(ledger, bundle / "originals")
    journals = _journal_backup(workplace, ledger)
    for options in (
        (),
        ("--verified-host-backup", str(early)),
        ("--verified-host-backup", str(registry.path)),
    ):
        refused = _workplace_history_command(workplace, "--resume", *options)
        assert refused.returncode == 1
        failure = json.loads(refused.stdout)
        assert failure["error"]["code"] == "history_backup_invalid"
        recovery = failure["remediation"]
        assert recovery["target"] == {"scope": "workplace", "kind": "history"}
        assert recovery["title"] and "--verified-host-backup" in recovery["description"]
        assert recovery["next_action"]["arguments"] == [
            "--history",
            "workplace",
            "--inspect",
        ]
        assert recovery["next_action"]["read_only"] is True
        assert json.dumps(str(workplace))[1:-1] not in json.dumps(recovery)
        assert not (bundle / "registry-checkpoint").exists()
        assert ledger.read_bytes() == original
    incomplete = _workplace_history_command(
        workplace, "--resume", "--verified-host-backup", str(exact)
    )
    assert incomplete.returncode == 1
    result = json.loads(incomplete.stdout)
    assert result["error"]["code"] == "history_source_inventory_required"
    assert "--verified-journal-backup" in result["remediation"]["description"]
    for _ in range(2):
        completed = _workplace_history_command(
            workplace,
            "--resume",
            "--verified-host-backup",
            str(exact),
            "--verified-journal-backup",
            str(journals),
        )
        assert completed.returncode == 0, completed.stdout
        assert json.loads(completed.stdout)["records"] == 1
    assert list(History(workplace, "workplace").entries("ledger")) == [record]
    assert registry.snapshot(sessions=True)["sessions"] == {
        "kept": {"agent_id": "stable-agent"}
    }


@pytest.mark.parametrize("change", ["missing", "replacement", "swapped", "same-bytes"])
def test_legacy_first_source_copy_requires_the_entire_original_path_mapping(
    project, change
):
    """Require the first copy to preserve the entire original path mapping."""
    from processforge_core.history.migration import _backup
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: journal-backup}\n", encoding="utf-8"
    )
    resource = workplace / "runtime/events/events.ndjson"
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    events = [
        {"session_id": "kept", "event": event}
        for event in ("agent.checked_in", "agent.checked_out", "agent.checked_in")
    ]
    resource_event = events[0] if change == "same-bytes" else {"event_id": "resource"}
    resource_bytes = seed(resource, resource_event)
    if change == "same-bytes":
        events = [resource_event]
    ledger_bytes = seed(ledger, *events)
    reference = _journal_backup(workplace, resource, ledger)
    registry = HostRegistry(workplace)
    with ExecutionAdmission().workplace(workplace):
        registry.ensure(legacy_ledger_migration=True)
        registry.merge({"sessions": {"kept": {"agent_id": "operator"}}})
    trusted_host = workplace.parent / "host.sqlite3"
    shutil.copy2(registry.path, trusted_host)
    bundle = workplace / "maintenance/history-v1"
    _backup(resource, bundle / "originals")
    if change == "swapped":
        _backup(ledger, bundle / "originals")
        resource.write_bytes(ledger_bytes)
        ledger.write_bytes(resource_bytes)
    elif change == "replacement":
        seed(ledger, {"session_id": "other", "event": "agent.checked_out"})
    else:
        ledger.unlink()
    host = ["--verified-host-backup", str(trusted_host)]
    journals = ["--verified-journal-backup", str(reference)]
    host_digest = hashlib.sha256(registry.path.read_bytes()).digest()
    for options, code in (
        (host, "history_source_inventory_required"),
        (host + journals, "history_backup_invalid"),
    ):
        for _ in range(2):
            rejected = _workplace_history_command(workplace, "--resume", *options)
            assert rejected.returncode == 1
            result = json.loads(rejected.stdout)
            assert result["error"]["code"] == code
            assert result["remediation"]["target"] == {
                "kind": "history",
                "scope": "workplace",
            }
            assert hashlib.sha256(registry.path.read_bytes()).digest() == host_digest
            assert not (bundle / "initial-source-set").exists()
    resource.write_bytes(resource_bytes)
    ledger.write_bytes(ledger_bytes)
    for options in (host + journals, []):
        accepted = _workplace_history_command(workplace, "--resume", *options)
        assert accepted.returncode == 0, accepted.stdout
        assert json.loads(accepted.stdout)["records"] == 1 + len(events)
    history = History(workplace, "workplace")
    assert list(history.entries("ledger")) == events
    assert list(history.entries("resource")) == [resource_event]
    for journal, original in ((resource, resource_bytes), (ledger, ledger_bytes)):
        assert (
            bundle / "retired" / journal.relative_to(workplace)
        ).read_bytes() == original


@pytest.mark.parametrize("existing_host", [False, True])
def test_first_source_receipt_allows_recovery_with_the_exact_host(
    project, existing_host
):
    """Recover through the exact host named by the first source receipt."""
    from processforge_core.history import source_checkpoint
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: first-receipt}\n", encoding="utf-8"
    )
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    original = seed(ledger, record, record)
    registry = HostRegistry(workplace)
    if existing_host:
        with ExecutionAdmission().workplace(workplace):
            registry.ensure(legacy_ledger_migration=True)
            earlier = workplace.parent / "earlier-host"
            shutil.copytree(registry.directory, earlier)
            registry.merge({"sessions": {"kept": {"agent_id": "stable-agent"}}})
    publish = source_checkpoint.publish_initial

    def interrupt(*args):
        publish(*args)
        raise OSError("interrupted after first durable receipt")

    with (
        patch.object(source_checkpoint, "publish_initial", side_effect=interrupt),
        pytest.raises(OSError, match="first durable receipt"),
    ):
        migrate(
            History(workplace, "workplace"),
            apply=True,
            host=_offline_workplace_host(workplace),
        )
    bundle = workplace / "maintenance/history-v1"
    assert (bundle / "initial-source-set").is_file()
    assert not (bundle / "registry-preparation").exists()
    assert not (bundle / "registry-checkpoint").exists()
    inspection = _workplace_history_command(workplace, "--inspect")
    assert inspection.returncode == 0, inspection.stdout
    assert json.loads(inspection.stdout)["status"] == "migration_required"
    if existing_host:
        exact = workplace.parent / "exact-host"
        registry.directory.rename(exact)
        earlier.rename(registry.directory)
        refused = _workplace_history_command(workplace, "--apply")
        assert refused.returncode == 1
        assert json.loads(refused.stdout)["error"]["code"] == "history_backup_invalid"
        assert ledger.read_bytes() == original
        registry.directory.rename(earlier)
        exact.rename(registry.directory)
    for action in ("--resume", "--apply", "--resume"):
        result = _workplace_history_command(workplace, action)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout)["records"] == 2
    assert list(History(workplace, "workplace").entries("ledger")) == [record, record]
    if existing_host:
        assert registry.snapshot(sessions=True)["sessions"] == {
            "kept": {"agent_id": "stable-agent"}
        }


def test_complete_legacy_import_upgrades_from_its_own_receipts(project):
    """Upgrade a complete legacy import using its own retained receipts."""
    from processforge_core.history import registry_checkpoint, source_checkpoint

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: completed}\n", encoding="utf-8"
    )
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    seed(ledger, record, record)
    owner = History(workplace, "workplace")
    with (
        patch.object(source_checkpoint, "publish_initial"),
        patch.object(source_checkpoint, "pin"),
        patch.object(registry_checkpoint, "bind"),
    ):
        assert (
            migrate(owner, apply=True, host=_offline_workplace_host(workplace))[
                "records"
            ]
            == 2
        )
    bundle = workplace / "maintenance/history-v1"
    for action in ("--inspect", "--apply", "--resume", "--resume"):
        outcome = _workplace_history_command(workplace, action)
        assert outcome.returncode == 0, outcome.stdout
        assert json.loads(outcome.stdout)["status"] == "ready"
        assert json.loads(outcome.stdout)["records"] == 2
        assert (bundle / "initial-source-set").is_file() == (action != "--inspect")
    assert list(owner.entries("ledger")) == [record, record]


def test_confirmed_empty_legacy_import_keeps_its_checkpoint(project):
    """Preserve the checkpoint of a confirmed empty legacy import."""
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: empty}\n", encoding="utf-8"
    )
    registry = HostRegistry(workplace)
    with ExecutionAdmission().workplace(workplace):
        registry.ensure()
        registry.merge({"sessions": {"kept": {"agent_id": "operator"}}})
    journals = project.parent / "workplace-backup"
    shutil.copytree(workplace, journals)
    applied = _workplace_history_command(workplace, "--apply")
    assert applied.returncode == 0, applied.stdout
    assert json.loads(applied.stdout)["records"] == 0
    exact = project.parent / "host.sqlite3"
    shutil.copy2(registry.path, exact)
    bindings = [
        "--verified-host-backup",
        str(exact),
        "--verified-journal-backup",
        str(journals),
    ]
    for action, options in (
        ("--resume", bindings),
        ("--resume", []),
        ("--inspect", []),
        ("--apply", []),
    ):
        result = _workplace_history_command(workplace, action, *options)
        assert result.returncode == 0, result.stdout
        report = json.loads(result.stdout)
        assert (report["status"], report["files"], report["records"]) == ("ready", 0, 0)
        assert registry.snapshot(sessions=True)["sessions"] == {
            "kept": {"agent_id": "operator"}
        }
        with registry._open(registry._marker()) as con:
            assert con.execute(
                "SELECT inventory FROM workplace_history_inputs"
            ).fetchone() == ("{}",)
            assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_legacy_checkpoint_mismatch_returns_executable_inspection(project):
    """Expose an actionable inspection for a mismatched legacy checkpoint."""
    from processforge_core.history import registry_checkpoint
    from processforge_core.history.migration import _backup
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: rollback}\n", encoding="utf-8"
    )
    registry = HostRegistry(workplace)
    earlier = project.parent / "earlier.sqlite3"
    with ExecutionAdmission().workplace(workplace):
        registry.ensure()
        shutil.copy2(registry.path, earlier)
        registry.merge({"sessions": {"kept": {"agent_id": "operator"}}})
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    original = seed(ledger, {"session_id": "kept", "event": "agent.checked_in"})
    journals = project.parent / "workplace-backup"
    shutil.copytree(workplace, journals)
    bundle = workplace / "maintenance/history-v1"
    registry_checkpoint.bind(registry, bundle / "registry-checkpoint")
    _backup(ledger, bundle / "originals")
    exact = project.parent / "exact.sqlite3"
    shutil.copy2(registry.path, exact)
    shutil.copy2(earlier, registry.path)
    context = {
        "workplace_root": str(workplace),
        "device_config": str(workplace.parent / "device.yaml"),
        "verified_journal_backup": str(journals),
    }
    for supplied, status in (
        ([], "required"),
        (["--verified-journal-backup", str(journals)], "pending"),
    ):
        rejected = _workplace_history_command(workplace, "--resume", *supplied)
        assert rejected.returncode == 1
        failure = json.loads(rejected.stdout)
        assert failure["error"] == {
            "code": "history_backup_invalid",
            "reason": "host_checkpoint_mismatch",
            "inputs": {
                "host_checkpoint": "mismatch",
                "verified_journal_backup": status,
            },
        }
        action = failure["remediation"]["next_action"]
        assert action["arguments"] == ["--history", "workplace", "--inspect"]
        assert set(action["context_arguments"].values()) == set(context)
        assert (
            failure["remediation"]["operator_action"]
            == "restore_checkpointed_workplace_host"
        )
        assert ledger.read_bytes() == original
    shutil.copy2(exact, registry.path)
    args = [
        value
        for flag, name in action["context_arguments"].items()
        for value in (flag, context[name])
    ]
    accepted = subprocess.run(
        [
            sys.executable,
            str(ROOT / action["entrypoint"]),
            *action["arguments"],
            *args,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert accepted.returncode == 0, accepted.stdout
    assert json.loads(accepted.stdout)["status"] == "migration_required"
    resumed = _workplace_history_command(
        workplace, "--resume", "--verified-journal-backup", str(journals)
    )
    assert resumed.returncode == 0, resumed.stdout
    assert json.loads(resumed.stdout)["records"] == 1
    assert registry.snapshot(sessions=True)["sessions"] == {
        "kept": {"agent_id": "operator"}
    }


def test_legacy_recovery_requires_backups_from_the_same_workplace(project):
    """Require recovery backups from the selected Workplace."""
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    workplace = project.parent / "workplace"
    other = project.parent / "other-workplace"
    for root in (workplace, other):
        root.mkdir()
        (root / "workplace.yaml").write_text(
            "workplace: {id: duplicate}\n", encoding="utf-8"
        )
        with ExecutionAdmission().workplace(root):
            HostRegistry(root).ensure()
        seed(root / "runtime/events/events.ndjson", {"event_id": "resource"})
    registry = HostRegistry(workplace)
    assert HostRegistry(other)._marker() != registry._marker()
    ledger = workplace / "runtime/agent-ledger/sessions.ndjson"
    record = {"session_id": "kept", "event": "agent.checked_in"}
    original = seed(ledger, record, record, record)
    trusted = workplace.parent / "complete-workplace"
    shutil.copytree(workplace, trusted)
    host = ["--verified-host-backup", str(HostRegistry(trusted).path)]
    bundle = workplace / "maintenance/history-v1"
    bundle.mkdir(parents=True)
    ledger.unlink()
    for action in ("--inspect", "--apply", "--resume"):
        refused = _workplace_history_command(workplace, action)
        assert refused.returncode == 1
        report = json.loads(refused.stdout)
        assert report["error"]["reason"] == "host_backup_required"
        assert set(report["error"]["inputs"].values()) == {"required"}
        assert set(report["error"]["inputs"]) == {
            "verified_host_backup",
            "verified_journal_backup",
        }
    for journals in (other, trusted, workplace.parent / "missing"):
        for action in ("--inspect", "--resume"):
            refused = _workplace_history_command(
                workplace, action, *host, "--verified-journal-backup", str(journals)
            )
            assert refused.returncode == 1, refused.stdout
            report = json.loads(refused.stdout)
            assert report["error"]["reason"] == "journal_backup_invalid"
            assert report["error"]["inputs"] == {
                "verified_host_backup": "verified",
                "verified_journal_backup": "invalid",
            }
            args = report["remediation"]["next_action"]["context_arguments"]
            assert args["--verified-host-backup"] == "verified_host_backup"
            assert args["--verified-journal-backup"] == "verified_journal_backup"
            assert list(bundle.iterdir()) == []
    ledger.write_bytes(original)
    both = [*host, "--verified-journal-backup", str(trusted)]
    checked = _workplace_history_command(workplace, "--inspect", *both)
    assert checked.returncode == 0, checked.stdout
    assert json.loads(checked.stdout)["status"] == "migration_required"
    assert list(bundle.iterdir()) == []
    recovered = _workplace_history_command(workplace, "--resume", *both)
    assert recovered.returncode == 0, recovered.stdout
    assert json.loads(recovered.stdout)["records"] == 4
    assert list(History(workplace, "workplace").entries("ledger")) == [record] * 3


def test_workplace_upgrade_preserves_accounting_and_raw_receipts_across_retries(
    project, tmp_path
):
    """Preserve accounting and raw receipt data across repeated upgrades."""
    workplace = tmp_path / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: stable-workplace\n", encoding="utf-8"
    )
    initialize(project, workplace)
    history = History(workplace, "workplace")
    accounting = WorkplaceAccounting.discover(project, workplace)
    origin = accounting.ensure_identity()
    legacy = accounting.legacy_database
    SQLiteAccountingRepository(legacy)
    with closing(sqlite3.connect(legacy)) as store, store:
        store.execute(
            "INSERT INTO source_cursors VALUES(?,?,?,?)",
            (origin, "fixture", 9, '{"position":700}'),
        )
    host = host_for(project, workplace)
    raw = target_for(host, "raw", "workplace").target
    with RawHookJournal.connection(raw, writable=True) as store:
        RawHookJournal._accept(
            store,
            raw,
            {
                "raw_event_id": "local1",
                "raw_payload_hash": "hash",
                "provider": "codex",
                "adapter": "fixture",
                "received_at": "2026-01-01",
                "payload": "saved-body",
            },
            retain_raw=True,
        )
    registry = HostRegistry(workplace)
    registry.selector.parent.mkdir(parents=True, exist_ok=True)
    registry.selector.write_text(
        json.dumps({"sessions": {}, "projects": []}), encoding="utf-8"
    )
    seed(
        workplace / "runtime/agent-ledger/sessions.ndjson",
        {"event": "agent.checked_in"},
    )
    seed(workplace / "runtime/events/events.ndjson", {"event_id": "workplace-resource"})
    with pytest.raises(MaintenanceError, match="history_migration_required"):
        history.append("operator", "", {"message": "later"})
    assert migrate(history, apply=True, host=host)["native_records"] >= 3
    assert migrate(history, apply=True, host=host)["status"] == "ready"
    assert list(history.entries("ledger")) == [{"event": "agent.checked_in"}]
    history.append("operator", "", {"message": "later"})
    with history.connection() as workplace_db:
        assert workplace_db is not None
        assert workplace_db.execute("PRAGMA database_list").fetchone()[2] == str(
            HostRegistry(workplace).path
        )
        assert workplace_db.execute(
            "SELECT revision,payload FROM source_cursors"
        ).fetchone() == (9, '{"position":700}')
        assert workplace_db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (1,)
        assert (
            "saved-body"
            not in workplace_db.execute("SELECT record FROM raw_events").fetchone()[0]
        )
        assert workplace_db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with RawHookJournal.connection(raw, storage_host=host) as store:
        assert (
            Path(store.execute("PRAGMA database_list").fetchone()[2])
            == accounting.database
        )
    with pytest.raises(SchemaVersionError):
        SQLiteAccountingRepository(legacy)
    with closing(sqlite3.connect(raw)) as store:
        assert store.execute("PRAGMA user_version").fetchone() == (2,)
    service = accounting.service(create=False)
    assert service is not None
    service.repository.backup(tmp_path / "usage-copy.sqlite3")
    with closing(sqlite3.connect(tmp_path / "usage-copy.sqlite3")) as copied:
        assert copied.execute("SELECT COUNT(*) FROM source_cursors").fetchone() == (1,)
        assert not copied.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('receipts','history_records','host_projects')"
        ).fetchall()
    assert not list(History(project, "project").entries("ledger"))
