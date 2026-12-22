"""Start admission, interruption recovery and immutable Work identities."""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
import time
from argparse import Namespace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from processforge_core.agents import hook_outbox
from processforge_core.agents.hook_dispatch import RuntimeHookDispatcher
from processforge_core.agents.hook_policy import HookDispatchPolicy
from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.configuration import ConfigurationProvider, PFConfig
from processforge_core.executions.model import ExecutionError
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.sqlite_storage import JournalError
from processforge_core.work.capsule_publication import publish_capsule_bytes
from processforge_core.work.start_intent import (
    RENDERING_START,
    StartIntentError,
    applied,
    find_pending,
    intent_path,
    pending_reason,
    read_record,
)
from processforge_core.work.start_publication import WorkStartPublicationService


class Journal(ProcessEventJournal):
    """Real SQLite journal; the unit fixture has no migration enrollment."""


class PublicationCase:
    """Model an interrupted Work start with real journal records."""

    def __init__(self, root: Path) -> None:
        """Create a scoped project and initialize the proposed publication."""
        self.root = root
        self.flow = root / ".pf"
        self.flow.mkdir(parents=True)
        (self.flow / "process-forge.yaml").write_text(
            "schema_version: 1\nproject:\n  id: fixture\n", encoding="utf-8"
        )
        self.run_path = self.flow / "runs/run/run.yaml"
        self.assignment_path = self.flow / "assignments/task.yaml"
        self.capsule = self.flow / "contexts/assignment-capsules/task.capsule.yaml"
        self.recorder = ProcessEventRecorder(
            journal=Journal(), configuration=ConfigurationProvider.pinned(PFConfig())
        )
        self.capsule_text = "capsule: immutable exact fixture bytes\n"
        pin = {
            "assignment_capsule": ".pf/contexts/assignment-capsules/task.capsule.yaml",
            "assignment_capsule_checksum": "sha256:"
            + hashlib.sha256(self.capsule_text.encode()).hexdigest(),
        }
        self.run = {
            "id": "run",
            "objective": "Create exact Work",
            "status": "in_progress",
            "created_at": "2026-11-02T00:00:00Z",
            "process_execution": pin,
        }
        self.assignment = {
            "id": "task",
            "run_id": "run",
            "objective": self.run["objective"],
            "status": "in_progress",
            "stage": "prepare",
            "process_execution": pin,
        }
        self.fail_target = ""
        self.fail_when = ""
        self.failed = False
        self.state_admission: list[bool] = []

    def atomic_text(self, path: Path, content: str) -> None:
        """Publish staged text and inject the configured publication fault."""
        target = path.name
        inject = target == self.fail_target and not self.failed
        if inject and self.fail_when == "before":
            self.failed = True
            raise OSError("injected publication failure")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if inject:
            self.failed = True
            raise OSError("injected publication failure")

    def state(self, **selectors: Any) -> dict[str, Any]:
        """Record admission ownership while returning Work publication state."""
        self.state_admission.append(ExecutionAdmission.held(self.root, None))
        reason = pending_reason(self.run_path, "fixture")
        return {
            "project": {"id": "fixture"},
            "execution_readiness": {"status": "blocked" if reason else "ready"},
            "blockers": [reason] if reason else [],
        }

    def emit(
        self,
        event_type: str,
        run: dict[str, Any],
        assignment: dict[str, Any],
        stage_id: str,
        *,
        outcome: str,
        previous_stage_id: str = "",
        next_stage_id: str = "",
        event_id: str | None = None,
    ) -> None:
        """Send a process event through the fixture's real journal recorder."""
        self.recorder.emit_process_event(
            self.root,
            event_type,
            assignment_id_value=assignment["id"],
            correlation_id="run-run",
            stage=stage_id,
            payload={"run_id": run["id"], "outcome": outcome},
            event_id=event_id,
        )

    def service(self) -> WorkStartPublicationService:
        """Build the Work start publisher with fixture dependencies."""
        return WorkStartPublicationService(
            run_path=lambda: lambda _: self.run_path,
            assignment_path=lambda: lambda _: self.assignment_path,
            atomic_yaml=lambda: (
                lambda path, value: self.atomic_text(path, yaml.safe_dump(value))
            ),
            atomic_text=lambda: self.atomic_text,
            write_task_index=lambda: (
                lambda _: self.atomic_text(
                    self.run_path.with_name("task-index.md"), "exact index\n"
                )
            ),
            emit=lambda: self.emit,
            state=lambda: self.state,
            write_projection=lambda: (
                lambda value: self.atomic_text(
                    self.flow / "artifacts/projections/process-execution-state.json",
                    json.dumps(value),
                )
            ),
        )

    def admission(self):
        """Open the fixture's event publication admission scope."""
        return self.recorder.publication(
            self.root, None, event_time=str(self.run["created_at"])
        )

    def start(self):
        """Publish the fixture's proposed Work start."""
        return self.service().publish(
            run_id="run",
            assignment_id="task",
            run=copy.deepcopy(self.run),
            assignment=copy.deepcopy(self.assignment),
            stage_id="prepare",
            objective=str(self.run["objective"]),
            stages=[{"id": "prepare"}],
            stage_override="",
            session_id="",
            project_id="fixture",
            capsule_text=self.capsule_text,
            request={},
            admission=self.admission,
        )

    def recover(self):
        """Find and replay the pending start for the fixture objective."""
        intent = find_pending(self.flow, str(self.run["objective"]), "fixture")
        assert intent is not None
        return self.service().replay(intent, session_id="", admission=self.admission)

    def event_ids(self):
        """Read the persisted event identifiers from the fixture journal."""
        path = self.recorder.inputs.event_runtime_paths(self.root)[0]
        with self.recorder.journal.connection(
            path, storage_host=self.recorder.journal.storage_host
        ) as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT event_id FROM admissions ORDER BY seq"
                )
            ]


