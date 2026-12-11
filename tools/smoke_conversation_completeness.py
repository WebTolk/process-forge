#!/usr/bin/env python3
"""Focused proof for private, idempotent conversation capture."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Iterator, TypedDict, cast

from codex_exec_worker import capture_worker_input, prompt_payload
from pf_runtime.codex_hooks import native_envelope
from pf_runtime.provider_adapters import worker_input_summary
from processforge_subprocess import diagnostic_text, run_command
from smoke_hook_sqlite_support import event_path, history_records
from smoke_hook_sqlite_support import events as sqlite_events
from smoke_hook_sqlite_support import remove_event as sqlite_remove_event

from processforge_core.common.values import as_dict

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "processforge.py"


class _EventResult(TypedDict, total=False):
    accepted: bool
    status: str
    chat_message_ids: list[str]
    diagnostics: dict[str, object]


class _TranscriptRow(TypedDict, total=False):
    message_id: str
    message: dict[str, object]
    participant: dict[str, object]


def pf(*args: str, expect: int = 0) -> str:
    """Run the CLI against the smoke fixture and check its exit status."""
    result = run_command([sys.executable, str(CLI), *args], cwd=ROOT, timeout=120)
    if result.returncode != expect:
        raise AssertionError(
            f"expected {expect}: {' '.join(args)}\n{diagnostic_text(result)}"
        )
    return result.stdout


def write(path: Path, value: Mapping[str, object]) -> Path:
    """Write a synthetic event envelope in the fixture directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(value), ensure_ascii=False), encoding="utf-8")
    return path


def event(workplace: Path, payload: Mapping[str, object], path: Path) -> _EventResult:
    """Deliver one fixture event through the public runtime host command."""
    return json.loads(
        pf(
            "runtime-host",
            "event",
            "--workplace",
            str(workplace),
            "--input",
            str(write(path, payload)),
            "--json",
        )
    )


def transcript(project: Path, session: str) -> list[_TranscriptRow]:
    """Read the scoped conversation records from the fixture journal."""
    return cast(
        list[_TranscriptRow], history_records(event_path(project), "chat", session)
    )


def events(project: Path) -> list[dict[str, object]]:
    """Read event records in the fixture project."""
    return sqlite_events(project)


def events_text(project: Path) -> str:
    """Serialize the project event records for content assertions."""
    return json.dumps(events(project), ensure_ascii=False)


def chat_event_id(message_id: str) -> str:
    """Derive the process event ID for a chat message."""
    return (
        "evt_"
        + hashlib.sha256(
            ("chat.message.recorded:" + message_id).encode("utf-8")
        ).hexdigest()[:32]
    )


def event_count(project: Path, event_id: str) -> int:
    """Count project events with the selected event identity."""
    return sum(1 for item in events(project) if item.get("event_id") == event_id)


def remove_event(project: Path, event_id: str) -> None:
    """Remove the selected fixture event from the project journal."""
    sqlite_remove_event(project, event_id)


@contextlib.contextmanager
def patched_env(values: dict[str, str]) -> Iterator[None]:
    """Temporarily apply the fixture environment and restore prior values."""
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def assert_no_extra_content(project: Path, forbidden: list[str]) -> None:
    """Assert no extra content."""
    outbox = project / ".pf" / "runtime" / "hooks" / "outbox"
    visible = "\n".join(
        [
            events_text(project),
            "\n".join(
                path.read_text(encoding="utf-8", errors="replace")
                for path in sorted(outbox.glob("*.json"))
            )
            if outbox.is_dir()
            else "",
        ]
    )
    for marker in forbidden:
        if marker in visible:
            raise AssertionError(
                f"forbidden marker leaked into project-visible runtime output: {marker}"
            )


def setup_basic_project(
    root: Path, name: str, *, garage_hooks: bool = True
) -> tuple[Path, Path]:
    """Initialize a minimal workplace and project for conversation tests."""
    workplace, project = root / f"{name}-workplace", root / name
    project.mkdir()
    (project / "README.md").write_text("# fixture\n", encoding="utf-8")
    pf("workplace-init", "--workplace", str(workplace), "--apply")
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
    if garage_hooks:
        pf(
            "config",
            "update",
            "--workplace",
            str(workplace),
            "--key",
            "runtime.garage_hooks",
            "--value",
            "true",
        )
    return workplace, project


