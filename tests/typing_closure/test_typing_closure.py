"""Behavior boundaries for W70 typing corrections."""

import hashlib
import io
import json
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pf_runtime import monitor
from pf_runtime.provider_adapters import AdapterPolicy, AdapterRegistry

from processforge_core.chat.export import ChatExportService
from processforge_core.chat.writer import ChatTranscriptWriter
from processforge_core.runtime import metrics
from processforge_core.work.worker_assignment import WorkerAssignmentService


class Terminal(io.StringIO):
    """Provide a terminal fixture with terminal methods and a descriptor."""

    def isatty(self) -> bool:
        """Report terminal semantics for the in-memory stream."""
        return True

    def fileno(self) -> int:
        """Return the descriptor used by terminal monitoring fixtures."""
        return 4


@pytest.mark.parametrize(
    "provider,adapter",
    [(None, "x"), ("x", None), ([], "x"), ("x", {}), (1, False), ("unknown", "x")],
)
def test_registry_invalid_identity(provider, adapter):
    """Reject invalid identity values when reading the registry."""
    registry = AdapterRegistry([AdapterPolicy("p", "a")])
    assert registry.resolve({"provider": provider, "adapter": adapter}) is None


def test_registry_exact_policy():
    """Apply the registry policy to the exact selected identity."""
    policy = AdapterPolicy("p", "a")
    assert (
        AdapterRegistry([policy]).resolve({"provider": "p", "adapter": "a"}) is policy
    )


@pytest.mark.parametrize(
    "body", [None, [], "invalid", {}, {"content": "secret", "redaction": "none"}]
)
@pytest.mark.parametrize("include", [False, True])
def test_export_invalid_and_metadata(body, include):
    """Validate diagnostic export input while preserving portable metadata."""
    result = ChatExportService().chat_export_messages(
        [{"message": body}], include_content=include
    )[0]["message"]
    assert result["role"] is None
    assert ("content" in result) is include
    if not include:
        assert result["content_mode"] == "metadata_only"
    else:
        assert result["content"] == (
            body.get("content", "") if isinstance(body, dict) else ""
        )


