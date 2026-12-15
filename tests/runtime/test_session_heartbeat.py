"""Verify session heartbeat publication and same-second acknowledgement."""

from __future__ import annotations

import errno
import json
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pf_native_control  # noqa: F401 - Use the source-mode native boundary.
import processforge as core
import pytest
from pf_runtime import host, mcp_server
from smoke_hook_sqlite_support import workplace_records

from processforge_core.agents import presence as presence_module
from processforge_core.agents import session_state
from processforge_core.agents.registry import AgentWorkplaceRegistry
from processforge_core.common import clock
from processforge_core.maintenance import temporary_disposal
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry

FIRST = "2099-12-15T00:00:00Z"
SECOND = "2099-12-15T00:00:01Z"
A = "session-a"
B = "session-b"
AGENTS = {A: "agent-a", B: "agent-b"}
WAIT = 15


def _native(
    command: str, project: Path, workplace: Path, session: str, *options: str
) -> str:
    result = core.native_action_result(
        [
            command,
            f"--project-root={project}",
            f"--workplace={workplace}",
            f"--agent={AGENTS[session]}",
            f"--session={session}",
            *options,
        ]
    )
    assert result.exit_code == 0, result.output
    return str(result.stdout).strip()


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Register two sessions for one isolated project using the CLI."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "device"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "device"))
    monkeypatch.setattr(clock, "now_utc", lambda: FIRST)
    project = tmp_path / "project"
    (project / ".pf").mkdir(parents=True)
    (project / ".pf/process-forge.yaml").write_text(
        "project: {id: project}\n", encoding="utf-8"
    )
    workplace = tmp_path / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text(
        "workplace: {id: heartbeat-workplace}\n", encoding="utf-8"
    )
    with ExecutionAdmission().workplace(workplace):
        HostRegistry(workplace).ensure()
    for session in (A, B):
        _native("agent-checkin", project, workplace, session, "--task=original")
    return project, workplace


def _mcp(
    workplace: Path, session: str, *, requested: str | None = None
) -> dict[str, Any]:
    arguments: dict[str, Any] = {"apply": True}
    if requested is not None:
        arguments["session_id"] = requested
    runtime = SimpleNamespace(
        core=core,
        host=host,
        properties=SimpleNamespace(loaded=SimpleNamespace(version="fixture")),
    )
    response = mcp_server.respond(
        {
            "jsonrpc": "2.0",
            "id": session,
            "method": "tools/call",
            "params": {"name": "pf.session.heartbeat", "arguments": arguments},
        },
        workplace,
        session,
        runtime,
    )
    assert response is not None
    return response["result"]


def _completed(reply: dict[str, Any], session: str) -> None:
    assert not reply.get("isError"), reply
    result = json.loads(reply["content"][0]["text"])
    assert result["status"] == "completed", result
    assert (result["session_id"], result["agent_id"]) == (session, AGENTS[session])
    assert result["native_summary"] == f"HEARTBEAT: {AGENTS[session]} session={session}"


def _ticks(workplace: Path) -> list[tuple[str, str]]:
    return [
        (entry["session_id"], entry["task_id"])
        for entry in workplace_records(workplace, "ledger")
        if entry["event"] == "agent.heartbeat"
    ]


def test_registry_recognizes_only_the_recorded_heartbeat(
    roots: tuple[Path, Path],
) -> None:
    """The Core registry checks the requested tick even without a CLI caller."""
    project, workplace = roots
    _native("agent-heartbeat", project, workplace, A)
    presence = core.find_agent_presence(workplace, agent_id=AGENTS[A], session_id=A)
    recorded = AgentWorkplaceRegistry().agent_heartbeat_recorded
    assert recorded(workplace, presence, now=FIRST, task_id=None)
    assert recorded(workplace, presence, now=FIRST, task_id="original")
    assert not recorded(workplace, presence, now=FIRST, task_id="different")
    assert not recorded(workplace, presence, now=SECOND, task_id=None)
    assert not recorded(
        workplace, {**presence, "status": "offline"}, now=FIRST, task_id=None
    )
    assert not recorded(
        workplace, {**presence, "session_id": B}, now=FIRST, task_id=None
    )
    assert _ticks(workplace) == [(A, "original")]