@pytest.fixture
def case(tmp_path, monkeypatch):
    """Create an isolated start publication fixture with no selected hooks."""
    monkeypatch.setattr(HookDispatchPolicy, "selected_hooks", lambda *_: [])
    return PublicationCase(tmp_path / "project")


def test_admission_failure_precedes_all_authoritative_work(case, monkeypatch):
    """Refuse a Work start before authoritative writes when admission fails."""
    failure = ExecutionError("execution_activity_unknown")
    monkeypatch.setattr(
        case.recorder.journal, "connection", lambda *a, **kw: _Refused(failure)
    )
    with pytest.raises(ExecutionError) as caught:
        case.start()
    assert caught.value is failure
    assert not case.run_path.exists()
    assert not case.assignment_path.exists()
    assert not case.capsule.exists()
    assert not intent_path(case.run_path).exists()


class _Refused:
    def __init__(self, failure):
        self.failure = failure

    def __enter__(self):
        raise self.failure

    def __exit__(self, *_):
        return None


@pytest.mark.parametrize(
    "target",
    [
        "start-intent.json",
        "run.yaml",
        "task.yaml",
        "plan.md",
        "task-index.md",
        "process-execution-state.json",
        "start-applied.json",
    ],
)
@pytest.mark.parametrize("when", ["before", "after"])
def test_each_file_failure_replays_exact_identity(case, target, when):
    """Recover the same Work identity after each file publication failure."""
    case.fail_target, case.fail_when = target, when
    with pytest.raises(OSError, match="injected publication failure"):
        case.start()
    if target == "start-intent.json" and when == "before":
        assert not case.capsule.exists()
        assert case.start()["run_id"] == "run"
        return
    intent = read_record(intent_path(case.run_path))
    capsule = case.capsule.read_bytes() if case.capsule.exists() else None
    if target == "start-applied.json" and when == "after":
        assert applied(intent, case.run_path)
        assert pending_reason(case.run_path, "fixture") == ""
        return
    assert pending_reason(case.run_path, "fixture") == "work_start_publication_pending"
    result = case.recover()
    assert result["run_id"] == "run" and result["assignment_id"] == "task"
    assert applied(intent, case.run_path)
    assert case.capsule.read_bytes() == (capsule or case.capsule_text.encode())
    assert len(set(case.event_ids())) == len(case.event_ids()) == 4
    assert case.state_admission and not any(case.state_admission)
    assert RENDERING_START.get() is None


@pytest.mark.parametrize("position", [1, 2, 3, 4])
def test_event_interruption_rolls_back_batch_and_replays(case, monkeypatch, position):
    """Roll back interrupted event writes and replay them as one batch."""
    original = ProcessEventRecorder.emit_process_event
    seen = 0

    def interrupted(recorder, *args, **kwargs):
        nonlocal seen
        result = original(recorder, *args, **kwargs)
        seen += 1
        if seen == position:
            raise OSError("event interruption")
        return result

    with monkeypatch.context() as local:
        local.setattr(ProcessEventRecorder, "emit_process_event", interrupted)
        with pytest.raises(OSError, match="event interruption"):
            case.start()
    assert case.event_ids() == []
    capsule = case.capsule.read_bytes()
    assert case.recover()["action"] == "created_new"
    assert case.capsule.read_bytes() == capsule
    assert len(case.event_ids()) == 4


def test_projection_failure_does_not_duplicate_dispatch(case, monkeypatch):
    """Keep event dispatch singular when state projection fails."""
    monkeypatch.setattr(
        HookDispatchPolicy, "selected_hooks", lambda *_: [{"id": "hook"}]
    )
    dispatched = []
    monkeypatch.setattr(
        RuntimeHookDispatcher,
        "dispatch_hooks",
        lambda self, root, event, **kw: dispatched.append(event["event_id"]),
    )
    case.fail_target, case.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError):
        case.start()
    ids = case.event_ids()
    assert dispatched == ids and len(ids) == 4
    case.recover()
    assert dispatched == ids


