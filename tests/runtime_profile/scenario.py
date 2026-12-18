"""Exercise published Runtime Inspector ticks in a disposable SQL project."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import processforge as core
from pf_runtime import host
from process_execution_smoke_support import PROCESS
from smoke_hook_outbox_delivery import configure
from smoke_prepared_execution_context import pf
from smoke_runtime_inspector_history import Fixture, Work, make_fixture

from processforge_core.prepared.input import verify_accepted_collection
from processforge_core.process_execution import ProcessExecutionService
from processforge_core.runtime.inspector import InspectorObservations
from processforge_core.work.worker_assignment import WorkerAssignmentService

TickResult = tuple[dict[str, Any], int]
Tick = Callable[[], TickResult]
Observer = Callable[[Path, str, Tick], TickResult]


def _start_work(fixture: Fixture, source: str) -> Work:
    """Start one governed Work with a required source and report."""
    report = ".pf/artifacts/tick-profile-report.md"
    work = ProcessExecutionService(fixture.project, fixture.workplace, core).start(
        objective="Profile Inspector collection recovery",
        process_id=str(PROCESS["id"]),
        scope_intent={
            "schema_version": 1,
            "assignment": {
                "allowed_files": [report],
                "allowed_read_files": [source],
                "required_sources": [source],
                "expected_report": {"artifact": report, "format": "markdown"},
                "required_outputs": [
                    {"id": "report", "path": report, "required": True}
                ],
            },
        },
    )
    assert work["action"] == "created_new", "The fixture Work was not created"
    return Work(work["run_id"], work["assignment_id"])


def _observe_phase(
    project: Path,
    phase: str,
    tick: Tick,
    observe: Observer,
    repeats: int,
    **overrides: object,
) -> None:
    """Check each measured Host result against the expected Inspector outcomes."""
    expected: dict[str, object] = {
        "runs": [],
        "start_allowed": False,
        "started": [],
        "running": [],
        "observed": [],
        "historical_observed": [],
        "recovery_required": [],
        "collected": [],
        "failed": [],
        **overrides,
    }
    expected_code = int(bool(expected["failed"]))
    expected_status = "failed" if expected_code else "ok"
    for number in range(repeats + 1):
        payload, code = observe(project, phase, tick)
        assert code == expected_code, f"{phase} returned an unexpected tick exit code"
        assert payload["status"] == expected_status, f"{phase} returned a bad status"
        assert payload["scheduler_status"] == "ok", f"{phase} degraded the scheduler"
        projects = payload["projects"]
        assert len(projects) == 1, f"{phase} returned an unexpected project count"
        item = projects[0]
        assert item["inspector"] == "tick", f"{phase} skipped the Inspector"
        assert not item.get("dispatch_failures"), f"{phase} failed hook dispatch"
        result = item["inspector_result"]
        # Later passes observe the refusal recorded by the first collection.
        observed = [] if phase == "refusal" and number == 0 else expected["observed"]
        for field, value in {**expected, "observed": observed}.items():
            assert result[field] == value, f"{phase} pass {number} has bad {field}"


def run_scenario(
    root: Path, *, repeats: int, subscribed: bool, observe: Observer
) -> None:
    """Observe idle, refused and recovered passes in a new empty fixture root."""
    if repeats < 0:
        raise ValueError("repeats must be nonnegative")
    root = root.resolve()
    if not root.is_dir() or any(root.iterdir()):
        raise ValueError("the fixture root must be an existing empty directory")

    fixture = make_fixture(root, 0)
    project = fixture.project
    if subscribed:
        configure(
            project,
            "exact",
            "wildcard",
            overrides={
                "exact": {"event_types": ["supervisor.tick.completed"]},
                "wildcard": {"event_types": ["*"]},
            },
        )
    else:
        configure(project)
    tick: Tick = partial(
        host.tick_payload,
        fixture.workplace,
        [project],
        core,
        director=False,
        inspector=True,
        presence=False,
        projection=False,
        inspector_observations=InspectorObservations(),
    )
    _observe_phase(project, "idle", tick, observe, repeats)

    source = project / ".pf/artifacts/tick-profile-input.txt"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"fixture input\n")
    work = _start_work(fixture, source.relative_to(project).as_posix())
    worker = ("--project-root", str(project), "--task", work.task)
    pf("worker-run", "start", *worker, "--driver", str(fixture.driver), "--wait")
    state = core.load_agent_run_state(project, work.run, work.task)
    assert state["status"] == "completed", "The fixture process did not complete"
    assert state["exit_code"] == 0, "The fixture process exited unsuccessfully"
    attempt = state["attempt"]
    assert type(attempt) is int and attempt > 0, "Invalid fixture attempt number"

    original = source.read_bytes()
    try:
        source.write_bytes(original + b"changed\n")
        _observe_phase(
            project,
            "refusal",
            tick,
            observe,
            repeats,
            runs=[work.run],
            observed=[work.task],
            failed=[work.task],
            recovery_required=[
                {
                    "task_id": work.task,
                    "attempt": str(attempt),
                    "reason": "required_source_changed",
                }
            ],
        )
    finally:
        source.write_bytes(original)

    pf("worker-run", "collect", *worker)
    task = WorkerAssignmentService().load(project, work.task)
    state = core.load_agent_run_state(project, work.run, work.task)
    proof = verify_accepted_collection(project, task, state, core)
    assert proof["status"] == "accepted", "Explicit collection proof was not accepted"
    identity = proof["identity"]
    assert (identity["run_id"], identity["assignment_id"], identity["attempt"]) == (
        work.run,
        work.task,
        attempt,
    ), "Collection accepted a different attempt"
    _observe_phase(
        project,
        "recovered",
        tick,
        observe,
        repeats,
        runs=[work.run],
        observed=[work.task],
        historical_observed=[work.task],
    )