def _observe_workplace_entry(
    monkeypatch: pytest.MonkeyPatch,
    is_second: Callable[[], bool],
    entered: threading.Event,
) -> None:
    original = ExecutionAdmission.workplace

    def observed(self: ExecutionAdmission, root: Path | None, **kwargs: Any) -> Any:
        if is_second():
            entered.set()
        return original(self, root, **kwargs)

    monkeypatch.setattr(ExecutionAdmission, "workplace", observed)


@pytest.mark.parametrize("record", ["presence", "project", "workplace"])
def test_overlapping_heartbeats_publish_complete_json(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """Pause the first write while an independent read and an MCP call overlap it."""
    project, workplace = roots
    presence_a = core.agent_presence_path(workplace, AGENTS[A], A)
    presence_b = core.agent_presence_path(workplace, AGENTS[B], B)
    project_ref = core.project_current_session_path(project)
    workplace_ref = core.workplace_current_session_path(workplace, "project")
    target = {
        "presence": presence_a,
        "project": project_ref,
        "workplace": workplace_ref,
    }[record]
    previous = target.read_bytes()
    monkeypatch.setattr(clock, "now_utc", lambda: SECOND)
    opened = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    active = threading.local()

    def pause() -> None:
        opened.set()
        assert release.wait(WAIT)

    path_open = Path.open

    def observed_open(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = path_open(path, mode, *args, **kwargs)
        # Cover the original truncating open and the new sibling write.
        if (
            getattr(active, "session", None) == A
            and "w" in mode
            and path.parent == target.parent
            and (path == target or path.match(f".{target.name}.*.tmp"))
            and not opened.is_set()
        ):
            pause()
        return stream

    monkeypatch.setattr(Path, "open", observed_open)
    _observe_workplace_entry(
        monkeypatch, lambda: getattr(active, "session", None) == B, second_entered
    )

    def heartbeat(session: str) -> dict[str, Any]:
        active.session = session
        try:
            return _mcp(workplace, session)
        finally:
            if session == B:
                second_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(heartbeat, A)
        try:
            assert opened.wait(WAIT)
            visible = target.read_bytes()
            second = pool.submit(heartbeat, B)
            assert second_entered.wait(WAIT)
        finally:
            release.set()
        _completed(first.result(WAIT), A)
        _completed(second.result(WAIT), B)

    assert visible == previous
    for session, path in ((A, presence_a), (B, presence_b)):
        presence = json.loads(path.read_bytes())
        assert (presence["session_id"], presence["last_seen_at"]) == (session, SECOND)
    for path in (project_ref, workplace_ref):
        latest = json.loads(path.read_bytes())
        assert (latest["session_id"], latest["last_seen_at"]) == (B, SECOND)
    assert _ticks(workplace) == [(A, "original"), (B, "original")]


def test_same_second_repeat_survives_another_sessions_heartbeat(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise A, B and A in the checkin second, with task and status changes."""
    project, workplace = roots
    presence = core.agent_presence_path(workplace, AGENTS[A], A)
    project_ref = core.project_current_session_path(project)
    workplace_ref = core.workplace_current_session_path(workplace, "project")

    _completed(_mcp(workplace, A), A)
    _completed(_mcp(workplace, B), B)
    paths = (presence, project_ref, workplace_ref)
    previous = [path.stat().st_mtime_ns for path in paths]
    _completed(_mcp(workplace, A), A)
    assert _ticks(workplace) == [(A, "original"), (B, "original")]
    assert [path.stat().st_mtime_ns for path in paths] == previous
    assert json.loads(project_ref.read_bytes())["session_id"] == B
    assert json.loads(workplace_ref.read_bytes())["session_id"] == B

    assert (
        _native("session-heartbeat", project, workplace, A, "--task=different")
        == f"HEARTBEAT: {AGENTS[A]} session={A}"
    )
    _native("agent-heartbeat", project, workplace, A, "--task=different")
    _native("agent-heartbeat", project, workplace, A, "--task=original")
    monkeypatch.setattr(clock, "now_utc", lambda: SECOND)
    _completed(_mcp(workplace, A), A)
    _native("session-end", project, workplace, A)
    _completed(_mcp(workplace, A), A)
    offline = json.loads(presence.read_bytes())
    offline["status"] = "offline"
    core.write_agent_presence(workplace, offline)
    _completed(_mcp(workplace, A), A)

    assert json.loads(presence.read_bytes())["status"] == "online"
    assert _ticks(workplace) == [
        (A, "original"),
        (B, "original"),
        (A, "different"),
        (A, "original"),
        (A, "original"),
        (A, "original"),
        (A, "original"),
    ]


def test_parallel_repeats_record_one_tick(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pause one heartbeat before publication and start a repeat in the same second."""
    _, workplace = roots
    writing = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    active = threading.local()
    write_presence = core.write_agent_presence

    def observed_write(root: Path, presence: dict[str, Any]) -> None:
        if getattr(active, "first", False):
            writing.set()
            assert release.wait(WAIT)
        write_presence(root, presence)

    monkeypatch.setattr(core, "write_agent_presence", observed_write)
    _observe_workplace_entry(
        monkeypatch, lambda: not getattr(active, "first", True), second_entered
    )

    def heartbeat(first: bool) -> dict[str, Any]:
        active.first = first
        try:
            return _mcp(workplace, A)
        finally:
            if not first:
                second_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(heartbeat, True)
        try:
            assert writing.wait(WAIT)
            second = pool.submit(heartbeat, False)
            assert second_entered.wait(WAIT)
        finally:
            release.set()
        _completed(first.result(WAIT), A)
        _completed(second.result(WAIT), A)
    assert _ticks(workplace) == [(A, "original")]


@pytest.mark.parametrize("committed", [False, True])
def test_heartbeat_retry_checks_the_ledger_after_a_failure(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    """Distinguish a failed append from a lost acknowledgement after commit."""
    project, workplace = roots
    original = AgentWorkplaceRegistry.append_agent_ledger_event

    def failed(
        self: AgentWorkplaceRegistry,
        root: Path,
        payload: dict[str, Any],
        *,
        item_id: str | None = None,
    ) -> None:
        if committed:
            original(self, root, payload, item_id=item_id)
        raise MaintenanceError("fixture_ledger_failure")

    with monkeypatch.context() as override:
        override.setattr(AgentWorkplaceRegistry, "append_agent_ledger_event", failed)
        reply = _mcp(workplace, A)
        assert not reply.get("isError"), reply
        result = json.loads(reply["content"][0]["text"])
        assert result["status"] == "blocked"
        assert result["native_exit_code"] == 1
        assert "fixture_ledger_failure" in result["native_diagnostic"]

    assert core.read_current_project_session(project)["session_id"] == A
    assert len(_ticks(workplace)) == int(committed)
    _completed(_mcp(workplace, A), A)
    _completed(_mcp(workplace, A), A)
    assert _ticks(workplace) == [(A, "original")]


def test_heartbeat_reuses_existing_host_admission(roots: tuple[Path, Path]) -> None:
    """Run the same handler inside the gates used by Host and Director."""
    project, workplace = roots
    with host.registration_admission(workplace, [project]):
        _completed(_mcp(workplace, A), A)
        _completed(_mcp(workplace, A), A)
    assert _ticks(workplace) == [(A, "original")]


def test_mcp_rejects_another_session_without_publishing(
    roots: tuple[Path, Path],
) -> None:
    """Reject the mismatched selector before touching the ledger or any session."""
    project, workplace = roots
    paths = [
        core.agent_presence_path(workplace, AGENTS[session], session)
        for session in (A, B)
    ] + [
        core.project_current_session_path(project),
        core.workplace_current_session_path(workplace, "project"),
    ]
    before = [path.read_bytes() for path in paths]
    reply = _mcp(workplace, A, requested=B)
    assert reply["isError"]
    assert (
        json.loads(reply["content"][0]["text"])["error"]["code"] == "session_mismatch"
    )
    assert [path.read_bytes() for path in paths] == before
    assert _ticks(workplace) == []


def test_heartbeat_does_not_acknowledge_another_sessions_ledger_entry(
    roots: tuple[Path, Path],
) -> None:
    """An ID alone cannot confirm the selected session's heartbeat."""
    _, workplace = roots
    _completed(_mcp(workplace, B), B)
    a = core.agent_presence_path(workplace, AGENTS[A], A)
    b = core.agent_presence_path(workplace, AGENTS[B], B)
    other = json.loads(b.read_bytes())["heartbeat_id"]
    core.write_agent_presence(
        workplace, {**json.loads(a.read_bytes()), "heartbeat_id": other}
    )
    _completed(_mcp(workplace, A), A)
    assert _ticks(workplace) == [(B, "original"), (A, "original")]
    assert json.loads(a.read_bytes())["heartbeat_id"] != other


@pytest.mark.parametrize("record", ["presence", "project", "workplace"])
def test_host_heartbeat_propagates_publication_failure_and_recovers(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """Never acknowledge a routed heartbeat after partial publication."""
    project, workplace = roots
    paths = {
        "presence": core.agent_presence_path(workplace, AGENTS[A], A),
        "project": core.project_current_session_path(project),
        "workplace": core.workplace_current_session_path(workplace, "project"),
    }
    target = paths[record]
    previous = target.read_bytes()
    publish = session_state._publish

    def fail(staged: Path, path: Path) -> None:
        if path == target:
            raise OSError(errno.ENOSPC, "private fixture detail")
        publish(staged, path)

    def send() -> None:
        with host.registration_admission(workplace, [project]):
            host.ledger_from_event(
                {
                    "event_type": "agent.heartbeat",
                    "agent_id": AGENTS[A],
                    "session_id": A,
                },
                project,
                workplace,
                {"project_id": "project"},
                core,
            )

    with monkeypatch.context() as override:
        override.setattr(session_state, "_publish", fail)
        with pytest.raises(session_state.SessionStateWriteError) as failure:
            send()
        assert failure.value.code == "session_state_write_failed"
        assert failure.value.errno == errno.ENOSPC
    assert target.read_bytes() == previous
    assert not list(target.parent.glob(f".{target.name}.*.tmp"))
    assert _ticks(workplace) == []
    send()
    send()
    assert _ticks(workplace) == [(A, "original")]
    for path in paths.values():
        assert json.loads(path.read_bytes())["session_id"] == A


@pytest.mark.parametrize("operation", ["prepare", "publish"])
def test_cli_and_mcp_hide_native_publication_details(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Translate a typed write failure only at the CLI and native action boundary."""
    project, workplace = roots

    def fail(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "private fixture detail")

    if operation == "prepare":
        monkeypatch.setattr(AgentWorkplaceRegistry, "ensure_agent_workplace_dirs", fail)
    else:
        monkeypatch.setattr(session_state, "_publish", fail)
    for command in ("agent-heartbeat", "agent-checkin", "agent-checkout"):
        result = core.native_action_result(
            [
                command,
                f"--project-root={project}",
                f"--workplace={workplace}",
                f"--agent={AGENTS[A]}",
                f"--session={A}",
            ]
        )
        assert result.exit_code == 1
        assert result.stdout.strip() == "FAIL: session_state_write_failed"
        assert "private fixture detail" not in result.stderr
    reply = _mcp(workplace, A)
    result_data = json.loads(reply["content"][0]["text"])
    assert result_data["status"] == "blocked"
    assert result_data["native_exit_code"] == 1
    assert "session_state_write_failed" in result_data["native_diagnostic"]
    assert "private fixture detail" not in str(reply)
    assert _ticks(workplace) == []


def test_heartbeat_discovery_allows_independent_admission_and_rechecks_task(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delay an unrelated read during a session-only lookup and change the task."""
    _, workplace = roots
    a = core.agent_presence_path(workplace, AGENTS[A], A)
    b = core.agent_presence_path(workplace, AGENTS[B], B)
    original = presence_module.read_session_json
    reading = threading.Event()
    release = threading.Event()

    def pause(path: Path) -> dict[str, Any]:
        if path == b:
            reading.set()
            assert release.wait(WAIT)
        return original(path)

    monkeypatch.setattr(presence_module, "read_session_json", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            core.native_action_result,
            ["agent-heartbeat", f"--workplace={workplace}", f"--session={A}"],
        )
        try:
            assert reading.wait(WAIT)
            with ExecutionAdmission().workplace(
                workplace, deadline=time.monotonic() + 1
            ):
                core.write_agent_presence(workplace, {**original(a), "task_id": "new"})
        finally:
            release.set()
        result = future.result(WAIT)
        assert result.exit_code == 0, result.output
    assert _ticks(workplace) == [(A, "new")]


@pytest.mark.parametrize("location", ["canonical", "legacy_session", "legacy_agent"])
def test_exact_host_heartbeat_does_not_enumerate_presence(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    """Check all compatible paths inside an already admitted Host call."""
    project, workplace = roots
    reader = presence_module.AgentPresenceReader(workplace)
    canonical = reader.path(AGENTS[A], A)
    if location == "legacy_session":
        canonical.replace(canonical.with_name(f"{A}.json"))
    elif location == "legacy_agent":
        canonical.replace(reader.legacy_path(AGENTS[A]))

    def reject_scan(_self: presence_module.AgentPresenceReader) -> list[Path]:
        raise AssertionError("heartbeat enumerated all sessions")

    monkeypatch.setattr(presence_module.AgentPresenceReader, "paths", reject_scan)
    with host.registration_admission(workplace, [project]):
        host.ledger_from_event(
            {"event_type": "agent.heartbeat", "agent_id": AGENTS[A], "session_id": A},
            project,
            workplace,
            {"project_id": "project"},
            core,
        )
    assert _ticks(workplace) == [(A, "original")]
    assert json.loads(canonical.read_bytes())["session_id"] == A


def test_exact_presence_prefers_canonical_and_checks_legacy_identity(
    tmp_path: Path,
) -> None:
    """Two opaque session IDs can normalize to the same legacy filename."""
    reader = presence_module.AgentPresenceReader(tmp_path)
    agent = "actor"
    legacy = reader.directory / agent / "a-b.json"
    first = {"agent_id": agent, "session_id": "A.B", "project_id": "p"}
    session_state.write_session_json(legacy, first)
    assert reader.find(agent_id=agent, session_id="a_b") == {}
    assert reader.find(agent_id=agent, session_id="A.B", project_id="other") == {}
    assert reader.find(agent_id=agent, session_id="A.B") == first
    latest = {**first, "task_id": "current"}
    session_state.write_session_json(reader.path(agent, "A.B"), latest)
    assert reader.find(agent_id=agent, session_id="A.B") == latest


@pytest.mark.parametrize("session", ["x" * 251, "NUL"], ids=["long", "device"])
def test_heartbeat_without_legacy_session_filename_uses_agent_record(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, session: str
) -> None:
    """An opaque session can be registered without a usable legacy filename."""
    _, workplace = roots
    reader = presence_module.AgentPresenceReader(workplace)
    agent = AGENTS[A]
    record = {**reader.find(agent_id=agent, session_id=A), "session_id": session}
    session_state.write_session_json(reader.legacy_path(agent), record)
    assert reader.find(session_id=session) == record
    assert reader.find(agent_id=agent, session_id=session) == record

    original = presence_module.AgentPresenceReader.paths
    scans = 0

    def count_scans(self: presence_module.AgentPresenceReader) -> list[Path]:
        nonlocal scans
        scans += 1
        return original(self)

    monkeypatch.setattr(presence_module.AgentPresenceReader, "paths", count_scans)
    command = ["agent-heartbeat", f"--workplace={workplace}", f"--session={session}"]
    first = core.native_action_result(command)
    assert first.exit_code == 0, first.output
    assert scans <= 1
    canonical = reader.path(agent, session)
    published = session_state.read_session_json(canonical)
    assert published["session_id"] == session
    assert published["heartbeat_id"]

    scans = 0
    repeat = core.native_action_result([*command, f"--agent={agent}"])
    assert repeat.exit_code == 0, repeat.output
    assert scans == 0
    assert reader.find(agent_id=agent, session_id=session) == published
    assert _ticks(workplace) == [(session, "original")]


def test_exact_presence_only_skips_impossible_legacy_session_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not hide access, I/O, decoding or canonical lookup failures."""
    reader = presence_module.AgentPresenceReader(tmp_path)
    agent = "actor"
    fallback = {"agent_id": agent, "session_id": A}
    canonical = reader.path(agent, A)
    legacy = canonical.with_name(f"{A}.json")
    target = legacy

    def read(path: Path) -> dict[str, Any]:
        if path == target:
            raise failure
        return fallback if path == reader.legacy_path(agent) else {}

    monkeypatch.setattr(presence_module, "read_session_json", read)
    too_long = OSError(errno.ENAMETOOLONG, "name too long")
    windows = OSError(errno.EINVAL, "filename exceeds limit")
    monkeypatch.setattr(windows, "winerror", 206, raising=False)
    invalid = OSError(errno.EINVAL, "invalid filename")
    monkeypatch.setattr(invalid, "winerror", 123, raising=False)
    failure: Exception
    for failure in (too_long, windows):
        assert reader.find(agent_id=agent, session_id=A) == fallback
    for failure in (
        invalid,
        PermissionError(errno.EACCES, "denied"),
        OSError(errno.EIO, "read failed"),
        json.JSONDecodeError("invalid", "", 0),
    ):
        with pytest.raises(type(failure)) as caught:
            reader.find(agent_id=agent, session_id=A)
        assert caught.value is failure
    target = canonical
    failure = too_long
    with pytest.raises(OSError) as caught_os:
        reader.find(agent_id=agent, session_id=A)
    assert caught_os.value is too_long


@pytest.mark.parametrize("session", ["x" * 251, "NUL"], ids=["long", "device"])
def test_expired_legacy_session_does_not_block_independent_mcp_heartbeat(
    roots: tuple[Path, Path], session: str
) -> None:
    """Host expiry and the next tick must both tolerate opaque session IDs."""
    _, workplace = roots
    reader = presence_module.AgentPresenceReader(workplace)
    agent = AGENTS[A]
    record = {
        **reader.find(agent_id=agent, session_id=A),
        "session_id": session,
        "last_seen_at": "2001-01-01T00:00:00Z",
    }
    session_state.write_session_json(reader.legacy_path(agent), record)

    _completed(_mcp(workplace, B), B)
    _completed(_mcp(workplace, B), B)
    expired = reader.find(agent_id=agent, session_id=session)
    assert expired["status"] == "stale"
    assert session_state.read_session_json(reader.path(agent, session)) == expired
    assert reader.find(agent_id=agent, session_id=A)["status"] == "online"
    assert _ticks(workplace) == [(B, "original")]
    assert [
        entry["session_id"]
        for entry in workplace_records(workplace, "ledger")
        if entry["event"] == "agent.session_expired"
    ] == [session]


def test_legacy_device_names_follow_native_filesystem_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Avoid device opens on Windows and keep real legacy files elsewhere."""
    reader = presence_module.AgentPresenceReader(tmp_path)
    original = presence_module.read_session_json
    names = ("NuL", "CON", "AUX", "PRN", "COM1", "LPT9")
    filenames = {f"{name.lower()}.json" for name in names}

    def checked_read(path: Path) -> dict[str, Any]:
        if sys.platform == "win32":
            assert path.name.lower() not in filenames
        return original(path)

    monkeypatch.setattr(presence_module, "read_session_json", checked_read)
    for session in names:
        record = {"agent_id": "actor", "session_id": session}
        canonical = reader.path("actor", session)
        if sys.platform == "win32":
            session_state.write_session_json(reader.legacy_path("actor"), record)
        else:
            legacy = canonical.with_name(f"{session.lower()}.json")
            session_state.write_session_json(legacy, record)
        assert reader.find(agent_id="actor", session_id=session) == record
        assert reader.is_current(record)
        assert not reader.find(agent_id="actor", session_id=session.lower())
        session_state.write_session_json(canonical, {**record, "status": "online"})
        assert not reader.is_current(record)


def test_director_rechecks_exact_snapshot_and_ttl_without_enumeration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed canonical snapshot must win over identical old copies."""
    reader = presence_module.AgentPresenceReader(tmp_path)
    agent = "actor"
    selected = {"agent_id": agent, "session_id": A, "last_seen_at": FIRST}
    canonical = reader.path(agent, A)
    session_state.write_session_json(reader.legacy_path(agent), selected)
    old = canonical.with_name(f"{A}.json")
    session_state.write_session_json(old, {**selected, "task_id": "different"})

    def reject_scan(_self: presence_module.AgentPresenceReader) -> list[Path]:
        raise AssertionError("director enumerated all sessions")

    monkeypatch.setattr(presence_module.AgentPresenceReader, "paths", reject_scan)
    assert core._director_presence_current(tmp_path, selected)
    current = {**selected, "task_id": "new", "last_seen_at": "2001-01-01T00:00:00Z"}
    session_state.write_session_json(canonical, current)
    assert not core._director_presence_current(tmp_path, selected, require_live=False)
    assert not core._director_presence_current(tmp_path, current)
    assert core._director_presence_current(tmp_path, current, require_live=False)


@pytest.mark.parametrize("size", [212, 213, 250])
def test_long_project_id_keeps_session_references_and_bounded_staging(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """Keep the original project filename for both registration and heartbeat."""
    project, workplace = roots
    project_id = "p" * size
    _native("agent-checkin", project, workplace, A, f"--project-id={project_id}")
    target = core.workplace_current_session_path(workplace, project_id)
    assert target.name == f"{project_id}.json"
    assert session_state.read_session_json(target)["session_id"] == A

    monkeypatch.setattr(clock, "now_utc", lambda: SECOND)
    _native("agent-heartbeat", project, workplace, A)
    current = session_state.read_session_json(target)
    assert current["project_id"] == project_id and current["last_seen_at"] == SECOND
    project_ref = core.project_current_session_path(project)
    assert session_state.read_session_json(project_ref) == current
    assert not list(target.parent.glob("*.tmp"))
    assert _ticks(workplace) == [(A, "")]


def test_long_agent_id_missing_session_is_a_normal_miss(tmp_path: Path) -> None:
    """A valid directory name can be too long for the old per-agent JSON."""
    reader = presence_module.AgentPresenceReader(tmp_path)
    agent = "a" * 251
    first = {"agent_id": agent, "session_id": A}
    session_state.write_session_json(reader.path(agent, A), first)
    assert reader.find(agent_id=agent, session_id=A) == first
    assert reader.find(agent_id=agent, session_id=B) == {}
    assert reader.find(agent_id=agent, project_id="other") == {}


def test_windows_reader_requires_the_adapter_when_platforms_are_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing submodule in an installed package is a packaging error."""
    import processforge_platforms

    target = tmp_path / "presence.json"
    target.write_bytes(b"{}")
    module = "processforge_platforms.windows_shared_read"
    monkeypatch.setattr(session_state, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setattr(processforge_platforms, "__path__", [])
    with pytest.raises(ModuleNotFoundError) as failure:
        session_state.read_session_json(target)
    assert failure.value.name == module


def test_open_reader_keeps_the_old_snapshot(roots: tuple[Path, Path]) -> None:
    """Read the previous file through its open handle after a successful heartbeat."""
    project, workplace = roots
    target = core.project_current_session_path(project)
    opener = None
    if sys.platform == "win32":
        from processforge_platforms.windows_shared_read import _open_shared

        opener = _open_shared
    with open(target, "rb", opener=opener) as stream:
        _completed(_mcp(workplace, A), A)
        assert json.load(stream)["session_id"] == B
        assert json.loads(target.read_bytes())["session_id"] == A


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows sharing modes")
def test_windows_retries_only_after_a_native_sharing_violation(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release a reader that denies deletion after Windows refuses the rename."""
    from processforge_platforms import windows_publication

    project, workplace = roots
    target = core.project_current_session_path(project)
    retrying = threading.Event()
    release = threading.Event()

    def wait_for_reader(_delay: float) -> None:
        retrying.set()
        assert release.wait(WAIT)

    # Control scheduling separately from the native test of the actual deadline.
    monkeypatch.setattr(windows_publication, "monotonic", lambda: 0.0)
    monkeypatch.setattr(windows_publication, "sleep", wait_for_reader)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with target.open("rb") as reader:
                heartbeat = pool.submit(_mcp, workplace, A)
                assert retrying.wait(WAIT)
                assert json.load(reader)["session_id"] == B
        finally:
            release.set()
        _completed(heartbeat.result(WAIT), A)
    assert json.loads(target.read_bytes())["session_id"] == A
    assert not list(target.parent.glob(f".{target.name}.*.tmp"))


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows sharing modes")
@pytest.mark.parametrize("frozen", [False, True])
def test_windows_sharing_timeout_keeps_the_target_and_cleans_the_stage(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    """Keep the original file readable when Windows denies deletion until the deadline."""
    from processforge_platforms import windows_publication

    project, workplace = roots
    target = core.project_current_session_path(project)
    old = target.read_bytes()
    delays: list[float] = []
    with target.open("rb"), monkeypatch.context() as override:
        if frozen:
            override.setattr(windows_publication, "monotonic", lambda: 0.0)
            override.setattr(windows_publication, "sleep", delays.append)
        with pytest.raises(session_state.SessionStateWriteError) as failure:
            session_state.write_session_json(target, {"session_id": A})
    if frozen:
        assert delays == [0.01] * 5
    assert failure.value.code == "session_state_sharing_timeout"
    assert failure.value.winerror == 32
    assert target.read_bytes() == old
    assert not list(target.parent.glob(f".{target.name}.*.tmp"))
    _completed(_mcp(workplace, A), A)


def test_unclassified_publish_error_leaves_the_target_and_cleans_stage(
    tmp_path: Path,
) -> None:
    """Propagate a real filesystem error when the destination name is a directory."""
    target = tmp_path / "session.json"
    target.mkdir()
    with pytest.raises(session_state.SessionStateWriteError) as failure:
        session_state.write_session_json(target, {"session_id": A})
    assert failure.value.code == "session_state_write_failed"
    assert isinstance(failure.value.__cause__, OSError)
    assert target.is_dir()
    assert not list(tmp_path.glob(f".{target.name}.*.tmp"))


def test_cleanup_failure_keeps_the_primary_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retain the write error and the cleanup error when both operations fail."""
    target = tmp_path / "session.json"
    session_state.write_session_json(target, {"session_id": B})
    fsync_error = OSError(errno.ENOSPC, "fixture full disk")
    pending: list[temporary_disposal.OwnedTemporary] = []

    def fail_sync(_fd: int) -> None:
        raise fsync_error

    def fail_cleanup(
        resource: temporary_disposal.OwnedTemporary,
    ) -> temporary_disposal.CleanupReceipt:
        assert resource.boundary == target.parent and resource.use.released
        pending.append(resource)
        return temporary_disposal.CleanupReceipt(
            resource.resource_id, "cleanup_pending", error_code=errno.EACCES
        )

    with monkeypatch.context() as override:
        override.setattr(session_state.os, "fsync", fail_sync)
        override.setattr(temporary_disposal, "dispose_owned", fail_cleanup)
        with pytest.raises(session_state.SessionStateWriteError) as failure:
            session_state.write_session_json(target, {"session_id": A})
    assert failure.value.code == "session_state_write_failed"
    assert failure.value.errno == errno.ENOSPC
    assert failure.value.__cause__ is fsync_error
    assert len(pending) == 1
    assert temporary_disposal.dispose_owned(pending[0]).result == "deleted"
    assert any(
        note.startswith("temporary_cleanup:") and ":cleanup_pending:" in note
        for note in fsync_error.__notes__
    )
    assert json.loads(target.read_bytes())["session_id"] == B


@pytest.mark.parametrize("record", ["presence", "project"])
def test_corrupt_json_still_returns_a_read_error(
    roots: tuple[Path, Path], record: str
) -> None:
    """Surface invalid persisted JSON even for explicitly selected sessions."""
    project, workplace = roots
    target = (
        core.agent_presence_path(workplace, AGENTS[A], A)
        if record == "presence"
        else core.project_current_session_path(project)
    )
    target.write_bytes(b"{")
    reply = _mcp(workplace, A)
    assert reply["isError"]
    assert json.loads(reply["content"][0]["text"])["error"]["code"] == "read_failed"
    assert _ticks(workplace) == []