def test_changed_authoritative_bytes_refuse_replay(case):
    """Reject replay if authoritative publication bytes have changed."""
    case.fail_target, case.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError):
        case.start()
    case.assignment_path.write_text("other: assignment\n", encoding="utf-8")
    before = case.capsule.read_bytes()
    with pytest.raises(StartIntentError, match="work_start_concurrent_change"):
        case.recover()
    assert case.capsule.read_bytes() == before
    assert pending_reason(case.run_path, "fixture") == "work_start_publication_pending"


def test_other_project_cannot_inherit_render_bypass(case, tmp_path):
    """Prevent one project from using another project's render bypass."""
    case.fail_target, case.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError):
        case.start()
    other = PublicationCase(tmp_path / "other")
    other.fail_target, other.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError):
        other.start()
    intent = read_record(intent_path(case.run_path))
    token = RENDERING_START.set((str(case.run_path), intent["checksum"]))
    try:
        assert pending_reason(case.run_path, "fixture") == ""
        assert (
            pending_reason(other.run_path, "fixture")
            == "work_start_publication_pending"
        )
    finally:
        RENDERING_START.reset(token)


def test_capsule_publish_is_atomic_and_does_not_clobber(tmp_path):
    """Publish capsule bytes atomically and preserve any existing file."""
    path = tmp_path / "capsule.yaml"
    with patch(
        "processforge_core.work.capsule_publication.os.link",
        side_effect=OSError("interrupted link"),
    ):
        with pytest.raises(OSError):
            publish_capsule_bytes(path, b"complete capsule\n")
    assert not path.exists() and list(tmp_path.iterdir()) == []
    publish_capsule_bytes(path, b"complete capsule\n")
    with pytest.raises(FileExistsError):
        publish_capsule_bytes(path, b"changed capsule\n")
    assert path.read_bytes() == b"complete capsule\n"


