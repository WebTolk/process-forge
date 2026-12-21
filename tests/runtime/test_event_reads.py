"""Runtime event summaries retain the allowlist and isolate failed project reads."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pf_native_control as native
import pytest
from pf_runtime import service
from smoke_runtime_scheduler_failure_isolation import pf

from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.configuration import ConfigurationProvider, PFConfig
from processforge_core.maintenance import fresh_project
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.diagnostics import ScopedMaintenanceError
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.health import project_error
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.sqlite_storage import metadata, set_metadata


def _native_capability_notes(log: Path | bytes) -> list[str]:
    """Export bounded typed facts from private stderr, never marked raw text."""
    marker = "PF_NATIVE_CAPABILITY "
    fields: dict[str, dict[str, type]] = {
        "entry_or_platform": {
            "supported_platform": bool,
            "entry_present": bool,
            "publication_present": bool,
        },
        "child_exit": {"returncode": int},
        "job_active_after_wait": {"active": int},
        "job_retired_after_wait": {"active": int},
        "job_retirement_timeout": {},
        "probe_exception": {},
    }
    failure_types = {
        "OSError",
        "FileNotFoundError",
        "PermissionError",
        "NativeControlError",
        "TimeoutExpired",
        "ValueError",
        "AttributeError",
        "SubprocessError",
    }
    try:
        if isinstance(log, bytes):
            raw = log[-65536:]
        else:
            with log.open("rb") as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - 65536))
                raw = stream.read(65536)
    except (OSError, ValueError):
        return []
    notes = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if marker not in line or len(line) > 4096:
            continue
        try:
            value = json.loads(line.split(marker, 1)[1])
        except (ValueError, RecursionError):
            continue
        if not isinstance(value, dict):
            continue
        reason = value.get("reason")
        if not isinstance(reason, str) or reason not in fields:
            continue
        if any(
            type(value.get(key)) is not kind
            or (kind is int and not -(2**31) <= value[key] < 2**32)
            for key, kind in fields[reason].items()
        ):
            continue
        if "active" in fields[reason] and value["active"] < 0:
            continue
        clean: dict[str, object] = {
            "reason": reason,
            **{key: value[key] for key in fields[reason]},
        }
        for key in (
            "active",
            "first_active",
            "observations",
            "root_wait_ms",
            "elapsed_ms",
        ):
            number = value.get(key)
            kinds = (int, float) if key.endswith("_ms") else (int,)
            if (
                isinstance(number, (int, float))
                and type(number) in kinds
                and 0 <= number < 2**32
                and math.isfinite(number)
            ):
                clean[key] = number
        failures = value.get("failures")
        if not isinstance(failures, list) or len(failures) > 4:
            continue
        safe_failures = []
        for failure in failures:
            if not isinstance(failure, dict):
                continue
            name = failure.get("type")
            safe: dict[str, object] = {
                "type": name
                if isinstance(name, str) and name in failure_types
                else "other"
            }
            for key in ("errno", "winerror", "native_line"):
                number = failure.get(key)
                if type(number) is int and -(2**31) <= number < 2**32:
                    safe[key] = number
            safe_failures.append(safe)
        clean["failures"] = safe_failures
        notes.append(marker + json.dumps(clean, sort_keys=True))
        if len(notes) == 8:
            break
    return notes


def test_private_stderr_export_filters_forged_records_and_bounds_notes(
    tmp_path: Path,
) -> None:
    """Filter forged diagnostics and bound notes in a private stderr export."""
    log = tmp_path / "stderr"
    marker = "PF_NATIVE_CAPABILITY "
    valid = {
        "reason": "job_active_after_wait",
        "active": 1,
        "private": "private-path-and-token",
        "failures": [
            {
                "type": "PermissionError",
                "errno": 13,
                "native_function": "private-path-and-token",
                "message": "private-path-and-token",
            }
        ],
    }
    invalid = [
        "private-path-and-token",
        json.dumps({"reason": "private-path-and-token", "failures": []}),
        json.dumps({"reason": "job_active_after_wait", "active": True, "failures": []}),
        json.dumps({"reason": "job_active_after_wait", "active": -1, "failures": []}),
        json.dumps({"reason": "job_retired_after_wait", "active": -1, "failures": []}),
        json.dumps({"reason": ["private-path-and-token"], "failures": []}),
        "[" * 1000,
    ]
    log.write_text("\n".join(marker + value for value in invalid), encoding="utf-8")
    assert _native_capability_notes(log) == []
    log.write_text((marker + json.dumps(valid) + "\n") * 1001, encoding="utf-8")
    notes = _native_capability_notes(log)
    assert len(notes) == 8
    assert all("private-path-and-token" not in note for note in notes)
    assert json.loads(notes[0].removeprefix(marker)) == {
        "reason": "job_active_after_wait",
        "active": 1,
        "failures": [{"type": "PermissionError", "errno": 13}],
    }
    log.write_bytes(b"x" * 100000 + b"\n" + (marker + json.dumps(valid)).encode())
    assert len(_native_capability_notes(log)) == 1
    assert _native_capability_notes(tmp_path / "missing") == []
    retired = {
        "reason": "job_retired_after_wait",
        "active": 0,
        "first_active": 1,
        "observations": 3,
        "root_wait_ms": 10.125,
        "elapsed_ms": 30.25,
        "failures": [],
        "private": "private-path-and-token",
    }
    log.write_text(marker + json.dumps(retired), encoding="utf-8")
    exported = json.loads(_native_capability_notes(log)[0].removeprefix(marker))
    assert exported == {
        key: value for key, value in retired.items() if key != "private"
    }


@pytest.mark.parametrize("failure", [ValueError, OSError, RuntimeError])
def test_diagnostic_output_failure_preserves_capability_refusal(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """Preserve the capability refusal when diagnostic output fails."""

    def refuse_output(*args: object, **kwargs: object) -> None:
        raise failure("private diagnostic output failure")

    monkeypatch.setattr(native.logging.Logger, "warning", refuse_output)
    # An ordinary import has no executable entry; no authority is fabricated.
    assert native._ENTRY is None
    assert native.supports_owned_execution() is False


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_diagnostic_output_does_not_swallow_process_signals(
    monkeypatch: pytest.MonkeyPatch, signal: type[BaseException]
) -> None:
    """Allow process interruption to propagate through diagnostic output."""

    def interrupt_output(*args: object, **kwargs: object) -> None:
        raise signal()

    monkeypatch.setattr(native.logging.Logger, "warning", interrupt_output)
    with pytest.raises(signal):
        native._log_owned_execution_refusal("probe_exception")


def test_last_event_isolates_corrupt_project_and_keeps_public_allowlist(
    tmp_path: Path,
) -> None:
    """Isolate a corrupt project while keeping the public event allowlist."""
    roots = [tmp_path / name for name in ("bad", "good", "absent")]
    for project in roots:
        write_yaml_file(
            project / ".pf/process-forge.yaml", {"project": {"id": project.name}}
        )
    bad = roots[0] / ".pf/runtime/events/events.sqlite3"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"corrupt store")
    good = roots[1] / ".pf/runtime/events/events.sqlite3"
    ProcessEventJournal().append(
        good,
        {
            "event_id": "intended",
            "event_type": "fixture.observed",
            "time": "2026-11-16T00:00:00Z",
            "payload": {"private": "must not escape summary"},
        },
    )
    with closing(sqlite3.connect(good)) as connection:
        assert (
            connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        )
    before = {
        p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()
    }
    runtime = SimpleNamespace(workplace_root=None, stop_event=threading.Event())
    outcomes: dict[Path, Exception | None] = {}
    assert service.RuntimeProcess.last_event(
        cast(service.RuntimeProcess, runtime),
        roots,
        {root: root.name for root in roots},
        outcomes,
    ) == {
        "project_id": "good",
        "event_id": "intended",
        "event_type": "fixture.observed",
        "time": "2026-11-16T00:00:00Z",
    }
    failure = outcomes[roots[0]]
    assert failure is not None
    assert project_error("last_event", failure) == "journal_database_error"
    assert outcomes[roots[1]] is None and outcomes[roots[2]] is None
    assert {
        p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()
    } == before


def test_last_event_maintenance_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinguish shared and local refusals from the same document reader."""
    monkeypatch.setenv(
        "LOCALAPPDATA" if os.name == "nt" else "XDG_CONFIG_HOME", str(tmp_path)
    )
    workplace = tmp_path / "workplace"
    write_yaml_file(workplace / "workplace.yaml", {"workplace": {"id": "fixture"}})
    good, bad = tmp_path / "good", tmp_path / "bad"
    provider = ConfigurationProvider.pinned(PFConfig())
    routes = []
    for root in (good, bad):
        root.mkdir()
        assert fresh_project.create_project_storage_root(root)
        write_yaml_file(root / ".pf/process-forge.yaml", {"project": {"id": root.name}})
        assert fresh_project.initialize_project_storage(
            root, workplace, configuration=provider
        )
        routes.append({"project_root": str(root), "project_id": root.name})
    with ExecutionAdmission().workplace(workplace):
        HostRegistry(workplace).merge({"projects": routes})
    journal = ProcessEventRecorder().event_journal_for_project(good, workplace)
    assert journal.append(
        good / ".pf/runtime/events/events.sqlite3", {"event_id": "available"}
    )
    runtime = service.RuntimeProcess(workplace, SimpleNamespace(), interval=1)
    state = runtime.state
    state.update(status="ready", health="ready")

    def observe() -> dict[Path, Exception | None]:
        """Capture real read results alongside the published diagnostics."""
        data: dict[str, Any] = {}
        with patch.object(runtime, "last_event", wraps=runtime.last_event) as read:
            runtime._refresh_status(time.perf_counter(), data)
        read.assert_called_once()
        assert read.call_args is not None
        outcomes: dict[Path, Exception | None] = read.call_args.args[2]
        assert set(outcomes) == {good, bad}
        if any(outcomes.values()):
            assert data["observation_status"] == "partial"
        if outcomes[good] is None:
            assert data["last_event"]["project_id"] == good.name
            assert data["last_event"]["event_id"] == "available"
        else:
            assert data["last_event"] is None
        return outcomes

    def healthy() -> None:
        """Require successful checks for both registered projects."""
        assert observe() == {good: None, bad: None}
        assert state["health"] == "ready" and not state["project_warnings"]
        assert "last_scheduler_error" not in state

    def local(code: str) -> dict[str, str]:
        """Check the only warning against the original project failure."""
        outcomes = observe()
        assert outcomes[good] is None
        error = outcomes[bad]
        assert isinstance(error, ScopedMaintenanceError)
        assert error.origin == "project"
        assert error.code == str(error) == code
        assert state["health"] == "ready" and "last_scheduler_error" not in state
        (warning,) = state["project_warnings"]
        assert warning["project_id"] == bad.name
        assert warning["operation"] == "last_event" and warning["code"] == code
        assert warning["observed_at"] and warning["next_action"]
        return warning.copy()

    def shared() -> None:
        """Check that the shared document blocks both reads before local checks."""
        for error in observe().values():
            assert isinstance(error, ScopedMaintenanceError)
            assert error.origin == "workplace"
            assert error.code == str(error) == "execution_source_invalid"
        assert state["health"] == "degraded"
        assert "last_event_failed" in state["last_scheduler_error"]

    identity = workplace / "data/accounting/identity.json"
    identity.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"origin_id":"fixture"}'
    identity.write_bytes(b"{")
    shared()
    assert not state["project_warnings"]
    identity.write_bytes(original)
    healthy()
    binding = bad / ".pf/data/execution-storage.json"
    saved = binding.read_bytes()
    original_open = Path.open

    def denied(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == protected:
            if missing:
                raise FileNotFoundError(2, "private vanished", str(path))
            raise PermissionError(13, "private denied", str(path))
        return original_open(path, *args, **kwargs)

    manifest = workplace / "workplace.yaml"
    for protected, missing in (
        (manifest, False),
        (identity, False),
        (binding, False),
        (identity, True),
        (binding, True),
    ):
        expected = FileNotFoundError if missing else PermissionError
        with patch.object(Path, "open", denied):
            outcomes = observe()
            if missing:
                owner = ProcessEventRecorder().event_journal_for_project(bad, workplace)
                path = bad / ".pf/runtime/events/events.sqlite3"
                for select in (owner.pending_dispatch, owner.next_dispatch_page):
                    with pytest.raises(FileNotFoundError):
                        select(path)
        error = outcomes[bad]
        assert isinstance(error, expected) and error.errno == (2 if missing else 13)
        assert error.filename == str(protected)
        if protected != binding:
            assert isinstance(outcomes[good], expected)
            assert state["health"] == "degraded" and not state["project_warnings"]
            assert "last_event_failed" in state["last_scheduler_error"]
        else:
            assert outcomes[good] is None and state["health"] == "ready"
            (warning,) = state["project_warnings"]
            assert warning["project_id"] == bad.name
            assert warning["code"] == "last_event_io_failed"
        assert "private denied" not in str(state)
        assert "private vanished" not in str(state)
        if protected == manifest:
            contents = manifest.read_bytes()
            manifest.unlink()
            assert observe() == {good: None, bad: None}
            assert state["health"] == "degraded" and not state["project_warnings"]
            assert "last_event_failed" in state["last_scheduler_error"]
            manifest.write_bytes(contents)
        healthy()

    # Each context reads the accounting ID, then validates it against its owner.
    # Refuse only the second open while an earlier shared fault is still active.
    opens = 0

    def refuse_recheck(path: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        if path == identity:
            opens += 1
            if opens % 2 == 0:
                if missing:
                    raise FileNotFoundError(2, "private recheck", str(path))
                raise PermissionError(13, "private recheck", str(path))
        return original_open(path, *args, **kwargs)

    for missing in (False, True):
        identity.write_bytes(b"{")
        shared()
        identity.write_bytes(original)
        opens = 0
        with patch.object(Path, "open", refuse_recheck):
            outcomes = observe()
        assert opens == 4
        for error in outcomes.values():
            assert isinstance(error, FileNotFoundError if missing else PermissionError)
            assert error.filename == str(identity)
        assert state["health"] == "degraded" and not state["project_warnings"]
        assert "last_event_failed" in state["last_scheduler_error"]
        assert "private recheck" not in str(state)
        healthy()

    # A readable manifest is not evidence that accounting has recovered.
    identity.write_bytes(b"{")
    shared()
    identity.unlink()
    assert observe() == {good: None, bad: None}
    assert state["health"] == "degraded" and not state["project_warnings"]
    identity.write_bytes(original)
    healthy()

    binding.write_bytes(b"{")
    previous = local("execution_source_invalid")
    assert binding.read_bytes() == b"{"

    # Even restoring the binding cannot prove recovery while its check is blocked.
    identity.write_bytes(b"{")
    shared()
    assert state["project_warnings"] == [previous]
    assert identity.read_bytes() == binding.read_bytes() == b"{"
    identity.write_bytes(original)
    previous = local("execution_source_invalid")
    identity.write_bytes(b"{")
    shared()
    binding.write_bytes(saved)
    shared()
    assert state["project_warnings"] == [previous]
    identity.write_bytes(original)
    healthy()

    binding.write_bytes(b"{")
    local("execution_source_invalid")
    parked = binding.rename(tmp_path / "binding.json")
    outcomes = observe()
    failure = outcomes[bad]
    assert isinstance(failure, MaintenanceError)
    assert failure.code == "execution_storage_not_ready"
    assert outcomes[good] is None and state["health"] == "ready"
    (warning,) = state["project_warnings"]
    assert warning["code"] == failure.code and warning["project_id"] == bad.name
    assert not binding.exists()
    binding.write_bytes(saved)
    assert parked.read_bytes() == b"{"
    healthy()

    receipt = bad / ".pf" / fresh_project.RECEIPT
    saved_receipt = receipt.read_bytes()
    document = json.loads(saved_receipt)
    del document["schema_version"]
    receipt.write_text(json.dumps(document), encoding="utf-8")
    local("storage_fresh_receipt_invalid")
    document = json.loads(saved_receipt)
    event = next(item for item in document["domains"] if item["kind"] == "events")
    scope = event.pop("scope")
    broken = json.dumps(document).encode()
    receipt.write_bytes(broken)
    local("storage_fresh_receipt_invalid")
    assert receipt.read_bytes() == broken
    event["scope"] = scope
    document["domains"].append(event)
    receipt.write_text(json.dumps(document), encoding="utf-8")
    local("storage_fresh_target_conflict")
    receipt.write_bytes(saved_receipt)
    healthy()

    document = json.loads(saved_receipt)
    document["workplace"] = str(tmp_path / "other")
    receipt.write_text(json.dumps(document), encoding="utf-8")
    outcomes = observe()
    assert outcomes[good] is None
    conflict = outcomes[bad]
    assert isinstance(conflict, MaintenanceError)
    assert conflict.code == "storage_fresh_target_conflict"
    assert not isinstance(conflict, ScopedMaintenanceError)
    assert state["health"] == "degraded" and not state["project_warnings"]
    receipt.write_bytes(saved_receipt)
    healthy()


def _admit_event(workplace: Path, project: Path, event_id: str) -> dict[str, Any]:
    request = project.parent / (project.name + ".json")
    request.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "event_id": event_id,
                "event_type": "fixture.observed",
                "project_root": str(project),
                "source": {"adapter": "generic", "agent": "event-read-fixture"},
                "payload": {"private": "must not escape the event summary"},
            }
        ),
        encoding="utf-8",
    )
    return json.loads(
        pf(
            "runtime",
            "event",
            "--workplace",
            str(workplace),
            "--input",
            str(request),
            "--json",
        )
    )


