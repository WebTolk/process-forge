"""Actual job cadence, accumulated-history reads, and persistent job faults."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pf_runtime import host, service

from processforge_core.database import DatabaseError
from processforge_core.documents.parse_cache import YamlParseCache
from processforge_core.executions.model import ExecutionError
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.diagnostics import (
    ScopedMaintenanceError,
    maintenance_origin,
)
from processforge_core.runtime.health import RuntimeHealth, TickObservation
from processforge_core.runtime.inspector import InspectorObservations
from processforge_core.runtime.schedule import RuntimeSchedule
from processforge_core.work.consistency import RunTaskInputReader


def test_schedule_is_per_scope_and_starts_period_after_completion() -> None:
    """Track each schedule separately and count its period from completion."""
    now = [100.0]
    schedule = RuntimeSchedule(clock=lambda: now[0])
    assert all(type(period) is int for period in schedule.periods().values())
    assert schedule.due("projection", "first")
    now[0] = 140.0  # A slow pass must not create catch-up work.
    schedule.complete("projection", "first")
    assert not schedule.due("projection", "first")
    assert schedule.due("projection", "new-project")
    now[0] = 169.99
    assert not schedule.due("projection", "first")
    now[0] = 170.0
    assert schedule.due("projection", "first")
    schedule.retain_scopes([])
    assert schedule.due("projection", "first")
    periods = schedule.periods()
    periods["projection"] = 0
    assert schedule.periods()["projection"] == 30


@pytest.mark.parametrize("period", [0, -1, float("inf"), float("nan")])
def test_schedule_refuses_unbounded_cadence(period: float) -> None:
    """Reject an unbounded scheduler cadence."""
    with pytest.raises(ValueError):
        RuntimeSchedule(periods={"job": period})


def test_cache_shares_policy_within_the_existing_memory_limit() -> None:
    """Share the scheduler policy cache within its established memory limit."""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    cache = YamlParseCache(max_bytes=50000, max_entry_bytes=50000)
    policy = cache.policy(loader, yaml.load)
    assert policy is not None
    for _ in range(2):
        for number in range(40):
            value, _hit = cache.load(
                f"id: task-{number}\n", loader, yaml.load, policy=policy
            )
            assert value == {"id": f"task-{number}"}
    assert cache.info()["parses"] == 40
    assert cache.info()["hits"] == 40
    assert cache.info()["evictions"] == 0
    assert cache.info()["bytes"] <= 50000
    # The last reference drops the shared policy too; replacement and clear
    # must not accumulate definitions beyond the bounded retained entries.
    cache.max_entries = 1
    for number in range(40, 50):
        cache.load(f"id: task-{number}\n", loader, yaml.load, policy=policy)
        assert cache.info()["entries"] == 1
        assert cache.info()["bytes"] <= 50000
    cache.clear()
    assert cache.info()["bytes"] == 0 and cache.info()["entries"] == 0


def test_active_tasks_match_legacy_and_skip_full_terminal_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Match legacy active-task selection while skipping terminal bodies."""
    assignments = tmp_path / ".pf/assignments"
    assignments.mkdir(parents=True)
    cases: list[dict[str, Any]] = [
        {"id": "open", "status": "open", "history": [1]},
        {"id": "done", "status": "done", "history": [2]},
        {"id": "complete", "status": "completed"},
        {"id": "cancel", "status": "cancelled"},
        {"id": "fail", "status": "failed"},
        {"id": 123, "status": "blocked"},
        {"id": "unknown", "status": None},
        {"status": "open"},
    ]
    for index, data in enumerate(cases):
        (assignments / f"{index}.yaml").write_text(
            yaml.safe_dump(data), encoding="utf-8"
        )
    (assignments / "bad.yaml").write_text("history: [broken", encoding="utf-8")
    inputs = RunTaskInputReader()
    original = inputs._yaml_documents.load
    full_reads = []

    def load(path: Path) -> dict:
        full_reads.append(path.name)
        return original(path)

    monkeypatch.setattr(
        type(inputs._yaml_documents), "load", lambda _self, path: load(path)
    )
    terminal = {"done", "completed", "cancelled", "failed"}
    assert list(inputs.active_tasks(tmp_path)) == [
        data
        for data in cases
        if data.get("id") and str(data.get("status") or "") not in terminal
    ]
    assert full_reads == ["0.yaml", "5.yaml", "6.yaml"]
    # Recheck the full read instead of yielding the earlier header snapshot.
    monkeypatch.setattr(
        type(inputs._yaml_documents),
        "load",
        lambda *_: {"id": "finished", "status": "done"},
    )
    assert list(inputs.active_tasks(tmp_path)) == []