def test_real_work_retry_and_direct_worker_guard():
    """Exercise real Work retry and the direct worker's publication guard."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.prepared.input import semantic_input
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, _started):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        with patch.object(
            ProcessExecutionService,
            "_write_projection",
            side_effect=OSError("projection interrupted"),
        ):
            with pytest.raises(OSError, match="projection interrupted"):
                service.start(objective="Recover direct worker publication")
        paths = list((project / ".pf/runs").glob("*/start-intent.json"))
        intent = next(
            read_record(path)
            for path in paths
            if read_record(path).get("objective") == "Recover direct worker publication"
        )
        run, assignment = intent["run"], intent["assignment"]
        capsule_path = core.assignment_capsule_path(project, assignment["id"])
        capsule_bytes = capsule_path.read_bytes()
        state = service.state(run_id=run["id"], assignment_id=assignment["id"])
        assert state["execution_readiness"]["status"] == "blocked"
        assert (
            state["context"]["validation"]["reason"] == "work_start_publication_pending"
        )
        with pytest.raises(ValueError, match="work_start_publication_pending"):
            semantic_input(project, assignment, yaml.safe_load(capsule_bytes), core)
        fresh = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        assert (
            fresh.start(objective="Different request during pending start")["reason"]
            == "work_start_publication_pending"
        )
        rejected = fresh.start(
            objective=intent["objective"],
            scope_intent={"schema_version": 1, "assignment": {}},
        )
        assert rejected["reason"] == "scope_intent_mismatch"
        from process_execution_smoke_support import event_types

        selectors = {"run_id": run["id"], "assignment_id": assignment["id"]}
        folder = project / ".pf/runs" / run["id"]
        primary = folder / "start-intent.json"
        original = primary.read_bytes()
        files = [
            capsule_path,
            folder / "run.yaml",
            project / ".pf/assignments" / (assignment["id"] + ".yaml"),
            *(project / ".pf/runs/.start-publications").glob("*.json"),
        ]
        before = {path: path.read_bytes() for path in files}
        events = event_types(project)
        primary.unlink()
        reason = "work_start_intent_missing"
        blocked = fresh.state(**selectors)
        assert blocked["execution_readiness"]["status"] == "blocked"
        assert blocked["context"]["validation"]["reason"] == reason
        with pytest.raises(ValueError, match=reason):
            semantic_input(project, assignment, yaml.safe_load(capsule_bytes), core)
        assert fresh.transition(outcome="completed", **selectors)["reason"] == reason
        assert fresh.start(objective=intent["objective"])["reason"] == reason
        assert fresh.start(objective="Another Work")["reason"] == reason
        for apply in (False, True, True):
            assert fresh.start_publications(apply=apply)["reason"] == reason
        assert not primary.exists()
        assert {path: path.read_bytes() for path in files} == before
        assert event_types(project) == events
        primary.write_bytes(original)
        result = fresh.start(objective=intent["objective"])
        assert primary.read_bytes() == original
        assert event_types(project) == events
        assert result["run_id"] == run["id"]
        assert result["assignment_id"] == assignment["id"]
        assert capsule_path.read_bytes() == capsule_bytes
        assert (
            fresh.start(objective=intent["objective"])["action"] == "continue_existing"
        )
        assert result["context"]["validation"]["status"] == "valid"


@pytest.mark.parametrize("when", ["before", "after"])
def test_capsule_interruption_keeps_recoverable_exact_plan(case, monkeypatch, when):
    """Keep the exact recovery plan after capsule publication is interrupted."""
    original = publish_capsule_bytes

    def interrupted(path, raw):
        if when == "after":
            original(path, raw)
        raise OSError("capsule interruption")

    with monkeypatch.context() as local:
        local.setattr(
            "processforge_core.work.start_publication.publish_capsule_bytes",
            interrupted,
        )
        with pytest.raises(OSError, match="capsule interruption"):
            case.start()
    assert intent_path(case.run_path).exists()
    assert not case.run_path.exists()
    assert case.recover()["run_id"] == "run"
    assert case.capsule.read_bytes() == case.capsule_text.encode()


def test_dispatch_failure_keeps_pending_delivery_and_exact_retry(case, monkeypatch):
    """Retain pending delivery and retry the exact committed event."""
    monkeypatch.setattr(
        HookDispatchPolicy, "selected_hooks", lambda *_: [{"id": "hook"}]
    )
    delivered = []

    def dispatch(self, root, event, **kw):
        delivered.append(event["event_id"])
        if len(delivered) == 1:
            raise OSError("dispatch interruption")

    monkeypatch.setattr(RuntimeHookDispatcher, "dispatch_hooks", dispatch)
    with pytest.raises(OSError, match="dispatch interruption"):
        case.start()
    ids = case.event_ids()
    assert len(ids) == 4 and len(delivered) == 1
    assert pending_reason(case.run_path, "fixture") == "work_start_publication_pending"
    case.recover()
    assert case.event_ids() == ids
    assert delivered == [ids[0], *ids]
    path = case.recorder.inputs.event_runtime_paths(case.root)[0]
    assert case.recorder.journal.pending_dispatch(path) == []


def test_standalone_retry_delivers_the_committed_event(case, monkeypatch):
    """Deliver the committed event through standalone retry."""
    recorder = case.recorder
    path = recorder.inputs.event_runtime_paths(case.root)[0]
    event = {"event_id": "receipt-retry", "data": {"value": "original"}}
    monkeypatch.setattr(
        HookDispatchPolicy, "selected_hooks", lambda *_: [{"id": "hook"}]
    )

    def interrupt(self, project, pending, **options):
        assert recorder.journal.pending_dispatch(path) == [event]
        raise OSError("after durable admission")

    monkeypatch.setattr(RuntimeHookDispatcher, "dispatch_hooks", interrupt)
    with pytest.raises(OSError, match="after durable admission"):
        recorder.admit_process_event(case.root, event)

    delivered = []
    monkeypatch.setattr(HookDispatchPolicy, "selected_hooks", lambda *_: [])
    monkeypatch.setattr(
        RuntimeHookDispatcher,
        "dispatch_hooks",
        lambda self, project, pending, **options: delivered.append(pending),
    )
    retry = {**event, "data": {"value": "retry"}}
    assert not recorder.admit_process_event(case.root, retry)
    assert delivered == [event]
    assert recorder.journal.pending_dispatch(path) == []


def test_legacy_pending_routes_remain_bound_until_receipt(case):
    """Retain legacy route bindings until their delivery receipt exists."""
    recorder = case.recorder
    journal = recorder.journal
    path = recorder.inputs.event_runtime_paths(case.root)[0]
    event = {"event_id": "legacy-pending", "event_type": "assignment.completed"}
    assert journal.append(path, event, queue_dispatch=True)
    with pytest.raises(JournalError, match="journal_legacy_dispatch_targets_unknown"):
        journal.bind_dispatch_targets(path, event["event_id"], lambda: [])
    assert journal.pending_dispatch(path) == [event]
    routes = [{"id": "old target", "type": "outbox", "path": "old-outbox"}]
    assert (
        journal.bind_dispatch_targets(path, event["event_id"], lambda: routes) == routes
    )
    assert journal.pending_dispatch(path) == [event]
    (action,) = recorder.deliver_pending_event(case.root, journal, path, event)
    receipt = json.loads((case.root / action["result"]).read_bytes())
    payload = case.root / receipt["outbox"]
    assert payload.parent == case.flow / "old-outbox"
    assert receipt["payload_sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()
    assert json.loads(payload.read_bytes())["event"] == event
    assert journal.pending_dispatch(path) == []


def test_cli_reports_receipts_when_host_acknowledges_first(
    tmp_path, monkeypatch, capsys
):
    """Report the delivery receipt even when Host acknowledges first."""
    import processforge as core

    case = PublicationCase(tmp_path / "project")
    target = {
        "id": "admitted",
        "type": "outbox",
        "enabled": True,
        "event_types": ["assignment.completed"],
    }
    (case.flow / "hooks.yaml").write_text(
        yaml.safe_dump({"hooks": {"targets": [target]}}), encoding="utf-8"
    )
    recorder = case.recorder
    monkeypatch.setattr(core, "_process_event_recorder", recorder)
    monkeypatch.setattr(core, "_process_event_journal", recorder.journal)
    append = recorder.journal.append_for_dispatch

    def admit_then_flush(*args, **kwargs):
        inserted, pending = append(*args, **kwargs)
        if inserted and pending:
            core.flush_pending_event_dispatches(case.root)
            monkeypatch.setattr(
                hook_outbox,
                "_publish",
                lambda *a, **kw: pytest.fail("republished acknowledged file"),
            )
        return inserted, pending

    monkeypatch.setattr(recorder.journal, "append_for_dispatch", admit_then_flush)
    args = Namespace(
        project_root=str(case.root),
        event_type="assignment.completed",
        severity="info",
        session_id=None,
        assignment_id=None,
        since=None,
        dry_run=False,
        outbox=True,
    )
    assert core.command_hooks_dispatch(args) == 0
    output = capsys.readouterr().out.splitlines()
    assert "HOOK: admitted outbox outbox_written" in output
    event_id = next(
        line.removeprefix("EVENT: ") for line in output if line.startswith("EVENT: ")
    )
    key = hook_outbox.delivery_key(event_id, "admitted")
    receipt_path = f".pf/runtime/hooks/results/{key}.json"
    receipt = json.loads((case.root / receipt_path).read_bytes())
    assert (
        f"RESULT: {receipt_path}" in output and f"OUTBOX: {receipt['outbox']}" in output
    )
    assert (
        receipt["payload_sha256"]
        == hashlib.sha256((case.root / receipt["outbox"]).read_bytes()).hexdigest()
    )


def test_corrupt_intent_cannot_bypass_pending_readiness(case):
    """Keep readiness checks active when a pending intent is corrupt."""
    case.fail_target, case.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError):
        case.start()
    path = intent_path(case.run_path)
    intent = read_record(path)
    token = RENDERING_START.set((str(case.run_path), intent["checksum"]))
    try:
        intent["assignment"]["id"] = "different"
        path.write_text(json.dumps(intent), encoding="utf-8")
        assert pending_reason(case.run_path, "fixture") == "work_start_intent_invalid"
    finally:
        RENDERING_START.reset(token)
    before = case.capsule.read_bytes()
    with pytest.raises(StartIntentError):
        case.recover()
    assert case.capsule.read_bytes() == before


@pytest.fixture
def automatic_legacy_case(case):
    """Real legacy SQL history and automatic host; exclusion stays UNKNOWN."""
    from processforge_core.maintenance.backup import SQLiteBackupService
    from processforge_core.maintenance.contracts import (
        MigrationSafety,
        StorageMigrationContext,
        StoreTarget,
    )
    from processforge_core.maintenance.storage_migration import (
        StorageMigrationHost,
        StorageMigrationService,
    )
    from processforge_core.runtime.execution_admission import registry_file_lock

    path = case.recorder.inputs.event_runtime_paths(case.root)[0]
    case.recorder.journal.append_many(
        path,
        (
            {
                "event_id": f"old-{index}",
                "event_type": "history",
                "data": {"text": "old material " * 16},
            }
            for index in range(5000)
        ),
    )
    target = StoreTarget(
        "events", path, "runtime/events/events.sqlite3", "project", "fixture"
    )
    context = StorageMigrationContext(
        case.root, None, case.root / "device.yaml", (target,)
    )

    def unknown(selected):
        assert selected == context
        assert ExecutionAdmission.held(case.root, None)
        return MigrationSafety("unknown", "", ("fixture:no-managed-exclusion",))

    service = StorageMigrationService(
        backup=SQLiteBackupService(),
        admission=ExecutionAdmission(),
        registry_lock=registry_file_lock,
        safety=unknown,
    )
    host = StorageMigrationHost(context, service, _automatic=True)
    case.recorder = ProcessEventRecorder(
        journal=ProcessEventJournal(storage_host=host),
        configuration=ConfigurationProvider.pinned(PFConfig()),
    )
    return case, host, target


def test_publication_refuses_unmigrated_journal_without_historical_parity(
    automatic_legacy_case, monkeypatch
):
    """Refuse to publish with an unmigrated journal and no parity proof."""
    from processforge_core.maintenance import storage_migration as migration
    from processforge_core.maintenance.contracts import MaintenanceError

    case, host, _target = automatic_legacy_case
    calls = []
    original = host.service.ensure_ready

    def observed(context, **kwargs):
        calls.append(ExecutionAdmission.held(case.root, None))
        return original(context, **kwargs)

    monkeypatch.setattr(host.service, "ensure_ready", observed)
    monkeypatch.setattr(
        migration,
        "_parity",
        lambda *_: pytest.fail("ordinary event publication scanned history"),
    )
    with pytest.raises(MaintenanceError, match="storage_activity_unknown"):
        case.start()
    assert calls == [False]
    assert len(case.event_ids()) == 5000
    assert not case.run_path.exists()
    assert not case.assignment_path.exists()
    assert not case.capsule.exists()
    assert not intent_path(case.run_path).exists()
    assert not any(case.state_admission)


def workspace_scope(access):
    """Use an artifact-only scope with an explicit native report declaration."""
    report = ".pf/artifacts/workspace-scope/report.md"
    return {
        "schema_version": 1,
        "assignment": {
            "execution_mode": "assurance",
            "allowed_files": [".pf/artifacts/workspace-scope/**"],
            "allowed_read_files": ["**"],
            "allowed_actions": ["read", "write_artifact"],
            "forbidden_actions": ["write_product"],
            "workspace_access": copy.deepcopy(access),
            "expected_report": {"artifact": report},
            "required_outputs": [{"id": "report", "path": report}],
        },
    }


def test_workspace_access_reaches_governed_capsule_and_native_input():
    """Carry the selected workspace access into capsule and native input."""
    import processforge as core
    from garage_search_smoke_support import (
        register_fixture_resource,
        select_fixture_resource,
    )
    from process_execution_smoke_support import fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.prepared.input import semantic_input
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.context import fingerprint

    with fixture() as (workplace, project, _started):
        reference = register_fixture_resource(
            workplace,
            "docs-w7",
            "guide",
            {"guide.md": "# Synthetic W7 knowledge\n"},
            title="W7 synthetic guide",
        )
        definition = {
            "id": "w7-fixture-tool",
            "status": "configured",
            "command": "PrivateW7FixtureCommand",
            "scope": "project",
        }
        (workplace / "registries/tools.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "tools": [definition]}),
            encoding="utf-8",
        )
        (project / ".pf/project-overrides.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "kind": "processforge.project_overrides",
                    "overrides": {
                        "tools": [{"target": definition["id"], "mode": "extension"}]
                    },
                }
            ),
            encoding="utf-8",
        )
        select_fixture_resource(project, workplace, "docs-w7", "guide")
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        access = {
            "knowledge_resources": [reference],
            "templates": [],
            "tools": [definition["id"]],
            "mcp": [],
        }
        declaration = workspace_scope(access)
        original = copy.deepcopy(declaration)
        objective = "Propagate explicit workspace resources"
        result = service.start(objective=objective, scope_intent=declaration)
        assert result["action"] == "created_new", result
        assignment = core.load_yaml_document(
            project / ".pf/assignments" / (result["assignment_id"] + ".yaml")
        )
        capsule_path = core.assignment_capsule_path(project, result["assignment_id"])
        capsule_bytes = capsule_path.read_bytes()
        capsule = yaml.safe_load(capsule_bytes)
        contract = capsule["execution_contract"]
        assert declaration == original
        assert assignment["workspace_access"] == access
        assert capsule["workspace_access"] == access
        assert contract["workspace_access"] == access
        assert contract["assignment_intent"]["workspace_access"] == access
        assert contract["assignment_intent_checksum"] == fingerprint(
            contract["assignment_intent"]
        )
        assert assignment["process_execution"]["assignment_capsule_checksum"] == (
            "sha256:" + hashlib.sha256(capsule_bytes).hexdigest()
        )
        assert b"PrivateW7FixtureCommand" not in capsule_bytes
        prepared = semantic_input(project, assignment, capsule, core)
        assert prepared["resources"]["requested"] == access
        grants = prepared["resources"]["grants"]
        assert [row["id"] for row in grants["tools"]] == [definition["id"]]
        assert len(grants["knowledge_resources"]) == 1
        assert grants["templates"] == grants["mcp"] == []
        assert (
            service.start(objective=objective, scope_intent=declaration)["action"]
            == "continue_existing"
        )
        for changed_access in ({}, {**access, "tools": ["another-tool"]}):
            rejected = service.start(
                objective=objective, scope_intent=workspace_scope(changed_access)
            )
            assert rejected["reason"] == "scope_intent_mismatch", rejected
            assert capsule_path.read_bytes() == capsule_bytes


def test_workspace_access_changed_pending_retry_cannot_widen_capsule():
    """Keep capsule grants fixed when a pending request changes on retry."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, _started):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        objective = "Recover exact explicit resource request"
        declaration = workspace_scope({})
        with patch.object(
            ProcessExecutionService,
            "_write_projection",
            side_effect=OSError("resource publication interrupted"),
        ):
            with pytest.raises(OSError, match="resource publication interrupted"):
                service.start(objective=objective, scope_intent=declaration)
        pending = find_pending(project / ".pf", objective, core.project_id(project))
        assert pending is not None
        capsule = core.assignment_capsule_path(project, pending["assignment"]["id"])
        before = capsule.read_bytes()
        assert (
            service.start(
                objective=objective,
                scope_intent=workspace_scope({"tools": ["wider-tool"]}),
            )["reason"]
            == "scope_intent_mismatch"
        )
        assert capsule.read_bytes() == before
        retried = service.start(objective=objective, scope_intent=declaration)
        assert retried["run_id"] == pending["run"]["id"]
        assert retried["assignment_id"] == pending["assignment"]["id"]
        assert capsule.read_bytes() == before


