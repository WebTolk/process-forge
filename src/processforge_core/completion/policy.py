"""Existing RunCompletionPolicy responsibilities with explicit operation dependencies."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True, kw_only=True)
class RunCompletionPolicy:
    """Determine whether evidence and gates allow a run to complete."""

    accumulated_evidence: Callable[[dict[str, Any]], list[dict[str, Any]]] = field(
        repr=False, compare=False
    )
    string_list: Callable[[Any], list[str]] = field(repr=False, compare=False)
    gate_state: Callable[..., dict[str, Any]] = field(repr=False, compare=False)

    def blockers(
        self, process: dict[str, Any], run: dict[str, Any], assignment: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Collect blockers imposed by the configured run completion policy."""
        completion_value = process.get("run_completion")
        completion = completion_value if isinstance(completion_value, dict) else {}
        evidence = self.accumulated_evidence(assignment)
        blockers: list[dict[str, Any]] = []
        for gate_id in self.string_list(completion.get("gates")):
            gate = self.gate_state(process, gate_id, evidence, phase="run_completion")
            if gate["required"] and gate["blocking"] and (not gate["satisfied"]):
                blocker = {"code": "run_completion_gate_missing", "gate_id": gate_id}
                if isinstance(gate.get("diagnostic"), dict):
                    blocker["diagnostic"] = copy.deepcopy(gate["diagnostic"])
                blockers.append(blocker)
        assignment_id = str(assignment.get("id") or "")
        for task in run.get("tasks", []) if isinstance(run.get("tasks"), list) else []:
            if (
                not isinstance(task, dict)
                or str(task.get("id") or "") == assignment_id
                or task.get("blocking", True) is False
            ):
                continue
            if str(task.get("status") or "") not in {"done", "completed", "cancelled"}:
                blockers.append(
                    {
                        "code": "blocking_assignment_incomplete",
                        "assignment_id": str(task.get("id") or ""),
                        "status": str(task.get("status") or ""),
                    }
                )
        return blockers

    def set_task_status(
        self, run: dict[str, Any], assignment_id: str, status: str
    ) -> None:
        """Update the persisted task status within the run record."""
        tasks_value = run.get("tasks")
        tasks = tasks_value if isinstance(tasks_value, list) else []
        for item in tasks:
            if isinstance(item, dict) and str(item.get("id") or "") == assignment_id:
                item["status"] = status