def setup_worker_project(root: Path) -> tuple[Path, Path, Path, str, str, str, str]:
    """Initialize a project with an executable process for worker tests."""
    workplace, project = setup_basic_project(root, "worker-project")
    # Complete worker contexts require a real immutable process definition.
    # This legacy batch deliberately uses a different per-task process.
    import processforge as core

    definition = dict(
        core.resolve_process_definition(project, "task-batch-execution").process
    )
    definition.update(id="prompt-only", name="Prompt-only fixture")
    process_path = project / "processes/custom/prompt-only.yaml"
    process_path.parent.mkdir(parents=True, exist_ok=True)
    import processforge_core.common.yaml_io as _core_common_yaml_io

    _core_common_yaml_io.write_yaml_file(process_path, definition)
    pf("project-context-refresh", "--project-root", str(project))
    second = root / "foreign-project"
    second.mkdir()
    (second / "README.md").write_text("# foreign\n", encoding="utf-8")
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
    run_id, task_id = "worker-run", "worker-task"
    report_rel = ".pf/artifacts/worker-report.md"
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        run_id,
        "--title",
        "Worker smoke",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        task_id,
        "--title",
        "Worker task",
        "--process",
        "prompt-only",
        "--execution-mode",
        "implementation",
        "--allowed-file",
        report_rel,
        "--required-output",
        f"id=worker-report,path={report_rel}",
        "--expected-report-language",
        "ru",
        "--expected-report-artifact",
        report_rel,
        "--apply",
    )
    pf(
        "worker-run",
        "prepare",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        "manual",
    )
    return workplace, project, second, run_id, task_id, "1", report_rel


def worker_input_capture(
    project: Path, run_id: str, task_id: str, attempt: str, report_rel: str
) -> _EventResult:
    """Capture prepared worker input with the fixture's attempt identity."""
    state_root = project / ".pf" / "runtime" / "agent-runs" / run_id / task_id
    payload = prompt_payload(
        project / ".pf" / "runs" / run_id / "worker-prompts" / f"{task_id}.md",
        project
        / ".pf"
        / "contexts"
        / "assignment-capsules"
        / f"{task_id}.capsule.yaml",
        state_root / "workspace-access.json",
    )
    with patched_env(
        {
            "PF_PROJECT_ROOT": str(project),
            "PF_RUN_ID": run_id,
            "PF_TASK_ID": task_id,
            "PF_WORKER_ATTEMPT": attempt,
            "PF_AGENT_RUN_DIR": str(state_root),
        }
    ):
        return cast(_EventResult, capture_worker_input(payload, project / report_rel))