@pytest.mark.parametrize("access", [{}, {"tools": []}])
def test_empty_workspace_request_keeps_prepared_grants_empty(access):
    """Prepare an empty grant set for an empty workspace access request."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.prepared.input import semantic_input
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, _started):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        result = service.start(
            objective="Explicit empty workspace request",
            scope_intent=workspace_scope(access),
        )
        assert result["action"] == "created_new", result
        assignment = core.load_yaml_document(
            project / ".pf/assignments" / (result["assignment_id"] + ".yaml")
        )
        capsule = yaml.safe_load(
            core.assignment_capsule_path(project, result["assignment_id"]).read_bytes()
        )
        prepared = semantic_input(project, assignment, capsule, core)
        assert not any(prepared["resources"]["requested"].values())
        assert not any(prepared["resources"]["grants"].values())


def test_unavailable_explicit_tool_still_fails_native_authorization():
    """Refuse native authorization for an explicitly unavailable tool."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.prepared.input import semantic_input
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, _started):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        result = service.start(
            objective="Request unavailable tool without authorizing it",
            scope_intent=workspace_scope({"tools": ["unavailable-w7-tool"]}),
        )
        assert result["action"] == "created_new", result
        assignment = core.load_yaml_document(
            project / ".pf/assignments" / (result["assignment_id"] + ".yaml")
        )
        capsule_path = core.assignment_capsule_path(project, result["assignment_id"])
        before = capsule_path.read_bytes()
        with pytest.raises(ValueError, match="resource_not_in_snapshot"):
            semantic_input(project, assignment, yaml.safe_load(before), core)
        assert capsule_path.read_bytes() == before