def test_runtime_obeys_core_periods_and_keeps_fault_until_same_job_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow Core schedule periods and retain faults until that job recovers."""
    now = [0.0]
    roots = [tmp_path / "first", tmp_path / "second"]
    runtime = service.RuntimeProcess.__new__(service.RuntimeProcess)
    runtime.workplace_root = tmp_path
    presence = []
    runtime.core = SimpleNamespace(
        update_stale_agent_presence=lambda *_: presence.append(now[0])
    )
    runtime._schedule = RuntimeSchedule(clock=lambda: now[0])
    runtime._init_diagnostics()
    runtime._inspector_observations = InspectorObservations()
    runtime.state_lock = threading.RLock()
    runtime.state = {"status": "ready"}

    def known() -> list[Path]:
        runtime._project_ids = {root: root.name for root in roots}
        return roots

    monkeypatch.setattr(runtime, "known_project_roots", known)
    monkeypatch.setattr(runtime, "observe_temporary_files", lambda _: {})
    calls = []
    fail_projection = [True]

    def tick(_workplace, selected, _core, **flags):
        calls.append((now[0], selected[0].name, flags))
        observation = flags["_observation"]
        for job in ("director", "inspector", "projection"):
            if not flags[job]:
                continue
            if job == "projection" and selected[0] == roots[0] and fail_projection[0]:
                observation.current = job
                raise OSError("projection unavailable")
            observation.results[job] = None
        if flags["inspector"]:
            item = {"inspector_result": {"failed": ["historical"]}}
            return {"projects": [item], "scheduler_status": "ok"}, 1
        return {"projects": [], "scheduler_status": "ok"}, 0

    monkeypatch.setattr(host, "tick_payload", tick)
    runtime.scheduler_pass()
    assert runtime.state["health"] == "ready"
    (warning,) = runtime.state["project_warnings"]
    assert warning["project_id"] == "first" and warning["operation"] == "projection"
    assert warning["code"] == "projection_io_failed"
    assert warning["observed_at"] and warning["next_action"]
    assert "projection unavailable" not in str(runtime.state)
    assert "last_scheduler_error" not in runtime.state
    for tick_time in range(2, 31, 2):
        now[0] = float(tick_time)
        if tick_time == 30:
            fail_projection[0] = False
        runtime.scheduler_pass()
        if tick_time < 30:
            assert runtime.state["health"] == "ready"
            assert runtime.state["project_warnings"] == [warning]
            jobs = runtime.state["scheduler"]["jobs"]
            assert jobs["projection"]["last_run"]
            assert jobs["projection"]["last_result"] == "failed"
            assert jobs["inspector"]["last_result"] == "ok"
            assert jobs["director"]["last_result"] == "ok"
    assert runtime.state["scheduler"]["jobs"]["projection"]["last_result"] == "ok"
    assert not runtime.state["project_warnings"]
    assert "project_errors" not in runtime.state
    assert runtime.state["health"] == "ready"
    for name in ("first", "second"):
        rows = [flags for _, root, flags in calls if root == name]
        assert sum(row["director"] for row in rows) == 4
        assert sum(row["inspector"] for row in rows) == 6
        assert sum(row["projection"] for row in rows) == 2
        assert not any(row["presence"] for row in rows)
        observed = [row["inspector_observations"] for row in rows if row["inspector"]]
        assert observed and all(
            value is runtime._inspector_observations for value in observed
        )
        assert all(
            row["inspector_observations"] is None
            for row in rows
            if not row["inspector"]
        )
    assert presence == [0, 6, 12, 18, 24, 30]
    roots.append(tmp_path / "new")
    now[0] = 32
    runtime.scheduler_pass()
    assert calls[-1][1] == "new" and calls[-1][2]["projection"]
    assert runtime.state["health"] == "ready"


def test_host_skips_optional_jobs_without_skipping_routing_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep routing admission active when the host disables optional jobs."""
    # The existing admission regressions exercise the default path; this checks
    # that cadence flags only skip observational work, not publication guards.
    import pf_native_control

    from processforge_core.project import configuration_inputs

    monkeypatch.setattr(pf_native_control, "current_entry", lambda: None)
    monkeypatch.setattr(
        configuration_inputs, "configuration_operation", lambda *_: nullcontext()
    )
    monkeypatch.setattr(host, "registration_admission", lambda *_: nullcontext())
    routed = []

    def route(*_args: Any) -> dict[str, Any]:
        routed.append(1)
        return {"project_id": "test", "effective_mode": "simple"}

    monkeypatch.setattr(host, "route_project", route)
    monkeypatch.setattr(host, "load_state", lambda workplace, *, prepare=False: {})
    monkeypatch.setattr(host, "remember_project", lambda *_: None)
    monkeypatch.setattr(host, "save_state", lambda *_: None)
    monkeypatch.setattr(
        host,
        "refresh_stage_obligations",
        lambda *_: pytest.fail("projection ran early"),
    )
    core = SimpleNamespace(
        update_stale_agent_presence=lambda *_: pytest.fail("presence repeated"),
        flush_pending_event_dispatches=lambda *_: None,
    )
    result, code = host.tick_payload(
        tmp_path, [tmp_path], core, projection=False, presence=False
    )
    assert code == 0 and result["scheduler_status"] == "ok" and len(routed) == 3


