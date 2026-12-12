#!/usr/bin/env python3
"""Focused smoke for private Codex session raw-v1 replay."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pf_runtime.session_replay as session_replay_module
from pf_runtime.codex_hooks import runtime_bootstrap
from pf_runtime.raw_ingress_kernel import NativeAgentEvent, RawIngressKernel
from pf_runtime.session_replay import checkpoint_path, replay_session_raw_records
from processforge_subprocess import diagnostic_text, run_command
from smoke_hook_sqlite_support import events, journal_path, remove_event

from processforge_core.composition import build_configuration_provider
from processforge_core.sqlite_storage import transaction

ROOT = Path(__file__).resolve().parents[1]

CLI = ROOT / "tools" / "processforge.py"


def pf(*args: str, expect: int = 0) -> str:
    """Run the fixture's ProcessForge command and check the expected result."""
    result = run_command([sys.executable, str(CLI), *args], cwd=ROOT, timeout=120)
    if result.returncode != expect:
        raise AssertionError(
            f"expected {expect}: {' '.join(args)}\n{diagnostic_text(result)}"
        )
    return result.stdout if expect == 0 else result.stdout + result.stderr


def raw_append(
    workplace: Path, project: Path, session: str, hook: str, payload: dict[str, object]
) -> str:
    """Record a native fixture event before replay."""
    receipt = RawIngressKernel(
        workplace,
        flow_root=project / ".pf",
        configuration=build_configuration_provider(
            project_root=project, workplace_root=workplace
        ),
    ).ingest(
        NativeAgentEvent(
            provider="codex",
            adapter="codex-hooks",
            native_event_type=hook,
            raw_payload=payload,
            payload_version="codex-hooks.v1",
            native_event_id=None,
            native_id_scope="session",
            native_event_id_stable=False,
            source_session_id=session,
            source_project_ref=str(project),
        )
    )
    assert receipt.accepted, receipt
    return str(receipt.raw_event_id)


def existing_runtime_event_id(event_id: str) -> str:
    """Derive the runtime event ID used for a recorded event."""
    return "evt_" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:32]


def project_event_ids(project: Path, core: object) -> set[str]:
    """Read emitted event IDs for the fixture project."""
    from processforge_core.agents.hook_policy import HookDispatchPolicy

    rows = events(project)
    return {str(HookDispatchPolicy().event_id_value(row)) for row in rows}


def remove_project_event(project: Path, core: object, event_id: str) -> None:
    """Remove the selected project event to simulate a replay gap."""
    remove_event(project, event_id)


def read_checkpoint(workplace: Path, session: str, project: Path) -> dict[str, object]:
    """Read the replay checkpoint for the target session and project."""
    return json.loads(
        checkpoint_path(workplace, session, flow_root=project / ".pf").read_text(
            encoding="utf-8"
        )
    )


def append_malformed_raw_line(workplace: Path, project: Path, session: str) -> str:
    """Append malformed raw line to the fixture journal."""
    database = journal_path(project, "runtime/agent-events/hooks.sqlite3")
    # Deliberate fixture corruption, outside ordinary admitted journal writes.
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)
    ) as connection:
        with transaction(connection):
            cursor = connection.execute(
                "INSERT INTO receipts(raw_event_id,native_identity_key,raw_payload_hash,provider,adapter,session_id,project_ref,received_at) "
                "SELECT raw_event_id || '_malformed',NULL,raw_payload_hash,provider,adapter,session_id,project_ref,received_at "
                "FROM receipts WHERE session_id=? ORDER BY seq DESC LIMIT 1",
                (session,),
            )
            row = connection.execute(
                "SELECT raw_event_id FROM receipts WHERE seq=?", (cursor.lastrowid,)
            ).fetchone()
            connection.execute(
                "INSERT INTO raw_events VALUES (?,?)", (row[0], '{"malformed":')
            )
            connection.execute(
                "UPDATE journal_metadata SET value=CAST(value AS INTEGER)+1 WHERE key IN ('raw.history_count','history_count')"
            )
            return f"hooks.sqlite3:{cursor.lastrowid}"