def test_sql_reservation_wait_does_not_hold_workplace_admission(
    automatic_legacy_case, monkeypatch
):
    """Release Workplace admission while an SQL reservation waits."""
    from processforge_core.database import SQLiteDriver
    from processforge_core.maintenance.contracts import MigrationSafety
    from processforge_core.maintenance.storage_migration import run_storage_migration

    case, _host, target = automatic_legacy_case
    # Establish a qualified store before testing ordinary SQL contention.
    # This fixture proves engine ordering, not deployed native retirement.
    with patch.object(
        _host.service,
        "safety",
        return_value=MigrationSafety("proven", "fixture-generation", ("engine",)),
    ):
        assert run_storage_migration(_host, operation="apply")["status"] == "ready"
    competing = sqlite3.connect(target.target, isolation_level=None)
    waiting = threading.Event()
    result, errors = [], []
    original = SQLiteDriver._connect

    def traced(driver, *args, **kwargs):
        connection = original(driver, *args, **kwargs)
        connection.set_trace_callback(
            lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None
        )
        return connection

    def publish():
        try:
            result.append(case.start())
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(SQLiteDriver, "_connect", traced)
    competing.execute("BEGIN IMMEDIATE")
    caller = threading.Thread(target=publish)
    caller.start()
    try:
        assert waiting.wait(5), "publication did not reach the real SQL reservation"
        assert not case.run_path.exists()
        with ExecutionAdmission().start(
            case.root, None, deadline=time.monotonic() + 0.5
        ):
            assert caller.is_alive()
    finally:
        competing.rollback()
        competing.close()
        caller.join(10)
    assert not caller.is_alive()
    assert not errors
    assert result[0]["action"] == "created_new"
    assert len(case.event_ids()) == 5004