@pytest.mark.parametrize(
    "error",
    [
        ScopedMaintenanceError("execution_source_invalid", origin="project"),
        ScopedMaintenanceError("storage_identity_conflict", origin="project"),
        MaintenanceError("execution_storage_not_ready"),
        MaintenanceError("journal_migration_incomplete"),
        MaintenanceError("journal_migration_required"),
        MaintenanceError("migration_source_manifest_invalid"),
        MaintenanceError("project_journal_migration_required"),
        MaintenanceError("project_journal_plan_conflict"),
        MaintenanceError("storage_activity_unknown"),
        ExecutionError("execution_storage_not_ready"),
    ],
)
def test_project_storage_failure_survives_partial_coverage_and_stale_reads(
    tmp_path: Path, error: MaintenanceError | ExecutionError
) -> None:
    """An inaccessible route proves neither recovery nor scheduler failure."""
    health = RuntimeHealth()
    state: dict[str, Any] = {"status": "ready"}
    ids = {tmp_path: "registered"}
    health.tick(
        tmp_path, "registered", TickObservation(current="inspector"), error=error
    )
    health.registration([], ids, {tmp_path: "manifest_unavailable"}, None)
    health.registration([tmp_path], ids, {}, None, fresh=False)
    health.publish(state)
    assert state["health"] == "ready"
    assert {row["code"] for row in state["project_warnings"]} == {
        "manifest_unavailable",
        error.code,
    }
    health.registration([], {}, {}, "registration_budget_exceeded")
    health.publish(state)
    assert state["health"] == "degraded" and len(state["project_warnings"]) == 2
    health.registration([tmp_path], ids, {}, None)
    health.publish(state)
    assert state["health"] == "ready"
    assert [row["code"] for row in state["project_warnings"]] == [error.code]