def worker_envelope(
    project: Path,
    run_id: str,
    task_id: str,
    attempt: str,
    report_rel: str,
    event_type: str,
    content: str,
    *,
    source_project: Path | None = None,
    source_session: str | None = None,
    content_source: Mapping[str, object] | None = None,
    raw_extra: Mapping[str, object] | None = None,
    native_event_id: str | None = None,
) -> dict[str, object]:
    """Construct the native worker envelope needed by the capture scenarios."""
    role = "assistant" if event_type == "WorkerExpectedReportCaptured" else "system"
    kind = "pf_codex_exec_output" if role == "assistant" else "pf_codex_exec_input"
    provenance = (
        "pf_owned_output_file" if role == "assistant" else "pf_owned_safe_summary"
    )
    raw_payload: dict[str, object] = {
        "run_id": run_id,
        "task_id": task_id,
        "attempt": attempt,
        "expected_report": report_rel,
    }
    if role == "assistant":
        raw_payload.update(
            {
                "report_content": content,
                "report_hash": "sha256:"
                + hashlib.sha256(content.encode("utf-8")).hexdigest(),
            }
        )
    else:
        raw_payload.update(
            {
                "stdin_payload": "payload",
                "stdin_payload_hash": "sha256:"
                + hashlib.sha256(b"payload").hexdigest(),
            }
        )
    raw_payload.update(raw_extra or {})
    session = (
        source_session
        if source_session is not None
        else f"pf-worker:{run_id}:{task_id}:attempt:{attempt}"
    )
    return {
        "provider": "processforge",
        "adapter": "pf-codex-exec-worker",
        "native_event_type": event_type,
        "native_event_id": native_event_id
        or (
            f"worker-input:{run_id}:{task_id}:attempt:{attempt}"
            if event_type == "WorkerPromptPayloadSubmitted"
            else f"worker-output:{run_id}:{task_id}:attempt:{attempt}:{raw_payload.get('report_hash', '')}"
        ),
        "native_id_scope": "project",
        "native_event_id_stable": True,
        "source_session_id": session,
        "source_project_ref": str(source_project or project),
        "payload_version": "1",
        "raw_payload": raw_payload,
        "derived_conversation_messages": [
            {
                "message_role": role,
                "participant": {
                    "id": "processforge-runtime",
                    "type": "agent",
                    "role": "worker_launcher",
                }
                if role == "system"
                else {"id": task_id, "type": "agent", "role": "worker"},
                "session_id": session,
                "turn_id": f"worker-turn:{run_id}:{task_id}:attempt:{attempt}",
                "content": content,
                "content_source": dict(content_source or {})
                or {
                    "kind": kind,
                    "provider": "processforge",
                    "adapter": "pf-codex-exec-worker",
                    "native_event_type": event_type,
                    "content_provenance": provenance,
                },
                "delivery": {
                    "state": "complete",
                    "sequence": 1 if role == "assistant" else 0,
                    "final": True,
                },
            }
        ],
    }


def assert_denied(result: _EventResult, reason: str) -> None:
    """Verify that a recorded event did not add a transcript message."""
    diagnostics = as_dict(result.get("diagnostics"))
    conversation = as_dict(diagnostics.get("conversation"))
    if (
        not result.get("accepted")
        or result.get("chat_message_ids") != []
        or conversation.get("reason") != reason
    ):
        raise AssertionError(
            f"expected denied reason={reason}, got {json.dumps(result, ensure_ascii=False, sort_keys=True)}"
        )