@pytest.mark.parametrize("cut", ["capsule", "projection"])
def test_retry_rechecks_handoff_and_current_writers(cut):
    """Reject changed handoff bytes and a newly conflicting scope before replay."""
    import processforge as core
    from process_execution_smoke_support import event_types, fixture

    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, project, initial):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core), ProcessEventRecorder()
        )
        note = project / ".pf/handoffs/transfer.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_bytes(b"approved transfer")
        predecessor = core.assignment_capsule_path(project, initial["assignment_id"])
        scope = {
            "schema_version": 1,
            "assignment": {"allowed_files": ["scope/file.txt"]},
            "predecessor": {
                "run_id": initial["run_id"],
                "assignment_id": initial["assignment_id"],
                "capsule_checksum": "sha256:"
                + hashlib.sha256(predecessor.read_bytes()).hexdigest(),
            },
            "predecessor_handoff": ".pf/handoffs/transfer.md",
        }
        objective = "Replay a transferred writer"
        target = (
            "processforge_core.work.start_publication.publish_capsule_bytes"
            if cut == "capsule"
            else "processforge_core.process_execution.ProcessExecutionService._write_projection"
        )
        with patch(target, side_effect=OSError("interrupted")):
            with pytest.raises(OSError, match="interrupted"):
                service.start(objective=objective, scope_intent=scope)
        flow = project / ".pf"
        intent = find_pending(flow, objective, core.project_id(project))
        assert intent
        primary = flow / "runs" / intent["run"]["id"] / "start-intent.json"
        capsule = core.assignment_capsule_path(project, intent["assignment"]["id"])
        assignment = flow / "assignments" / (intent["assignment"]["id"] + ".yaml")
        persisted = [primary, capsule, primary.parent / "run.yaml", assignment]

        def state():
            return [
                p.read_bytes() if p.exists() else None for p in persisted
            ], event_types(project)

        before = state()
        if cut == "capsule":
            assert before[0][1:] == [None] * 3
        note.write_bytes(b"different content at same path")
        assert (
            service.start(objective=objective, scope_intent=scope)["reason"]
            == "predecessor_changed"
        )
        note.write_bytes(b"approved transfer")
        conflict = flow / "assignments/another-writer.yaml"
        conflict.write_text(
            yaml.safe_dump(
                {
                    "id": "another-writer",
                    "status": "in_progress",
                    "allowed_files": ["scope/**"],
                }
            ),
            encoding="utf-8",
        )
        assert (
            service.start(objective=objective, scope_intent=scope)["reason"]
            == "write_scope_overlap"
        )
        assert state() == before
        conflict.unlink()
        recovered = service.start(objective=objective, scope_intent=scope)
        assert recovered["run_id"] == intent["run"]["id"]
        assert recovered["assignment_id"] == intent["assignment"]["id"]
        assert primary.read_bytes() == before[0][0]
        assert capsule.read_bytes() == intent["capsule_text"].encode("utf-8")
        assert applied(intent, primary.parent / "run.yaml")
        if cut == "projection":
            assert state() == before


