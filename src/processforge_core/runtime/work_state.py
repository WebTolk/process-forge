"""Project the Runtime host's current Work from already-read facts."""

from __future__ import annotations

from typing import Any


def stage_obligations_freshness(rows: list[dict[str, Any]]) -> str:
    """Return the highest-priority freshness of the given obligation rows."""
    return next(
        (
            status
            for status in ("invalid", "missing", "stale")
            if any(row.get("freshness") == status for row in rows)
        ),
        "current",
    )


def project_current_work_state(
    *,
    project_id: str,
    execution: list[dict[str, Any]],
    declarative_state: dict[str, Any],
    projection: dict[str, Any],
    presence_records: list[dict[str, Any]],
    latest_event: dict[str, Any],
) -> dict[str, Any]:
    """Build the host's current Work projection from one project's facts."""
    active = execution[0] if execution else {}
    has_selected_work = declarative_state.get("action") != "start_recommended"
    selected_stage = ""
    if has_selected_work:
        selected = {
            "process_id": str(declarative_state.get("process", {}).get("id") or ""),
            "run_id": str(declarative_state.get("run", {}).get("id") or ""),
            "task_id": str(declarative_state.get("assignment", {}).get("id") or ""),
        }
        selected_stage = str(declarative_state.get("stage", {}).get("id") or "")
        # Older assignments may omit stage. Reuse only the same Work's
        # declared runtime mapping, never another assignment's stage.
        active = next(
            (
                row
                for row in execution
                if all(row.get(key) == value for key, value in selected.items())
                and (not selected_stage or row.get("stage_id") == selected_stage)
            ),
            {**selected, "stage_id": selected_stage},
        )
    active_stage = active["stage"] if isinstance(active.get("stage"), dict) else {}
    raw_obligations = projection.get("obligations")
    obligations = [
        row
        for row in (raw_obligations if isinstance(raw_obligations, list) else [])
        if isinstance(row, dict)
        and active.get("stage_id")
        and all(
            row.get(key) == active.get(key)
            for key in ("process_id", "run_id", "task_id", "stage_id")
        )
    ]
    freshness = projection.get("status")
    if freshness not in {"missing", "invalid"}:
        freshness = stage_obligations_freshness(obligations)
    current_work_state: dict[str, Any] = {
        "project": project_id,
        "active_sessions": [
            str(item.get("session_id") or "")
            for item in presence_records
            if str(item.get("project_id") or "") == project_id
        ],
        "active_process": str(active.get("process_id") or ""),
        "active_stage": str(active.get("stage_id") or ""),
        "run": str(active.get("run_id") or ""),
        "task": str(active.get("task_id") or ""),
        "assignment": str(active.get("task_id") or ""),
        "workers": [
            {
                "task_id": str(row.get("task_id") or ""),
                "run_id": str(row.get("run_id") or ""),
                "status": str(row.get("worker_status") or ""),
            }
            for row in execution
        ],
        "stage_contract": {
            "entry_gates": list(active_stage.get("entry_gates") or [])
            if isinstance(active_stage.get("entry_gates"), list)
            else [],
            "exit_gates": list(active_stage.get("exit_gates") or [])
            if isinstance(active_stage.get("exit_gates"), list)
            else [],
        }
        if active_stage
        else {},
        "automation_bindings": obligations,
        "blockers": [],
        "execution": execution,
        "freshness": freshness,
        "last_relevant_activity": str(latest_event.get("time") or ""),
    }
    if has_selected_work:
        if selected_stage or not active_stage:
            current_work_state["stage_contract"] = {
                "entry_gates": declarative_state.get("gates", {}).get("entry", []),
                "exit_gates": declarative_state.get("gates", {}).get("exit", []),
            }
        current_work_state["blockers"] = declarative_state.get("blockers", [])
        current_work_state["process_execution"] = declarative_state
    return current_work_state