def _status(workplace: Path) -> dict[str, Any]:
    return json.loads(pf("runtime", "status", "--workplace", str(workplace), "--json"))


def _check_incomplete_import(
    workplace: Path, bad: Path, good: Path, bad_id: str
) -> None:
    """Keep the bound journal refusal independent of a real presence read failure."""
    journal = bad / ".pf/data/pf.sqlite3"
    pin = bad / ".pf/maintenance/project-initialization.json"
    original_pin = pin.read_bytes()
    with closing(sqlite3.connect(journal)) as db, db:
        assert metadata(db, "migration_state", domain="events") == "ready"
        set_metadata(db, "migration_state", "importing", domain="events")

    accepted = _admit_event(workplace, good, "during-import")
    assert not accepted["duplicate"]
    assert accepted["project_id"] != bad_id
    presence = AgentPresenceReader(workplace).legacy_path("broken-presence")
    presence.parent.mkdir(parents=True, exist_ok=True)
    presence.write_text("{", encoding="utf-8")
    mixed = _status(workplace)
    assert mixed["health"] == "degraded"
    assert mixed["last_scheduler_error"] == "presence: presence_read_failed"
    assert mixed["active_agent_sessions"] is None

    presence.unlink()
    time.sleep(service._STATUS_RETRY)
    local = _status(workplace)
    assert local["health"] == "ready"
    assert "last_scheduler_error" not in local
    for payload in (mixed, local):
        assert payload["status_source"] == "live"
        assert payload["observation_status"] == "partial"
        assert "last_status_error" not in payload
        assert payload["last_event"]["event_id"] == accepted["event_id"]
        assert payload["last_event"]["project_id"] == accepted["project_id"]
        (warning,) = payload["project_warnings"]
        assert warning["project_id"] == bad_id
        assert warning["operation"] == "last_event"
        assert warning["code"] == "journal_migration_incomplete"
        assert warning["observed_at"] and warning["next_action"]
        assert str(bad) not in json.dumps(warning)

    assert pin.read_bytes() == original_pin
    with closing(sqlite3.connect(journal)) as db, db:
        assert metadata(db, "migration_state", domain="events") == "importing"
        set_metadata(db, "migration_state", "ready", domain="events")
    time.sleep(service._STATUS_RETRY)
    restored = _status(workplace)
    assert restored["instance_id"] == local["instance_id"] == mixed["instance_id"]
    assert {row["project_id"] for row in restored["known_projects"]} == {
        bad_id,
        accepted["project_id"],
    }
    assert restored["status_source"] == "live"
    assert restored["observation_status"] == "complete"
    assert restored["health"] == "ready" and not restored["project_warnings"]


