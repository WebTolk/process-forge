"""Verify session heartbeat publication and same-second acknowledgement."""

from __future__ import annotations

import errno
import json
import sys
import threading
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


def _mcp(workplace: Path, session: str) -> dict[str, Any]:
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
            "params": {"name": "pf.session.heartbeat", "arguments": {"apply": True}},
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