def test_standalone_adoption_does_not_invert_start_and_project(
    automatic_legacy_case, monkeypatch
):
    """Release project admission before waiting on a standalone publisher."""
    from concurrent.futures import ThreadPoolExecutor

    from processforge_core.maintenance.contracts import MigrationSafety
    from processforge_core.maintenance.storage_migration import run_storage_migration
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )
    from processforge_core.work import start_access

    case, host, _target = automatic_legacy_case
    with patch.object(
        host.service,
        "safety",
        return_value=MigrationSafety("proven", "fixture-generation", ("engine",)),
    ):
        assert run_storage_migration(host, operation="apply")["status"] == "ready"
    opening, released = threading.Event(), threading.Event()
    real_ready = host.service.ensure_ready
    real_lock = start_access.registry_file_lock
    tried = []

    def observe_ready(context, **kwargs):
        if not opening.is_set():
            assert not ExecutionAdmission.held(case.root, None)
            opening.set()
            assert released.wait(8)
        return real_ready(context, **kwargs)

    def observe_lock(path, **kwargs):
        if opening.is_set():
            busy = ExecutionAdmission.held(case.root, None)
            tried.append(busy)
            if not busy:
                released.set()
        return real_lock(path, **kwargs)

    def compete():
        owner = ProjectCoordinationStateService()
        route, refusal = owner.work_write_route(case.root, None, None)
        assert not refusal
        with start_access.admitted_start(case.root, None, owner, route):
            assert ExecutionAdmission.held(case.root, None)
            assert pending_reason(case.run_path, "fixture") == ""

    monkeypatch.setattr(host.service, "ensure_ready", observe_ready)
    monkeypatch.setattr(start_access, "registry_file_lock", observe_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(case.start)
        assert opening.wait(8)
        other = pool.submit(compete)
        assert first.result(timeout=12)["action"] == "created_new"
        other.result(timeout=12)
    assert tried == [True, False]
    assert len(case.event_ids()) == 5004
