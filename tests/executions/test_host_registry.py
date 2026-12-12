"""Exercise the workplace registry through native worker, observation and recovery paths."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import processforge as core
import pytest
from pf_runtime import host

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.database import SQLiteDriver
from processforge_core.runtime import metrics
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime_service_state import RuntimeServiceStateWriter

from .test_admission import first_start_project as first_start_project
from .test_lifecycle import sql_cli_fixture as sql_cli_fixture
from .test_repository import isolated_path as isolated_path


def seed(registry, routes, count, **extra):
    """Populate a legacy Host registry with session data for import checks."""
    sessions = {
        f"session-{n}": {
            "cache_only": True,
            "project_id": "neighbor",
            "last_seen_at": "2026-01-02",
            "number": n,
        }
        for n in range(count)
    }
    value = {"projects": routes, "sessions": sessions, **extra}
    original = json.dumps(value, separators=(",", ":")).encode()
    registry.selector.parent.mkdir(parents=True, exist_ok=True)
    registry.selector.write_bytes(original)
    return original


@pytest.mark.parametrize(
    ("known", "count"), [(True, 1000), (True, 100000), (False, 100000)]
)
def test_real_worker_and_indexed_read_after_legacy_import(
    sql_cli_fixture, known, count, monkeypatch
):
    """Run a real worker after legacy import and check the indexed lookup."""
    root, repository, args, _driver = sql_cli_fixture
    workplace = root / "wp"
    manifest = workplace / "workplace.yaml"
    write_yaml_file(manifest, {"schema_version": 1})
    write_yaml_file(
        root / ".pf/process-forge.local.yaml",
        {"workplace": {"manifest": str(manifest)}},
    )
    assert core.command_worker_run_prepare(args) == 0
    other = workplace.parent / "neighbor"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    routes = [host.route_project(str(other), workplace, core)]
    if known:
        routes.append(host.route_project(str(root), workplace, core))
    registry = HostRegistry(workplace)
    original = seed(registry, routes, count)
    if count == 100000:
        assert len(original) > 4 * 1024**2
    assert core.command_worker_run_start(args) == 0
    finished = repository.load_latest("run", "task")
    assert finished.phase == "absent" and finished.outcome == "completed"
    assert (root / ".pf/artifacts/report.md").read_text() == "# fixture result"
    identity = json.loads(registry.selector.read_bytes())
    assert identity[0] == "processforge-host-sqlite-v1"
    assert registry.selector.stat().st_size < 128
    assert registry.witness.read_text() == identity[1]
    archive = registry.directory / (
        "legacy-" + hashlib.sha256(original).hexdigest() + "-state.json"
    )
    assert archive.read_bytes() == original
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM host_sessions").fetchone() == (count,)
        assert (
            json.loads(
                db.execute(
                    "SELECT record FROM host_sessions WHERE session_id=?",
                    ("session-0",),
                ).fetchone()[0]
            )["number"]
            == 0
        )
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    statements: list[str] = []
    connect = SQLiteDriver._connect

    def trace(self, *args, **kwargs):
        con = connect(self, *args, **kwargs)
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(SQLiteDriver, "_connect", trace)
    with core._worker_start_admission(root):
        assert ExecutionAdmission.held(root, workplace)
    roots, registration, complete = metrics.registered_projects(workplace)
    assert complete and set(roots) == {root, other}
    assert registration["counts"] == {"projects": 2, "sessions": count}
    assert any("FROM host_projects" in query for query in statements)
    assert not any(
        "FROM host_sessions" in query or "FROM host_captures" in query
        for query in statements
    )
    assert host.load_state(workplace)["sessions"] == {}
    assert len(host.load_state(workplace, sessions=True)["sessions"]) == count


def test_prepared_database_resumes_with_verified_sources_and_preserves_queues(
    first_start_project, monkeypatch
):
    """Resume a prepared registry with verified sources and intact queues."""
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    key = host._pending_conversation_state_key(project, "session", driver)
    meta = {"project_id": driver.project_id(project), "session_id": "session"}
    a = {"raw_event_id": "a", "envelope": {"source_session_id": "session"}}
    b = {"raw_event_id": "b", "envelope": {"source_session_id": "session"}}
    route = host.route_project(str(project), workplace, driver)
    original = seed(
        registry,
        [route],
        20,
        pending_conversation_captures={key: {**meta, "items": {"a": a}}},
        pending_conversation_captures_slot=1,
    )
    split = registry.directory / "pending-conversation-captures-next.json"
    split.write_text(
        json.dumps({key: {**meta, "items": {"a": a, "b": b}}}), encoding="utf-8"
    )
    writer = RuntimeServiceStateWriter.write_text

    def interrupt(self, destination, text):
        if destination == registry.selector:
            raise OSError("fixture stopped before registry selection")
        return writer(self, destination, text)

    with ExecutionAdmission().workplace(workplace):
        with monkeypatch.context() as inject:
            inject.setattr(RuntimeServiceStateWriter, "write_text", interrupt)
            with pytest.raises(OSError, match="stopped before"):
                registry.ensure()
        assert registry.path.is_file() and registry.selector.read_bytes() == original
        assert not metrics.registered_projects(workplace)[2]
        split_data = split.read_bytes()
        split.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="source changed"):
            HostRegistry(workplace).ensure()
        split.write_bytes(split_data)
        HostRegistry(workplace).ensure()
        assert registry.pending(key) == {**meta, "items": {"a": a, "b": b}}
        registry.acknowledge(key, {"a": a})
        assert HostRegistry(workplace).pending(key) == {**meta, "items": {"b": b}}
        registry.put_capture(key, meta, "b", b)
        with pytest.raises(ValueError, match="conflicting pending"):
            registry.put_capture(key, meta, "b", {"different": True})
        registry.acknowledge(key, {"b": b})
        assert registry.pending(key) == {}
    before = {p.name: p.stat().st_mtime_ns for p in registry.directory.iterdir()}
    assert metrics.registered_projects(workplace)[1]["counts"]["sessions"] == 20
    assert {
        p.name: p.stat().st_mtime_ns for p in registry.directory.iterdir()
    } == before
    assert not list(registry.directory.glob("registry.sqlite3-*"))
    saved = registry.selector.read_bytes()
    registry.selector.unlink()
    assert not metrics.registered_projects(workplace)[2]
    with ExecutionAdmission().workplace(workplace), pytest.raises(ValueError):
        registry.ensure()
    registry.selector.write_bytes(saved)
    assert metrics.registered_projects(workplace)[2]
    # Restoring a legacy JSON file alone cannot bypass a lost established database.
    parked = registry.path.with_name("parked.sqlite3")
    registry.path.rename(parked)
    registry.selector.write_bytes(original)
    assert not metrics.registered_projects(workplace)[2]
    with (
        ExecutionAdmission().workplace(workplace),
        pytest.raises(ValueError, match="established host registry missing"),
    ):
        registry.ensure()
    assert not registry.path.exists()


def test_conflicting_legacy_queue_keeps_original_authority(first_start_project):
    """Retain the original authority when imported legacy queue data conflicts."""
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    group = {
        "project_id": "project",
        "session_id": "s",
        "items": {"raw": {"content": "inline"}},
    }
    source = seed(
        registry,
        [host.route_project(str(project), workplace, driver)],
        1,
        pending_conversation_captures={"group": group},
    )
    (registry.directory / "pending-conversation-captures.json").write_text(
        json.dumps({"group": {**group, "items": {"raw": {"content": "split"}}}}),
        encoding="utf-8",
    )
    with (
        ExecutionAdmission().workplace(workplace),
        pytest.raises(ValueError, match="conflicting pending"),
    ):
        registry.ensure()
    assert registry.selector.read_bytes() == source
    assert not registry.path.exists()


def test_receipt_precedes_dequeue_and_other_projects_keep_their_capture(
    first_start_project, monkeypatch
):
    """Persist a receipt before dequeue and preserve other projects' captures."""
    from pf_runtime.codex_hooks import native_envelope
    from pf_runtime.raw_ingress_kernel import NativeAgentEvent, RawIngressKernel

    from processforge_core.agents.presence import AgentPresenceReader
    from processforge_core.chat.transcripts import ChatTranscriptReader
    from processforge_core.configuration import ConfigurationProvider, PFConfig
    from processforge_core.history.migration import migrate
    from processforge_core.history.store import History
    from processforge_core.project.configuration_inputs import configuration_operation

    from .test_configuration_access import _qualified_transport_stores, _sql_project

    driver, project, workplace = first_start_project
    other = project.parent / "neighbor"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    settings = ConfigurationProvider.pinned(PFConfig())
    storage = _qualified_transport_stores(project, workplace, settings)
    _sql_project(project)
    session = "shared-provider-session"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "cwd": str(project),
        "prompt": "Fixture message",
    }
    envelope = native_envelope(payload)
    assert envelope is not None
    kernel = RawIngressKernel(
        workplace,
        flow_root=project / ".pf",
        storage_host=storage,
        configuration=settings,
    )
    receipt = kernel.ingest(
        NativeAgentEvent(
            "codex",
            "codex-hooks",
            "UserPromptSubmit",
            payload,
            payload_version="codex-hooks.v1",
            native_id_scope="session",
            native_event_id_stable=False,
            source_session_id=session,
            source_project_ref=str(project),
        )
    )
    raw_id = receipt.raw_event_id
    assert receipt.accepted and raw_id
    key = host._pending_conversation_state_key(project, session, driver)
    other_key = host._pending_conversation_state_key(other, session, driver)
    item = {"raw_event_id": raw_id, "envelope": envelope}
    neighbor = {
        "raw_event_id": "other",
        "envelope": {"source_session_id": session, "source_project_ref": str(other)},
    }
    queue = {
        key: {"project_id": "project", "session_id": session, "items": {raw_id: item}},
        other_key: {
            "project_id": "neighbor",
            "session_id": session,
            "items": {"other": neighbor},
        },
    }
    registry = HostRegistry(workplace)
    seed(
        registry,
        [
            host.route_project(str(project), workplace, driver),
            host.route_project(str(other), workplace, driver),
        ],
        0,
        pending_conversation_captures=queue,
    )
    with driver._worker_start_admission(project):
        pass
    migrate(History(workplace, "workplace"), apply=True, host=storage)
    host.write_json(
        AgentPresenceReader(workplace).path("codex", session),
        {
            "agent_id": "codex",
            "session_id": session,
            "project_id": "project",
            "project_root": str(project),
            "last_seen_at": "2026-11-27T12:16:07+00:00",
            "status": "online",
        },
    )

    def flush():
        with configuration_operation(project, workplace, configuration=settings):
            return host._flush_deferred_conversation(
                project, workplace, session, driver
            )

    def interrupt(self, group, items):
        assert ExecutionAdmission.held(project, workplace)
        assert group == key and items == {raw_id: item}
        raise OSError("fixture stopped after receipt")

    with monkeypatch.context() as inject:
        inject.setattr(HostRegistry, "acknowledge", interrupt)
        with pytest.raises(OSError, match="stopped after receipt"):
            flush()
    proof = kernel.result(raw_id)
    assert proof is not None
    assert proof["routing_status"] == "conversation_flushed" and proof["capture_sha256"]
    transcript = ChatTranscriptReader(project)
    first = transcript.messages(session)
    assert len(first) == 1 and first[0]["message"]["content"] == payload["prompt"]

    def unexpected(*args, **kwargs):
        pytest.fail("acknowledged message reached delivery")

    monkeypatch.setattr(host, "_conversation_messages", unexpected)
    assert flush()[0] == []
    assert transcript.messages(session) == first
    with ExecutionAdmission().workplace(workplace):
        assert registry.pending(key) == {}
        assert registry.pending(other_key) == queue[other_key]
    assert ChatTranscriptReader(other).messages(session) == []


def test_concurrent_processes_add_sessions_without_losing_registrations(
    first_start_project,
):
    """Retain all sessions registered by concurrent processes."""
    import subprocess
    import sys

    driver, project, workplace = first_start_project
    route = host.route_project(str(project), workplace, driver)
    registry = HostRegistry(workplace)
    seed(registry, [route], 3)
    program = """import sys
from pathlib import Path
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
workplace=Path(sys.argv[1])
with ExecutionAdmission().workplace(workplace):
    HostRegistry(workplace).merge({"projects": [],"sessions": {sys.argv[2]: {"agent_id":sys.argv[2]}}})
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", program, str(workplace), key],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for key in ("first", "second")
    ]
    for child in children:
        output = child.communicate(timeout=30)
        assert child.returncode == 0, output
    result = registry.snapshot(sessions=True)
    assert result["session_count"] == 5
    assert set(result["sessions"]) == {
        "session-0",
        "session-1",
        "session-2",
        "first",
        "second",
    }
    assert result["projects"] == [route]