def assert_failed_repair_checkpoint_stops_at_previous_success(
    workplace: Path, project: Path, core: object
) -> None:
    """Assert failed repair checkpoint stops at previous success."""
    session = "central-replay-repair-fail"
    raw_append(
        workplace,
        project,
        session,
        "SessionStart",
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": str(project),
            "session_id": session,
        },
    )
    baseline = replay_session_raw_records(
        workplace, core, session_id=session, project_ref=str(project)
    )
    assert baseline["status"] == "ok", baseline
    checkpoint_before = read_checkpoint(workplace, session, project)

    raw_append(
        workplace,
        project,
        session,
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-fail",
            "tool_name": "Bash",
            "tool_use_id": "tool-fail",
        },
    )
    failing_event = existing_runtime_event_id(
        f"codex:PostToolUse:{session}:turn-fail:tool-fail"
    )
    original_ingest = session_replay_module._ingest_derived_event

    def failing_ingest(
        derived: dict[str, object],
        replay_workplace: Path,
        replay_core: object,
        *,
        project_ref: str,
    ) -> dict[str, object]:
        if (
            derived.get("event_id")
            == f"codex:PostToolUse:{session}:turn-fail:tool-fail"
        ):
            raise PermissionError("synthetic repair failure")
        return original_ingest(
            derived, replay_workplace, replay_core, project_ref=project_ref
        )

    setattr(session_replay_module, "_ingest_derived_event", failing_ingest)
    try:
        failed = replay_session_raw_records(
            workplace, core, session_id=session, project_ref=str(project)
        )
    finally:
        session_replay_module._ingest_derived_event = original_ingest

    assert failed["status"] == "failed", failed
    assert failed["counts"]["failed"] == 1, failed
    checkpoint_after = read_checkpoint(workplace, session, project)
    assert (
        checkpoint_after["last_raw_location"] == checkpoint_before["last_raw_location"]
    ), checkpoint_after
    assert (
        checkpoint_after["last_raw_event_id"] == checkpoint_before["last_raw_event_id"]
    ), checkpoint_after
    assert failing_event not in project_event_ids(project, core)


def assert_malformed_raw_checkpoint_stops_at_previous_success(
    workplace: Path, project: Path, core: object
) -> None:
    """Assert malformed raw checkpoint stops at previous success."""
    session = "central-replay-malformed"
    raw_append(
        workplace,
        project,
        session,
        "SessionStart",
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": str(project),
            "session_id": session,
        },
    )
    baseline = replay_session_raw_records(
        workplace, core, session_id=session, project_ref=str(project)
    )
    assert baseline["status"] == "ok", baseline
    checkpoint_before = read_checkpoint(workplace, session, project)

    malformed_location = append_malformed_raw_line(workplace, project, session)
    failed = replay_session_raw_records(
        workplace, core, session_id=session, project_ref=str(project)
    )
    assert failed["status"] == "failed", failed
    assert failed["counts"]["failed"] == 1, failed
    checkpoint_after = read_checkpoint(workplace, session, project)
    assert (
        checkpoint_after["last_raw_location"] == checkpoint_before["last_raw_location"]
    ), checkpoint_after
    assert (
        checkpoint_after["last_raw_event_id"] == checkpoint_before["last_raw_event_id"]
    ), checkpoint_after
    assert checkpoint_after["last_raw_location"] != malformed_location, checkpoint_after


def assert_conversation_replay_repairs_transcript(
    workplace: Path, project: Path, core: ModuleType
) -> None:
    """Assert conversation replay repairs transcript."""
    session = "central-replay-conversation"
    raw_append(
        workplace,
        project,
        session,
        "SessionStart",
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": str(project),
            "session_id": session,
        },
    )
    raw_append(
        workplace,
        project,
        session,
        "UserPromptSubmit",
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-1",
            "prompt": "Replay this prompt.",
        },
    )
    raw_append(
        workplace,
        project,
        session,
        "Stop",
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-1",
            "last_assistant_message": "Replay this answer.",
        },
    )
    result = replay_session_raw_records(
        workplace, core, session_id=session, project_ref=str(project)
    )
    assert result["status"] == "ok" and result["counts"]["repaired"] == 3, result
    messages = core.load_chat_messages(project, session)
    assert [item["message"]["content"] for item in messages] == [
        "Replay this prompt.",
        "Replay this answer.",
    ], messages


