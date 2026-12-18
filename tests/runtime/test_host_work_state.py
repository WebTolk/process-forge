"""Cover the Runtime Host's Work projection and published obligation reads."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from pf_runtime import host

from processforge_core.runtime.work_state import project_current_work_state

IDENTITY = {
    "process_id": "flow",
    "run_id": "run",
    "task_id": "task",
    "stage_id": "build",
}


def _selected_state(stage_id: str = "") -> dict[str, Any]:
    state: dict[str, Any] = {
        "action": "work_blocked",
        "process": {"id": IDENTITY["process_id"]},
        "run": {"id": IDENTITY["run_id"]},
        "assignment": {"id": IDENTITY["task_id"]},
        "gates": {"entry": [{"id": "pinned-entry"}], "exit": [{"id": "pinned-exit"}]},
        "blockers": [{"code": "stage_marked_blocked"}],
    }
    if stage_id:
        state["stage"] = {"id": stage_id}
    return state


def test_selected_work_uses_pinned_gates_and_exact_obligation_identity() -> None:
    execution: list[dict[str, Any]] = [
        {**IDENTITY, "task_id": "other", "worker_status": "running"},
        {**IDENTITY, "stage_id": "previous", "worker_status": "running"},
        {**IDENTITY, "stage": {"exit_gates": ["live-exit"]}, "worker_status": "idle"},
    ]
    matching_rows = [
        {**IDENTITY, "id": "output", "freshness": "current"},
        {**IDENTITY, "id": "verification", "freshness": "current"},
    ]
    rows = [{**IDENTITY, key: "different", "freshness": "stale"} for key in IDENTITY]
    declarative = _selected_state(IDENTITY["stage_id"])

    state = project_current_work_state(
        project_id="project",
        execution=execution,
        declarative_state=declarative,
        projection={"status": "stale", "obligations": [*rows, *matching_rows]},
        presence_records=[],
        latest_event={},
    )

    assert state["active_process"] == IDENTITY["process_id"]
    assert state["run"] == IDENTITY["run_id"]
    assert state["task"] == state["assignment"] == IDENTITY["task_id"]
    assert state["active_stage"] == IDENTITY["stage_id"]
    assert state["stage_contract"] == {
        "entry_gates": declarative["gates"]["entry"],
        "exit_gates": declarative["gates"]["exit"],
    }
    assert state["blockers"] == declarative["blockers"]
    assert state["process_execution"] == declarative
    assert state["automation_bindings"] == matching_rows
    assert state["freshness"] == "current"
    assert state["execution"] == execution
    assert [worker["status"] for worker in state["workers"]] == [
        "running",
        "running",
        "idle",
    ]


@pytest.mark.parametrize("physical_task", ["task", "other"])
def test_missing_stage_uses_only_same_work_mapping(physical_task: str) -> None:
    legacy = {**IDENTITY, "stage_id": "legacy"}
    obligation = {**legacy, "freshness": "current"}
    declarative = _selected_state()

    state = project_current_work_state(
        project_id="project",
        execution=[
            {**legacy, "task_id": "neighbor", "stage_id": "neighbor-stage"},
            {**legacy, "task_id": physical_task, "stage": {"entry_gates": ["mapped"]}},
        ],
        declarative_state=declarative,
        projection={"status": "current", "obligations": [obligation]},
        presence_records=[],
        latest_event={},
    )

    assert state["assignment"] == IDENTITY["task_id"]
    if physical_task == IDENTITY["task_id"]:
        assert state["active_stage"] == "legacy"
        assert state["automation_bindings"] == [obligation]
        assert state["stage_contract"] == {"entry_gates": ["mapped"], "exit_gates": []}
    else:
        assert state["active_stage"] == ""
        assert state["automation_bindings"] == []
        assert state["stage_contract"] == {
            "entry_gates": declarative["gates"]["entry"],
            "exit_gates": declarative["gates"]["exit"],
        }


@pytest.mark.parametrize(
    ("projection_status", "row_freshness", "expected"),
    [
        ("stale", ["current", "stale"], "stale"),
        ("stale", ["stale", "missing"], "missing"),
        ("stale", ["missing", "stale", "invalid"], "invalid"),
        ("missing", [], "missing"),
        ("invalid", [], "invalid"),
    ],
)
def test_stage_obligations_freshness_preserves_priority(
    projection_status: str, row_freshness: list[str], expected: str
) -> None:
    state = project_current_work_state(
        project_id="project",
        execution=[dict(IDENTITY)],
        declarative_state=_selected_state(IDENTITY["stage_id"]),
        projection={
            "status": projection_status,
            "obligations": [
                {**IDENTITY, "freshness": freshness} for freshness in row_freshness
            ],
        },
        presence_records=[],
        latest_event={},
    )

    assert state["freshness"] == expected


def test_recommended_work_keeps_project_facts_isolated() -> None:
    obligation = {**IDENTITY, "freshness": "stale"}
    facts: dict[str, Any] = {
        "execution": [{**IDENTITY, "stage": {"exit_gates": ["live"]}}],
        "declarative_state": {"action": "start_recommended"},
        "projection": {"status": "stale", "obligations": [obligation]},
        "presence_records": [
            {"project_id": "left", "session_id": "left-session"},
            {"project_id": "right", "session_id": "right-session"},
        ],
        "latest_event": {"time": "2026-01-01T00:00:00Z"},
    }
    before = deepcopy(facts)

    left = project_current_work_state(project_id="left", **facts)
    right = project_current_work_state(
        project_id="right",
        **{**facts, "execution": [], "projection": {}, "latest_event": {}},
    )

    assert left["project"] == "left"
    assert left["active_sessions"] == ["left-session"]
    assert left["assignment"] == IDENTITY["task_id"]
    assert left["stage_contract"] == {"entry_gates": [], "exit_gates": ["live"]}
    assert left["automation_bindings"] == [obligation]
    assert left["freshness"] == "stale"
    assert left["last_relevant_activity"] == facts["latest_event"]["time"]
    assert right["project"] == "right"
    assert right["active_sessions"] == ["right-session"]
    assert right["assignment"] == right["active_stage"] == ""
    assert right["stage_contract"] == {}
    assert right["workers"] == []
    assert right["automation_bindings"] == []
    assert right["freshness"] == "current"
    assert right["last_relevant_activity"] == ""
    assert "process_execution" not in left
    assert "process_execution" not in right
    assert facts == before


def test_reading_published_obligations_detects_changed_output(tmp_path: Path) -> None:
    assignment = tmp_path / ".pf" / "assignments" / "task.yaml"
    assignment.parent.mkdir(parents=True)
    assignment.write_text("id: task\n", encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text("initial", encoding="utf-8")
    row = {
        **IDENTITY,
        "readiness": "ready",
        "required_outputs": [
            host.output_fact(tmp_path, {"id": "report", "path": "report.md"})
        ],
    }
    path = host.stage_obligations_path(tmp_path)
    path.parent.mkdir(parents=True)
    document = {"kind": "stage-obligations", "obligations": [row]}
    path.write_text(json.dumps(document), encoding="utf-8")
    published = path.read_bytes()

    assert host.stage_obligations_payload(tmp_path)["status"] == "current"

    report.write_text("changed", encoding="utf-8")
    read = host.stage_obligations_payload(tmp_path)
    assert read["status"] == "stale"
    assert read["obligations"] == [{**row, "freshness": "stale"}]
    assert path.read_bytes() == published