def deliver_parallel(
    workplace: Path, payload: Mapping[str, object], first: Path, second: Path
) -> list[_EventResult]:
    """Deliver independent copies of one envelope in parallel CLI processes."""
    write(first, payload)
    write(second, payload)
    commands = [
        [
            sys.executable,
            str(CLI),
            "runtime-host",
            "event",
            "--workplace",
            str(workplace),
            "--input",
            str(first),
            "--json",
        ],
        [
            sys.executable,
            str(CLI),
            "runtime-host",
            "event",
            "--workplace",
            str(workplace),
            "--input",
            str(second),
            "--json",
        ],
    ]
    processes = [
        # The child uses the fixture's fixed executable and task arguments.
        subprocess.Popen(  # nosec B603
            command,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for command in commands
    ]
    results: list[_EventResult] = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=120)
        if process.returncode != 0:
            raise AssertionError(
                f"parallel delivery failed rc={process.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        results.append(json.loads(stdout))
    return results


def smoke_codex_user_prompt(root: Path) -> None:
    """Exercise Codex user prompt."""
    workplace, project = setup_basic_project(root, "codex-project")
    session = "conversation-session"
    started = {
        "provider": "codex",
        "adapter": "codex-hooks",
        "native_event_type": "SessionStart",
        "native_event_id": None,
        "native_id_scope": "session",
        "native_event_id_stable": False,
        "source_session_id": session,
        "source_project_ref": str(project),
        "payload_version": "codex-hooks.v1",
        "raw_payload": {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": session,
        },
        "derived_event": {
            "schema_version": 1,
            "event_type": "agent.session.started",
            "event_id": f"codex:SessionStart:{session}::",
            "project_root": str(project),
            "session_id": session,
            "agent_id": "codex",
            "source": {"adapter": "codex-hooks", "session_id": session},
        },
    }
    assert event(workplace, started, root / "start.json")["accepted"]

    prompt = native_envelope(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-1",
            "prompt": "Hello, capture this.",
        }
    )
    assert prompt is not None
    first = event(workplace, prompt, root / "prompt.json")
    repeated = event(workplace, prompt, root / "prompt-repeat.json")
    assert (
        len(first["chat_message_ids"]) == 1
        and first["chat_message_ids"] == repeated["chat_message_ids"]
    )
    rows = transcript(project, session)
    assert len(rows) == 1 and rows[0]["message"]["role"] == "user"
    assert "Hello, capture this." not in events_text(
        project
    ) and '"content_mode": "metadata_only"' in events_text(project)

    race_session = "conversation-race-session"
    race_prompt = native_envelope(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "session_id": race_session,
            "turn_id": "turn-race",
            "prompt": "Capture after start.",
        }
    )
    assert race_prompt is not None
    first_prompt = event(workplace, race_prompt, root / "race-prompt.json")
    repeated_prompt = event(workplace, race_prompt, root / "race-prompt-repeat.json")
    if len(first_prompt.get("chat_message_ids", [])) != 1:
        raise AssertionError(
            "first allowed native prompt did not register and capture its session"
        )
    if repeated_prompt.get("chat_message_ids") != first_prompt["chat_message_ids"]:
        raise AssertionError("first-hook registration duplicated a message")
    race_start = native_envelope(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": race_session,
        }
    )
    assert race_start is not None
    race_started = event(workplace, race_start, root / "race-start.json")
    if race_started["chat_message_ids"]:
        raise AssertionError(
            "late SessionStart recaptured the already delivered prompt"
        )
    race_after_start = event(
        workplace, race_prompt, root / "race-prompt-after-start.json"
    )
    if race_after_start["chat_message_ids"] != first_prompt["chat_message_ids"]:
        raise AssertionError(
            "flushed prompt and duplicate replay used different chat ids"
        )
    race_rows = transcript(project, race_session)
    assert len(race_rows) == 1 and race_rows[0]["message"]["role"] == "user"

    unsafe = {
        **prompt,
        "native_event_type": "Unsafe",
        "raw_payload": {"value": "kept raw"},
        "derived_conversation_messages": [
            {
                "message_role": "system",
                "participant": {"id": "system", "type": "system", "role": "system"},
                # public-cleanliness: allow-private-path-fixture
                "content": "C:\\Users\\private",
                "content_source": {"kind": "automatic"},
            }
        ],
    }
    denied = event(workplace, unsafe, root / "unsafe.json")
    assert_denied(denied, "provenance_rejected")
    assert len(transcript(project, session)) == 1

    stop = native_envelope(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-1",
            "last_assistant_message": "Main assistant final.",
        }
    )
    assert stop is not None
    first_stop = event(workplace, stop, root / "stop.json")
    repeated_stop = event(workplace, stop, root / "stop-repeat.json")
    assert (
        first_stop["chat_message_ids"] == repeated_stop["chat_message_ids"]
        and len(first_stop["chat_message_ids"]) == 1
    )
    rows = transcript(project, session)
    assert [row["message"]["role"] for row in rows] == ["user", "assistant"]

    subagent_stop = native_envelope(
        {
            "hook_event_name": "SubagentStop",
            "cwd": str(project),
            "session_id": session,
            "turn_id": "turn-1",
            "agent_id": "reviewer",
            "last_assistant_message": "Subagent final.",
        }
    )
    assert subagent_stop is not None
    subagent_result = event(workplace, subagent_stop, root / "subagent-stop.json")
    assert len(subagent_result["chat_message_ids"]) == 1
    rows = transcript(project, session)
    assert len(rows) == 3 and rows[-1]["participant"]["type"] == "subagent"
    assert "Main assistant final." not in events_text(
        project
    ) and "Subagent final." not in events_text(project)

    fallback_session = "conversation-end-fallback-session"
    fallback_start = native_envelope(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": fallback_session,
        }
    )
    assert fallback_start is not None
    event(workplace, fallback_start, root / "fallback-start.json")
    fallback_end = native_envelope(
        {
            "hook_event_name": "SessionEnd",
            "cwd": str(project),
            "session_id": fallback_session,
            "turn_id": "turn-final",
            "last_assistant_message": "Session end final.",
        }
    )
    assert fallback_end is not None
    fallback_result = event(workplace, fallback_end, root / "fallback-end.json")
    if len(fallback_result["chat_message_ids"]) != 1:
        raise AssertionError(
            f"expected SessionEnd fallback to capture one assistant message, got {json.dumps(fallback_result, ensure_ascii=False, sort_keys=True)}"
        )
    fallback_rows = transcript(project, fallback_session)
    assert (
        len(fallback_rows) == 1 and fallback_rows[0]["message"]["role"] == "assistant"
    )
    fallback_repeat = event(workplace, fallback_end, root / "fallback-end-repeat.json")
    if len(transcript(project, fallback_session)) != 1 or fallback_repeat.get(
        "chat_message_ids"
    ) not in ([], fallback_result["chat_message_ids"]):
        raise AssertionError("SessionEnd fallback duplicate was not idempotent")
    assert "Session end final." not in events_text(project)

    collision_session = "conversation-primary-fallback-collision-session"
    collision_start = native_envelope(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": collision_session,
        }
    )
    assert collision_start is not None
    event(workplace, collision_start, root / "collision-start.json")
    collision_stop = native_envelope(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": collision_session,
            "turn_id": "turn-collision",
            "last_assistant_message": "Primary final.",
        }
    )
    assert collision_stop is not None
    collision_stop_result = event(
        workplace, collision_stop, root / "collision-stop.json"
    )
    if len(collision_stop_result["chat_message_ids"]) != 1:
        raise AssertionError(
            f"expected Stop to capture primary assistant message, got {json.dumps(collision_stop_result, ensure_ascii=False, sort_keys=True)}"
        )
    collision_end = native_envelope(
        {
            "hook_event_name": "SessionEnd",
            "cwd": str(project),
            "session_id": collision_session,
            "turn_id": "turn-collision",
            "last_assistant_message": "Primary final.",
        }
    )
    assert collision_end is not None
    collision_end_result = event(workplace, collision_end, root / "collision-end.json")
    if collision_end_result["chat_message_ids"] != []:
        raise AssertionError(
            f"expected SessionEnd fallback to skip already captured primary final, got {json.dumps(collision_end_result, ensure_ascii=False, sort_keys=True)}"
        )
    collision_rows = transcript(project, collision_session)
    if len(collision_rows) != 1 or collision_rows[0]["message"]["role"] != "assistant":
        raise AssertionError(
            "SessionEnd fallback duplicated the primary Stop assistant message"
        )
    assert "Primary final." not in events_text(project)

    no_turn_collision_session = (
        "conversation-primary-fallback-no-turn-collision-session"
    )
    no_turn_collision_start = native_envelope(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": no_turn_collision_session,
        }
    )
    assert no_turn_collision_start is not None
    event(workplace, no_turn_collision_start, root / "no-turn-collision-start.json")
    no_turn_stop = native_envelope(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": no_turn_collision_session,
            "last_assistant_message": "No turn primary final.",
        }
    )
    assert no_turn_stop is not None
    no_turn_stop_result = event(
        workplace, no_turn_stop, root / "no-turn-collision-stop.json"
    )
    if len(no_turn_stop_result["chat_message_ids"]) != 1:
        raise AssertionError(
            f"expected no-turn Stop to capture primary assistant message, got {json.dumps(no_turn_stop_result, ensure_ascii=False, sort_keys=True)}"
        )
    no_turn_end = native_envelope(
        {
            "hook_event_name": "SessionEnd",
            "cwd": str(project),
            "session_id": no_turn_collision_session,
            "last_assistant_message": "No turn primary final.",
        }
    )
    assert no_turn_end is not None
    no_turn_end_result = event(
        workplace, no_turn_end, root / "no-turn-collision-end.json"
    )
    if no_turn_end_result["chat_message_ids"] != []:
        raise AssertionError(
            f"expected no-turn SessionEnd fallback to skip already captured primary final, got {json.dumps(no_turn_end_result, ensure_ascii=False, sort_keys=True)}"
        )
    no_turn_collision_rows = transcript(project, no_turn_collision_session)
    if (
        len(no_turn_collision_rows) != 1
        or no_turn_collision_rows[0]["message"]["role"] != "assistant"
    ):
        raise AssertionError(
            "No-turn SessionEnd fallback duplicated the primary Stop assistant message"
        )
    assert "No turn primary final." not in events_text(project)

    no_turn_fallback_session = "conversation-end-no-turn-fallback-session"
    no_turn_fallback_start = native_envelope(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": no_turn_fallback_session,
        }
    )
    assert no_turn_fallback_start is not None
    event(workplace, no_turn_fallback_start, root / "no-turn-fallback-start.json")
    no_turn_fallback_end = native_envelope(
        {
            "hook_event_name": "SessionEnd",
            "cwd": str(project),
            "session_id": no_turn_fallback_session,
            "last_assistant_message": "No turn fallback final.",
        }
    )
    assert no_turn_fallback_end is not None
    no_turn_fallback_result = event(
        workplace, no_turn_fallback_end, root / "no-turn-fallback-end.json"
    )
    if len(no_turn_fallback_result["chat_message_ids"]) != 1:
        raise AssertionError(
            f"expected no-turn SessionEnd fallback to capture one assistant message, got {json.dumps(no_turn_fallback_result, ensure_ascii=False, sort_keys=True)}"
        )
    no_turn_fallback_rows = transcript(project, no_turn_fallback_session)
    if (
        len(no_turn_fallback_rows) != 1
        or no_turn_fallback_rows[0]["message"]["role"] != "assistant"
    ):
        raise AssertionError(
            "No-turn SessionEnd fallback without primary did not capture the assistant message"
        )
    assert "No turn fallback final." not in events_text(project)

    lifecycle = native_envelope(
        {"hook_event_name": "SessionEnd", "cwd": str(project), "session_id": session}
    )
    assert lifecycle is not None
    event(workplace, lifecycle, root / "end.json")
    assert len(transcript(project, session)) == 3
    pf("events-validate", "--project-root", str(project))