@pytest.mark.parametrize(
    ("job", "error"),
    [
        ("director", DatabaseError("database_busy")),
        ("director", MaintenanceError("journal_migration_incomplete")),
        ("director", OSError("private lease failure")),
        ("inspector", DatabaseError("database_busy")),
        ("inspector", MaintenanceError("execution_source_invalid")),
        ("inspector", MaintenanceError("storage_identity_conflict")),
        (
            "inspector",
            ScopedMaintenanceError("storage_activity_unknown", origin="workplace"),
        ),
        ("inspector", MaintenanceError("history_workplace_registry_missing")),
        ("inspector", MaintenanceError("journal_unknown")),
        ("projection", RuntimeError("private unknown failure")),
    ],
)
def test_mixed_or_unknown_failure_requires_same_operation_recovery(
    tmp_path: Path, job: str, error: Exception
) -> None:
    """A project call can fail in a shared owner."""
    health = RuntimeHealth()
    state: dict[str, Any] = {"status": "ready"}
    health.tick(tmp_path, "id", TickObservation(current=job), error=error)
    health.tick(tmp_path, "id", TickObservation(results={"dispatch": None}), payload={})
    health.publish(state)
    assert state["health"] == "degraded" and not state["project_warnings"]
    assert job in state["last_scheduler_error"] and "private" not in str(state)
    health.tick(tmp_path, "id", TickObservation(results={job: None}), payload={})
    health.publish(state)
    assert state["health"] == "ready" and "last_scheduler_error" not in state


def test_unexplained_pass_and_project_refusal_recover_independently(
    tmp_path: Path,
) -> None:
    """Neither an empty pass nor an unrelated success proves recovery."""
    health = RuntimeHealth()
    state: dict[str, Any] = {"status": "ready"}
    health.project(tmp_path, "id", "projection", "storage_activity_unknown")
    health.tick(tmp_path, "id", TickObservation(), payload={"projects": []}, status=7)
    health.tick(tmp_path, "id", TickObservation(), payload={"projects": []})
    health.publish(state)
    assert "status 7" in state["last_scheduler_error"]
    assert state["health"] == "degraded"
    health.tick(
        tmp_path, "id", TickObservation(results={"inspector": None}), payload={}
    )
    health.publish(state)
    assert state["health"] == "ready"
    assert state["project_warnings"][0]["code"] == "storage_activity_unknown"
    health.project(tmp_path, "id", "projection", None)
    health.publish(state)
    assert not state["project_warnings"] and "project_errors" not in state