@pytest.mark.parametrize(
    ("body", "valid"),
    [
        (None, False),
        ([], False),
        ({}, False),
        ({"content_hash": "h", "role": "user"}, False),
        ({"content": "original text", "content_hash": "h", "role": "user"}, True),
    ],
)
def test_historical_chat_preserves_the_original_record(
    tmp_path, monkeypatch, body, valid
):
    """Keep the original transcript across rejected imports and duplicate writes."""
    from processforge_core.chat.transcripts import ChatTranscriptReader
    from processforge_core.composition import build_configuration_provider
    from processforge_core.history.migration import migrate
    from processforge_core.history.store import History
    from processforge_core.maintenance.contracts import MaintenanceError
    from processforge_core.maintenance.fresh_project import (
        create_project_storage_root,
        initialize_project_storage,
    )

    project = tmp_path / "project"
    project.mkdir()
    for name in ("XDG_CONFIG_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "device"))
    assert create_project_storage_root(project)
    (project / ".pf/process-forge.yaml").write_text(
        "project: {id: historical-chat}\n", encoding="utf-8"
    )
    configuration = build_configuration_provider(project_root=project)
    assert initialize_project_storage(project, None, configuration=configuration)
    history = History(project, "project", configuration=configuration)
    reader = ChatTranscriptReader(project)
    path = reader.path("session")
    path.parent.mkdir(parents=True)
    prior = {"session_id": "session", "message_id": "m", "message": body}
    original = (json.dumps(prior) + "\r\n").encode("utf-8")
    path.write_bytes(original)
    if not valid:
        with pytest.raises(MaintenanceError, match="^history_source_invalid$"):
            migrate(history, apply=True)
        assert path.read_bytes() == original
        return

    assert migrate(history, apply=True)["records"] == 1
    with history.connection() as connection:
        assert connection is not None
        database = Path(connection.execute("PRAGMA database_list").fetchone()[2])
    events = Mock()
    writer = ChatTranscriptWriter(events=events)
    append_message = partial(
        writer.append_chat_message,
        project,
        session_id="session",
        participant_id="user",
        participant_role="operator",
        message_role="user",
        content="ignored",
        message_id="m",
    )
    assert append_message() == (database, prior, {})
    events.emit_process_event.assert_not_called()
    assert append_message(event_id="e") == (
        database,
        prior,
        {},
    )
    events.emit_process_event.assert_called_once()
    message = events.emit_process_event.call_args.kwargs["data"]["message"]
    assert message["content_mode"] == "metadata_only"
    assert "content" not in message
    assert reader.messages("session") == [prior]
    archive = project / ".pf/maintenance/history-v1"
    assert (
        archive / "originals" / hashlib.sha256(original).hexdigest()
    ).read_bytes() == original
    assert not path.exists()
    assert not path.with_suffix(path.suffix + ".lock").exists()


@pytest.mark.parametrize("report", [None, [], {}, {"artifact": "expected.md"}])
def test_prompt_expected_report(tmp_path, monkeypatch, report):
    """Check the prepared startup prompt and its report reference."""
    service = WorkerAssignmentService()
    monkeypatch.setattr(
        service, "load", lambda *args: {"run_id": "run", "expected_report": report}
    )
    text = service.render_prompt(tmp_path, "task")
    expected = isinstance(report, dict) and bool(report)
    assert ("expected.md" in text) is expected


@pytest.mark.parametrize(
    "interval", [None, True, "10", 0, 61, float("nan"), 1, 10.5, 60]
)
def test_metrics_interval_semantics(interval):
    """Check interval accounting in the Runtime metrics layer."""
    snapshot = {
        "schema_version": 1,
        "instance_id": "instance",
        "observed_at": "1970-01-01T00:00:00+00:00",
        "interval_seconds": interval,
        "groups": {
            name: metrics.group(name, dict.fromkeys(fields, 0), set())
            for name, fields in metrics.FIELDS.items()
        },
    }
    result = metrics.project(snapshot, "instance", now=0)
    if type(interval) in (int, float) and 1 <= interval <= 60:
        assert result["interval_seconds"] == interval
    else:
        assert result is None


def test_probe_partial_header_and_body(monkeypatch):
    """Handle a partial monitoring frame header and incomplete body."""
    body = b'{"ready":true}'
    chunks = [
        b"HTTP/1.0 200 OK\r\n",
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n",
        body[:3],
        body[3:],
    ]
    conn = Mock()
    conn.__enter__ = Mock(return_value=conn)
    conn.__exit__ = Mock(return_value=False)
    conn.recv.side_effect = chunks
    monkeypatch.setattr(
        monitor.socket, "create_connection", lambda *args, **kwargs: conn
    )
    assert monitor.probe_ready("http://127.0.0.1:1234") == (True, "ready")


def test_posix_terminal_restores_on_failure(monkeypatch):
    """Restore POSIX terminal settings after rendering fails."""
    stream = Terminal()
    calls = []
    previous = [1, 2, 3]
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(monitor, "os", SimpleNamespace(name="posix", environ={}))
    monkeypatch.setitem(
        sys.modules,
        "termios",
        SimpleNamespace(
            tcgetattr=lambda fd: previous,
            tcsetattr=lambda *args: calls.append(args),
            TCSADRAIN=2,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "tty",
        SimpleNamespace(setcbreak=lambda fd: calls.append(("cbreak", fd))),
    )
    with pytest.raises(RuntimeError), monitor.terminal_mode(stream, stream):
        raise RuntimeError("body fault")
    assert calls == [("cbreak", 4), (4, 2, previous)]
    assert stream.getvalue().endswith("\x1b[?25h\x1b[?1049l")


@pytest.mark.parametrize("value", [b"q", b"Q", b"\x1b", b"\x03", b""])
def test_posix_exit_bytes(monkeypatch, value):
    """Recognize the expected POSIX exit control bytes."""
    stream = Terminal()
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        monitor, "os", SimpleNamespace(name="posix", read=lambda *args: value)
    )
    monkeypatch.setattr(monitor.select, "select", lambda *args: ([stream], [], []))
    assert monitor.wait_for_exit(1, stream)


def test_windows_exit_character(monkeypatch):
    """Recognize the expected Windows console exit character."""
    monkeypatch.setattr(monitor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: True, getwch=lambda: "Q")
    )
    assert monitor.wait_for_exit(1, io.StringIO())


def test_screen_size_changes():
    """Observe terminal dimensions as the configured screen size changes."""
    stream = io.StringIO()
    screen = monitor.Screen(stream)
    screen.draw(["row"], (20, 10))
    screen.draw(["row"], (20, 10))
    screen.draw(["row"], (30, 10))
    assert stream.getvalue().count("\x1b[2J") == 2