def test_fresh_cli_to_runtime_public_status_and_bound_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use real onboarding and IPC; no native, migration or identity guard patches."""
    # Configure only the native logger in these fixture subprocesses, including
    # the real Runtime child. Normal CLI invocations retain silent successes.
    diagnostic_entry = tmp_path / "diagnostic-entry"
    diagnostic_entry.mkdir()
    (diagnostic_entry / "sitecustomize.py").write_text(
        "import logging\n"
        'logger = logging.getLogger("pf_native_control")\n'
        "logger.setLevel(logging.DEBUG)\n"
        "logger.addHandler(logging.StreamHandler())\n"
        "logger.propagate = False\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(diagnostic_entry), os.environ.get("PYTHONPATH", "")]),
    )
    workplace = tmp_path / "workplace"
    pf("workplace-init", "--workplace", str(workplace), "--apply")
    projects = [tmp_path / name for name in ("bad-project", "good-project")]
    for project in projects:
        project.mkdir()
        pf(
            "project-onboard",
            "--project-root",
            str(project),
            "--workplace",
            str(workplace),
            "--type",
            "generic-software-project",
            "--apply",
        )
        pf(
            "project-mode",
            "set",
            "--project-root",
            str(project),
            "--workplace",
            str(workplace),
            "--mode",
            "simple",
        )
    pf(
        "runtime-host",
        "init",
        "--workplace",
        str(workplace),
        "--project-root",
        str(projects[0]),
        "--project-root",
        str(projects[1]),
    )
    started = False
    try:
        pf(
            "runtime",
            "start",
            "--workplace",
            str(workplace),
            "--interval",
            "60",
            "--json",
        )
        started = True
        admitted = [
            _admit_event(workplace, project, project.name + "-event")
            for project in projects
        ]
        status = _status(workplace)
        assert status["health"] == "ready", status
        summary = status["last_event"]
        assert summary["event_id"] == admitted[1]["event_id"]
        assert summary["project_id"] == admitted[1]["project_id"]
        assert set(summary) == {"project_id", "event_id", "event_type", "time"}
        bad = projects[0]
        pin = bad / ".pf/maintenance/project-initialization.json"
        original_pin = pin.read_bytes()
        pins = json.loads(original_pin)
        event_slot = next(slot for slot in pins["domains"] if slot["kind"] == "events")
        event_slot["store_id"] = "f" * 32
        pin.write_text(json.dumps(pins), encoding="utf-8")
        journal = bad / ".pf/data/pf.sqlite3"
        before = (journal.read_bytes(), pin.read_bytes())
        refused = _status(workplace)
        assert refused["health"] == "ready", refused
        assert refused["status_source"] == "live"
        assert refused["observation_status"] == "partial"
        assert "last_status_error" not in refused
        assert "last_scheduler_error" not in refused
        warning = next(
            row
            for row in refused["project_warnings"]
            if row["operation"] == "last_event"
        )
        assert warning["project_id"] == admitted[0]["project_id"]
        assert warning["code"] == "storage_identity_conflict"
        assert warning["observed_at"] and warning["next_action"]
        assert str(bad) not in json.dumps(warning)
        assert refused["last_event"] == summary
        assert "storage_identity_conflict" in str(refused["project_errors"])
        assert (journal.read_bytes(), pin.read_bytes()) == before
        pin.write_bytes(original_pin)
        time.sleep(service._STATUS_RETRY)
        restored = _status(workplace)
        assert restored["observation_status"] == "complete", restored
        assert not restored["project_warnings"]
        assert restored["last_event"] == summary
        _check_incomplete_import(workplace, bad, projects[1], admitted[0]["project_id"])
    except AssertionError as error:
        # Runtime stderr is private. Retain only the native probe allowlist in
        # pytest/JUnit, which the existing CI job uploads even after failure.
        from processforge_core.history.output import tail
        from processforge_core.history.store import History

        log = tail(History(workplace, "workplace"), "runtime/stderr", 65536)
        for note in _native_capability_notes(log):
            error.add_note(note)
        raise
    finally:
        if started:
            pf("runtime", "stop", "--workplace", str(workplace), "--timeout", "30")