def test_ledger_failure_outlives_successful_project_and_idle_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a successful Ledger retry can restore the workplace."""
    now = [0.0]

    def presence(_workplace):
        if not now[0]:
            raise DatabaseError("database_busy")

    runtime = service.RuntimeProcess(
        tmp_path, SimpleNamespace(update_stale_agent_presence=presence), interval=1
    )
    runtime.state.update(status="ready", health="ready")
    runtime._schedule = RuntimeSchedule(clock=lambda: now[0])
    runtime._project_ids = {tmp_path: "registered"}
    monkeypatch.setattr(runtime, "known_project_roots", lambda: [tmp_path])
    monkeypatch.setattr(runtime, "observe_temporary_files", lambda _: {})

    def tick(*_args, _observation, **_kwargs):
        _observation.results["inspector"] = None
        return {"scheduler_status": "ok", "projects": []}, 0

    monkeypatch.setattr(host, "tick_payload", tick)
    for stamp in (0, 1, 4):
        now[0] = float(stamp)
        runtime.scheduler_pass()
        assert runtime.state["health"] == "degraded"
        assert "ledger_pass_failed" in runtime.state["last_scheduler_error"]
        assert runtime.state["scheduler"]["jobs"]["inspector"]["last_result"] == "ok"
        assert not runtime.state["project_warnings"]
    now[0] = 5
    runtime.scheduler_pass()
    assert "last_scheduler_error" not in runtime.state
    assert runtime.state["health"] == "ready"


def test_real_tick_publication_failure_keeps_prior_project_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail the final host publication after reading a valid initial registry."""
    from processforge_core.project import configuration_inputs

    project = tmp_path / "project"
    (project / ".pf").mkdir(parents=True)
    (project / ".pf/process-forge.yaml").write_text(
        "project:\n  id: verified\n", encoding="utf-8"
    )
    now = [0.0]
    reads: list[bool] = []

    def load(_workplace, *, prepare=False):
        reads.append(prepare)
        return {
            "projects": [{"project_root": str(project), "project_id": "verified"}],
            "sessions": {},
        }

    def publish(*_args):
        if now[0] == 0:
            raise OSError("private publication failure")

    def inspect(_args):
        if now[0] < 10:
            raise MaintenanceError("storage_resume_required")
        return {"failed": ["historical"]}

    core = SimpleNamespace(
        update_stale_agent_presence=lambda *_: None,
        flush_pending_event_dispatches=lambda *_: None,
        supervisor_tick_result=inspect,
    )
    runtime = service.RuntimeProcess(tmp_path, core, interval=1)
    runtime.state.update(status="ready", health="ready")
    runtime._schedule = RuntimeSchedule(clock=lambda: now[0])
    runtime._schedule.complete("projection", str(project))
    monkeypatch.setattr(runtime, "observe_temporary_files", lambda _: {})
    monkeypatch.setattr(host, "load_state", load)
    monkeypatch.setattr(host, "save_state", publish)
    monkeypatch.setattr(host, "registration_admission", lambda *_: nullcontext())
    monkeypatch.setattr(host, "remember_project", lambda *_: None)
    monkeypatch.setattr(
        host,
        "route_project",
        lambda *_: {"project_id": "verified", "effective_mode": "simple"},
    )
    monkeypatch.setattr(
        configuration_inputs, "configuration_operation", lambda *_: nullcontext()
    )
    runtime.scheduler_pass()
    assert reads == [False, True]
    assert runtime.state["health"] == "degraded"
    assert "scheduler_tick_failed" in runtime.state["last_scheduler_error"]
    assert "private" not in str(runtime.state["project_errors"])
    (warning,) = runtime.state["project_warnings"]
    assert warning["operation"] == "inspector"
    assert warning["code"] == "storage_resume_required"
    now[0] = 5
    runtime.scheduler_pass()
    assert runtime.state["health"] == "ready"
    assert "last_scheduler_error" not in runtime.state
    assert runtime.state["project_warnings"][0]["code"] == "storage_resume_required"
    now[0] = 10
    runtime.scheduler_pass()
    assert not runtime.state["project_warnings"]
    assert runtime.state["health"] == "ready"
    assert runtime.state["scheduler"]["jobs"]["inspector"]["last_result"] == "ok"


def test_director_refusal_and_pending_dispatch_recover_separately(
    tmp_path: Path,
) -> None:
    """A pending project delivery cannot explain a nonzero Director exit."""
    health = RuntimeHealth()
    state: dict[str, Any] = {"status": "ready"}
    check = TickObservation(current="director")
    check.finish("director_tick_failed")
    check.current = "dispatch"
    check.finish("dispatch_pending")
    health.tick(tmp_path, "id", check, payload={"scheduler_status": "failed"}, status=1)
    health.publish(state)
    assert state["health"] == "degraded"
    assert "director" in state["last_scheduler_error"]
    (warning,) = state["project_warnings"]
    assert warning["operation"] == "dispatch"
    assert warning["code"] == "dispatch_pending"

    health.tick(tmp_path, "id", TickObservation(results={"dispatch": None}), payload={})
    health.publish(state)
    assert not state["project_warnings"]
    assert state["health"] == "degraded"
    health.tick(tmp_path, "id", TickObservation(results={"director": None}), payload={})
    health.publish(state)
    assert state["health"] == "ready"
    assert "last_scheduler_error" not in state


