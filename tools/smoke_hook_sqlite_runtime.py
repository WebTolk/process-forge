#!/usr/bin/env python3
"""Ingress without history, live overrides, idle projections and Work recovery."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import processforge as core
from pf_runtime import host
from pf_runtime.codex_hooks import native_envelope
from process_execution_smoke_support import fixture
from smoke_conversation_completeness import setup_basic_project, transcript
from smoke_work_completion_recovery import interrupt, paths, prepare

from processforge_core.agents.hook_dispatch import RuntimeHookDispatcher
from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.composition import bind_process_events, bind_work_summaries
from processforge_core.configuration import ProjectPFConfig
from processforge_core.presentation.work_summaries import WorkSummaryRenderer
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.process_execution import ProcessExecutionService
from processforge_core.raw_hook_journal import RawHookJournal


def _fixture_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    envelope = native_envelope(payload)
    if envelope is None:
        raise AssertionError("The native hook adapter refused the fixture payload")
    return envelope


def main():
    """Exercise hook ingress, projection refresh and Work recovery in SQLite."""
    with tempfile.TemporaryDirectory(prefix="pf-sqlite-runtime-") as directory:
        workplace, project = setup_basic_project(Path(directory), "project")
        core.configuration_service(workplace / "configuration.yaml").update(
            {"logging.events": False, "logging.raw_hooks": False}
        )
        from processforge_core.agents.hook_policy import HookDispatchPolicy
        from processforge_core.work.consistency import RunTaskInputReader

        path = RunTaskInputReader().event_runtime_paths(project)[0]
        journal = ProcessEventRecorder().event_journal_for_project(project, workplace)
        raw_journal = RawHookJournal(storage_host=journal.storage_host)
        baseline = journal.count(path)
        start = _fixture_envelope(
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "cwd": str(project),
                "session_id": "live",
            }
        )
        prompt = _fixture_envelope(
            {
                "hook_event_name": "UserPromptSubmit",
                "cwd": str(project),
                "session_id": "live",
                "turn_id": "turn",
                "prompt": "Decision without optional history",
            }
        )
        with (
            patch.object(
                host,
                "rebuild_projection",
                side_effect=AssertionError("hook rebuilt history"),
            ),
            patch.object(
                host,
                "rebuild_stage_obligations",
                side_effect=AssertionError("hook rebuilt stages"),
            ),
            patch.object(
                ProcessEventJournal,
                "records",
                side_effect=AssertionError("hook scanned history"),
            ),
        ):
            first = host.ingest_event(start, workplace, core)
            repeated = host.ingest_event(start, workplace, core)
            captured = host.ingest_event(prompt, workplace, core)
        assert (
            first["accepted"]
            and repeated["deduplicated"]
            and captured["chat_message_ids"]
        )
        assert (
            transcript(project, "live")[0]["message"]["content"]
            == "Decision without optional history"
        )
        assert journal.count(path) == baseline
        pending = _fixture_envelope(
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(project),
                "session_id": "live",
                "tool_name": "Read",
                "tool_use_id": "pending-dispatch",
            }
        )
        with (
            patch.object(
                HookDispatchPolicy, "selected_hooks", return_value=[{"id": "test"}]
            ),
            patch.object(
                RuntimeHookDispatcher,
                "dispatch_hooks",
                side_effect=OSError("after admission, before dispatch"),
            ),
        ):
            try:
                host.ingest_event(pending, workplace, core)
            except OSError:
                pass
            else:
                raise AssertionError("dispatch interruption was swallowed")
        assert journal.pending_dispatch(path)
        with patch.object(
            RuntimeHookDispatcher, "dispatch_hooks", return_value=[]
        ) as dispatch:
            host.ingest_event(pending, workplace, core)
            assert dispatch.call_count == 1
        assert not journal.pending_dispatch(path)
        raw_path = project / ".pf/runtime/agent-events/hooks.sqlite3"
        assert raw_journal.count(raw_path) == 0
        with raw_journal.connection(
            raw_path, storage_host=raw_journal.storage_host
        ) as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM receipts WHERE pending_record IS NOT NULL"
                ).fetchone()[0]
                == 0
            )
        project_service = core.project_configuration_service(
            project / ".pf/configuration.yaml"
        )
        project_service.create()
        project_service.update({"logging.events": True})
        tool = _fixture_envelope(
            {
                "hook_event_name": "PostToolUse",
                "cwd": str(project),
                "session_id": "live",
                "tool_name": "Read",
                "tool_use_id": "read-1",
            }
        )
        host.ingest_event(tool, workplace, core)
        assert journal.count(path) == baseline + 1
        assert raw_journal.count(raw_path) == 0
        project_service.update({"logging.events": False, "logging.raw_hooks": True})
        tool["raw_payload"]["tool_use_id"] = "read-2"
        # Rebuild the adapter envelope so the trust boundary still verifies it.
        host.ingest_event(_fixture_envelope(tool["raw_payload"]), workplace, core)
        assert journal.count(path) == baseline + 1
        assert raw_journal.count(raw_path) == 1
        host.refresh_stage_obligations(project, core)
        projection = host.stage_obligations_path(project, core)
        before = projection.read_bytes()
        with patch.object(
            host,
            "stage_obligation_rows",
            side_effect=AssertionError("idle full stage rebuild"),
        ):
            ProcessEventRecorder().append_process_event(
                project, {"event_id": "evt_ordinary"}, dispatch=False
            )
            host.refresh_stage_obligations(project, core)
        assert projection.read_bytes() == before
        # New verification facts invalidate the projection even with history off.
        journal.append(
            path,
            {
                "event_id": "evt_verify",
                "event_type": "passed",
                "subject": "task",
                "data": {"verification_fingerprint": "fp"},
            },
            record=False,
        )
        with patch.object(
            host, "stage_obligation_rows", wraps=host.stage_obligation_rows
        ) as build:
            host.refresh_stage_obligations(project, core)
            assert build.call_count == 1
    with fixture() as (workplace, project, started):
        config = project / ".pf/configuration.yaml"
        import processforge_core.common.yaml_io as _core_common_yaml_io
        from processforge_core.work.consistency import RunTaskInputReader

        _core_common_yaml_io.write_yaml_file(
            config, ProjectPFConfig().with_changes({"logging.events": False}).to_dict()
        )
        journal = ProcessEventRecorder().event_journal_for_project(project, workplace)
        event_path = RunTaskInputReader().event_runtime_paths(project)[0]
        events_before = journal.count(event_path)
        service = bind_work_summaries(
            bind_process_events(
                ProcessExecutionService(project, workplace, core),
                ProcessEventRecorder(),
            ),
            WorkSummaryRenderer(),
        )
        _proof, evidence = prepare(service, started, project)
        intent = interrupt(service, started, project, evidence, "event", "after")
        result = bind_work_summaries(
            bind_process_events(
                ProcessExecutionService(project, workplace, core),
                ProcessEventRecorder(),
            ),
            WorkSummaryRenderer(),
        ).transition(run_id=started["run_id"], outcome="completed")
        assert result["action"] == "run_completed", result
        assert not paths(project, started)["intent"].exists()
        assert journal.count(event_path) == events_before
        assert all(
            journal.contains(event_path, event["event_id"])
            for event in intent["final"]["events"]
        )
    print(
        "PASS: raw/history off, live overrides, conversation delivery, no ingress rebuild/scan, unchanged tick and Work recovery without history"
    )


if __name__ == "__main__":
    main()