def smoke_worker_capture(root: Path) -> None:
    """Exercise worker capture."""
    workplace, project, second, run_id, task_id, attempt, report_rel = (
        setup_worker_project(root)
    )
    session = f"pf-worker:{run_id}:{task_id}:attempt:{attempt}"

    input_result = worker_input_capture(project, run_id, task_id, attempt, report_rel)
    repeated_input = worker_input_capture(project, run_id, task_id, attempt, report_rel)
    assert (
        len(input_result["chat_message_ids"]) == 1
        and input_result["chat_message_ids"] == repeated_input["chat_message_ids"]
    )
    rows = transcript(project, session)
    assert len(rows) == 1 and rows[0]["message"]["role"] == "system"
    input_message = str(input_result["chat_message_ids"][0])
    input_event = chat_event_id(input_message)
    assert event_count(project, input_event) == 1
    input_payload = prompt_payload(
        project / ".pf" / "runs" / run_id / "worker-prompts" / f"{task_id}.md",
        project
        / ".pf"
        / "contexts"
        / "assignment-capsules"
        / f"{task_id}.capsule.yaml",
        project
        / ".pf"
        / "runtime"
        / "agent-runs"
        / run_id
        / task_id
        / "workspace-access.json",
    )
    input_hash = "sha256:" + hashlib.sha256(input_payload.encode("utf-8")).hexdigest()
    input_summary = worker_input_summary(
        run_id, task_id, attempt, input_hash, report_rel
    )
    input_raw = {"stdin_payload": input_payload, "stdin_payload_hash": input_hash}

    remove_event(project, input_event)
    recovered_input = worker_input_capture(
        project, run_id, task_id, attempt, report_rel
    )
    assert recovered_input["chat_message_ids"] == input_result["chat_message_ids"]
    assert (
        len(transcript(project, session)) == 1
        and event_count(project, input_event) == 1
    )

    forged_source = {
        "kind": "pf_codex_exec_input",
        "provider": "processforge",
        "adapter": "pf-codex-exec-worker",
        "native_event_type": "WorkerPromptPayloadSubmitted",
        "content_provenance": "operator_prompt",
    }
    forged = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerPromptPayloadSubmitted",
            input_summary,
            content_source=forged_source,
            raw_extra=input_raw,
        ),
        root / "forged-provenance.json",
    )
    assert_denied(forged, "provenance_rejected")
    assert len(transcript(project, session)) == 1

    forged_safe_summary = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerPromptPayloadSubmitted",
            "forged safe system summary",
            raw_extra=input_raw,
        ),
        root / "forged-safe-summary.json",
    )
    assert_denied(forged_safe_summary, "provenance_rejected")

    alternate_input_id = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerPromptPayloadSubmitted",
            input_summary,
            raw_extra=input_raw,
            native_event_id=f"worker-input:{run_id}:{task_id}:attempt:{attempt}:forged",
        ),
        root / "alternate-input-id.json",
    )
    assert_denied(alternate_input_id, "provenance_rejected")

    missing_session = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerPromptPayloadSubmitted",
            input_summary,
            source_session="",
            raw_extra=input_raw,
        ),
        root / "missing-session.json",
    )
    assert_denied(missing_session, "provenance_rejected")

    wrong_attempt = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            "2",
            report_rel,
            "WorkerPromptPayloadSubmitted",
            worker_input_summary(run_id, task_id, "2", input_hash, report_rel),
            raw_extra=input_raw,
        ),
        root / "wrong-attempt.json",
    )
    assert_denied(wrong_attempt, "session_not_authorized")

    foreign = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerPromptPayloadSubmitted",
            input_summary,
            source_project=second,
            raw_extra=input_raw,
        ),
        root / "foreign-project.json",
    )
    assert_denied(foreign, "session_not_authorized")
    assert transcript(second, session) == []

    concurrent_payload = worker_envelope(
        project,
        run_id,
        task_id,
        attempt,
        report_rel,
        "WorkerPromptPayloadSubmitted",
        input_summary,
        raw_extra=input_raw,
        native_event_id=f"worker-input:{run_id}:{task_id}:attempt:{attempt}",
    )
    parallel = deliver_parallel(
        workplace,
        concurrent_payload,
        root / "parallel-a.json",
        root / "parallel-b.json",
    )
    ids = [item["chat_message_ids"] for item in parallel]
    assert len(ids[0]) == 1 and ids[0] == ids[1]
    concurrent_message = str(ids[0][0])
    assert (
        sum(
            1
            for row in transcript(project, session)
            if row.get("message_id") == concurrent_message
        )
        == 1
    )
    assert event_count(project, chat_event_id(concurrent_message)) == 1

    report_content = "# Smoke worker report\n\nExact expected report content; workspace-access markers were withheld.\n"
    (project / report_rel).parent.mkdir(parents=True, exist_ok=True)
    (project / report_rel).write_text(report_content, encoding="utf-8")
    alternate_output_id = event(
        workplace,
        worker_envelope(
            project,
            run_id,
            task_id,
            attempt,
            report_rel,
            "WorkerExpectedReportCaptured",
            report_content,
            native_event_id=f"worker-output:{run_id}:{task_id}:attempt:{attempt}:forged",
        ),
        root / "alternate-output-id.json",
    )
    assert_denied(alternate_output_id, "provenance_rejected")
    collect = pf(
        "worker-run", "collect", "--project-root", str(project), "--task", task_id
    )
    assert "DONE: worker-task" in collect
    rows = transcript(project, session)
    assistant = [
        row for row in rows if row.get("message", {}).get("role") == "assistant"
    ]
    assert len(assistant) == 1 and assistant[0]["message"]["content"] == report_content
    assert "Exact expected report content." not in events_text(project)
    assert_no_extra_content(
        project,
        [
            "workspace-access",
            "workspace_access",
            "assignment capsule",
            # public-cleanliness: allow-private-path-fixture
            "C:\\Users\\private",
        ],
    )
    pf("events-validate", "--project-root", str(project))
    pf("events-validate", "--project-root", str(second))


def main() -> int:
    """Run both conversation scenarios in a disposable project fixture."""
    temporary = tempfile.TemporaryDirectory(prefix="pf-conversation-")
    root = Path(temporary.name)
    try:
        smoke_codex_user_prompt(root)
        smoke_worker_capture(root)
    finally:
        temporary.cleanup()
    print("PASS: conversation completeness smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