@pytest.mark.parametrize(
    "scenario", ["page", "interrupted", "workplace", "replacement"]
)
def test_dispatch_warning_survives_other_pages_and_stays_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Only delivery of the failed page can clear a scheduled warning."""
    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.process_event_journal import ProcessEventJournal
    from processforge_core.project import configuration_inputs
    from processforge_core.runtime_service_state import RuntimeServiceStateStore

    project = tmp_path / "project"
    project.mkdir()
    path = project / "events.sqlite3"
    journal = ProcessEventJournal()
    recorder = ProcessEventRecorder(journal=journal)
    events = [{"event_id": f"private-{i}"} for i in range(201)]
    assert journal.append_many(path, events, queue_dispatch=True) == 201
    attempts: list[str] = []
    errors = {"private-0"}
    interrupted = scenario in {"interrupted", "workplace"}
    pending = journal.pending_dispatch

    def read(target, *, event_id=None):
        if (
            scenario == "workplace"
            and event_id in {"private-1", "manual-shared"}
            and errors
        ):
            raise ScopedMaintenanceError("execution_source_invalid", origin="workplace")
        return pending(target, event_id=event_id)

    monkeypatch.setattr(journal, "pending_dispatch", read)

    def deliver(_project, owner, target, event):
        key = event["event_id"]
        attempts.append(key)
        if key in errors:
            raise OSError("private dispatch detail")
        if interrupted and key in {"private-1", "manual-db"} and errors:
            raise DatabaseError("database_busy")
        owner.complete_dispatch(target, key)
        return []

    binding_unavailable = False

    def flush(root):
        if scenario == "workplace" and not errors:
            with maintenance_origin("workplace"):
                pass
            if binding_unavailable:
                raise ScopedMaintenanceError(
                    "execution_source_invalid", origin="project"
                )
        recorder.flush_pending_dispatches(root, journal, path, limit=100)

    monkeypatch.setattr(recorder, "deliver_pending_event", deliver)
    monkeypatch.setattr(
        RunTaskInputReader, "event_runtime_paths", lambda *_: (path, None)
    )
    monkeypatch.setattr(host, "event_journal", lambda *_: journal)
    monkeypatch.setattr(host, "registration_admission", lambda *_: nullcontext())
    monkeypatch.setattr(
        host,
        "route_project",
        lambda *_: {"project_id": "p", "effective_mode": "simple"},
    )
    monkeypatch.setattr(host, "load_state", lambda *a, **kw: {})
    monkeypatch.setattr(host, "save_state", lambda *_: None)
    monkeypatch.setattr(host, "remember_project", lambda *_: None)
    monkeypatch.setattr(
        configuration_inputs, "configuration_operation", lambda *_: nullcontext()
    )
    core = SimpleNamespace(
        update_stale_agent_presence=lambda *_: None,
        flush_pending_event_dispatches=flush,
        supervisor_tick_result=lambda *_: {"failed": []},
    )
    runtime = service.RuntimeProcess(tmp_path, core, interval=1)
    runtime.state.update(status="ready", health="ready")
    runtime._project_ids = {project: "p"}
    now = [0.0]
    runtime._schedule = RuntimeSchedule(clock=lambda: now[0])
    runtime._schedule.complete("projection", str(project))
    monkeypatch.setattr(runtime, "known_project_roots", lambda: [project])
    monkeypatch.setattr(runtime, "observe_temporary_files", lambda _: {})

    def tick(stamp: float, *, database_failure: bool = False) -> list[str]:
        now[0] = stamp
        runtime.scheduler_pass()
        snapshot = runtime._snapshot()
        if database_failure:
            assert snapshot["health"] == "degraded"
            assert "dispatch: dispatch_failed" in snapshot["last_scheduler_error"]
        else:
            assert snapshot["health"] == "ready"
            assert "last_scheduler_error" not in snapshot
        assert "private-" not in str(snapshot)
        assert "private dispatch detail" not in str(snapshot)
        return [w["code"] for w in snapshot["project_warnings"]]

    assert tick(0, database_failure=interrupted) == ["dispatch_pending"]
    first = {"workplace": 1, "interrupted": 2}.get(scenario, 100)
    assert attempts == [e["event_id"] for e in events[:first]]
    service.save_service_state(tmp_path, core, runtime._snapshot())
    saved = RuntimeServiceStateStore().read(service.service_path(tmp_path))
    if interrupted:
        assert saved["health"] == "degraded"
        assert "dispatch: dispatch_failed" in saved["last_scheduler_error"]
    else:
        (report,) = saved["last_scheduler_result"]["projects"]
        assert report["dispatch_failure_count"] == 1
    assert saved["project_warnings"][0]["code"] == "dispatch_pending"
    assert "private-" not in str(saved) and "private dispatch detail" not in str(saved)
    errors.clear()
    due = 5
    if scenario == "workplace":
        # The shared identity is verified before the local binding fails.
        binding_unavailable = True
        assert tick(due) == ["execution_source_invalid"]
        binding_unavailable = False
        due += 5
    if scenario == "replacement":
        # The first attempt to verify a receipt cannot access the original store.
        parked = path.rename(tmp_path / "source.sqlite3")
        assert tick(due) == ["dispatch_io_failed"]
        assert not path.exists()
        assert journal.append(path, {"event_id": "different-store"})
        assert tick(due + 5) == ["journal_dispatch_identity_changed"]
        path.rename(tmp_path / "replacement.sqlite3")
        parked.rename(path)
        due += 10

    assert tick(due) == ["dispatch_pending"]
    assert attempts[first:] == [e["event_id"] for e in events[100:200]]
    assert journal.pending_dispatch(path, event_id="private-0") == [events[0]]
    if interrupted:
        # The original page stopped at the second event. Its unvisited tail
        # follows the end of the current cursor window.
        assert tick(due + 5) == ["dispatch_pending"]
        assert attempts[-1] == "private-200"
        due += 5
    assert tick(due + 5) == []
    if interrupted:
        assert attempts[-100:] == [e["event_id"] for e in events[:100]]
    else:
        assert attempts[-2:] == ["private-0", "private-200"]
    assert not journal.pending_dispatch(path)

    # A healthy pass needs no recovery query. Manual ticks keep their own detail.
    monkeypatch.setattr(
        journal, "dispatch_boundary", lambda *a, **kw: pytest.fail("unexpected probe")
    )
    assert tick(due + 10) == []
    assert journal.append(path, {"event_id": "manual"}, queue_dispatch=True)
    errors.add("manual")
    payload, code = host.tick_payload(
        tmp_path, [project], core, projection=False, presence=False
    )
    assert code == 1
    assert payload["projects"][0]["dispatch_failures"] == [
        {"event_id": "manual", "reason": "private dispatch detail"}
    ]
    if scenario == "workplace":
        assert journal.append(path, {"event_id": "manual-shared"}, queue_dispatch=True)
        payload, code = host.tick_payload(
            tmp_path, [project], core, projection=False, presence=False
        )
        assert code == 1
        assert payload["projects"][0]["dispatch_failures"] == [
            {"event_id": "manual", "reason": "private dispatch detail"},
            {"event_id": "manual-shared", "reason": "execution_source_invalid"},
        ]
    if interrupted:
        assert journal.append(path, {"event_id": "manual-db"}, queue_dispatch=True)
        with pytest.raises(DatabaseError, match="^database_busy$"):
            host.tick_payload(
                tmp_path, [project], core, projection=False, presence=False
            )


def test_dispatch_boundary_tracks_failures_not_newer_work(tmp_path: Path) -> None:
    """Keep earlier failures across wraparound and refuse missing or changed stores."""
    from processforge_core.process_event_journal import ProcessEventJournal
    from processforge_core.sqlite_storage import JournalError

    path = tmp_path / "events.sqlite3"
    other = tmp_path / "other.sqlite3"
    journal = ProcessEventJournal()
    events = [{"event_id": key} for key in ("first", "second", "newer")]
    for store in (path, other):
        journal.append_many(store, events, queue_dispatch=True)
    positions = dict(journal.next_dispatch_page(path))
    boundary = positions["second"]
    assert positions["first"].with_previous(boundary) == boundary
    with pytest.raises(FileNotFoundError):
        journal.dispatch_boundary(tmp_path / "absent.sqlite3", boundary)
    with pytest.raises(JournalError, match="journal_dispatch_identity_changed"):
        journal.dispatch_boundary(other, boundary)
    journal.complete_dispatch(path, "second")
    assert journal.dispatch_boundary(path, boundary) == boundary
    journal.complete_dispatch(path, "first")
    assert journal.dispatch_boundary(path, boundary) is None
    assert journal.pending_dispatch(path) == [events[-1]]