def main() -> int:
    """Verify raw Codex event replay and checkpoint recovery."""
    runtime = runtime_bootstrap()
    core = runtime.core
    temporary = tempfile.TemporaryDirectory(prefix="pf-central-replay-")
    root = Path(temporary.name)
    try:
        workplace = root / "workplace"
        first, second = root / "first", root / "second"
        first.mkdir()
        second.mkdir()
        (first / "README.md").write_text("# first\n", encoding="utf-8")
        (second / "README.md").write_text("# second\n", encoding="utf-8")
        pf("workplace-init", "--workplace", str(workplace), "--apply")
        pf(
            "project-onboard",
            "--project-root",
            str(first),
            "--workplace",
            str(workplace),
            "--type",
            "generic-software-project",
            "--apply",
        )
        pf(
            "project-onboard",
            "--project-root",
            str(second),
            "--workplace",
            str(workplace),
            "--type",
            "generic-software-project",
            "--apply",
        )

        session = "central-replay-session"
        raw_append(
            workplace,
            first,
            session,
            "SessionStart",
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": str(first),
                "session_id": session,
            },
        )
        raw_append(
            workplace,
            first,
            session,
            "PostToolUse",
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(first),
                "session_id": session,
                "turn_id": "turn-1",
                "tool_name": "Bash",
                "tool_use_id": "tool-1",
            },
        )
        raw_append(
            workplace,
            first,
            session,
            "UndocumentedHook",
            {
                "hook_event_name": "UndocumentedHook",
                "cwd": str(first),
                "session_id": session,
                "value": "kept-raw",
            },
        )
        raw_append(
            workplace,
            second,
            session,
            "PostToolUse",
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(second),
                "session_id": session,
                "turn_id": "turn-x",
                "tool_name": "Bash",
                "tool_use_id": "tool-x",
            },
        )
        raw_append(
            workplace,
            second,
            "other-session",
            "SessionStart",
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": str(second),
                "session_id": "other-session",
            },
        )

        first_result = replay_session_raw_records(
            workplace, core, session_id=session, project_ref=str(first)
        )
        assert first_result["status"] == "ok", first_result
        assert first_result["counts"]["seen"] == 3, first_result
        assert first_result["counts"]["repaired"] == 2, first_result
        assert first_result["counts"]["unsupported_mapping"] == 1, first_result
        assert first_result["counts"]["denied"] == 0, first_result

        start_event = existing_runtime_event_id(f"codex:SessionStart:{session}::")
        tool_event = existing_runtime_event_id(
            f"codex:PostToolUse:{session}:turn-1:tool-1"
        )
        denied_tool_event = existing_runtime_event_id(
            f"codex:PostToolUse:{session}:turn-x:tool-x"
        )
        assert {start_event, tool_event}.issubset(project_event_ids(first, core))
        assert denied_tool_event not in project_event_ids(second, core)

        checkpoint = read_checkpoint(workplace, session, first)
        assert checkpoint["kind"] == "session-replay-checkpoint"
        counts = checkpoint["counts"]
        assert isinstance(counts, dict) and counts["denied"] == 0

        second_result = replay_session_raw_records(
            workplace, core, session_id=session, project_ref=str(first)
        )
        assert second_result["counts"]["present"] == 2, second_result
        assert second_result["counts"]["repaired"] == 0, second_result

        remove_project_event(first, core, tool_event)
        repaired = replay_session_raw_records(
            workplace, core, session_id=session, project_ref=str(first)
        )
        assert repaired["counts"]["repaired"] == 1, repaired
        assert tool_event in project_event_ids(first, core)

        assert_conversation_replay_repairs_transcript(workplace, first, core)
        assert_failed_repair_checkpoint_stops_at_previous_success(
            workplace, first, core
        )
        assert_malformed_raw_checkpoint_stops_at_previous_success(
            workplace, first, core
        )

    finally:
        temporary.cleanup()
    print("PASS: central session replay smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
