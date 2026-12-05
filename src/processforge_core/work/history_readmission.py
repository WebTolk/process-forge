"""Reconcile pending standalone starts from Core versions without a committed Run snapshot."""

from pathlib import Path

from ..agents.process_events import ProcessEventRecorder
from ..sqlite_storage import JournalError


def recorded_readmissions(
    flow: Path, candidates: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    """Find explicit reopenings in the ordered project journal before taking its writer."""
    project = flow.parent
    recorder = ProcessEventRecorder()
    path, _ = recorder.inputs.event_runtime_paths(project)
    journal = recorder.event_journal_for_project(project)
    confirmed: set[tuple[str, str]] = set()
    for run_id in {run for run, _ in candidates}:
        states = {task: "" for run, task in candidates if run == run_id}
        after = 0
        try:
            while page := journal.page(path, after=after, limit=256, run_id=run_id):
                for after, event in page:
                    if (
                        not isinstance(event, dict)
                        or event.get("source") != "processforge.cli"
                    ):
                        continue
                    kind = event.get("event_type")
                    if kind in {"run.completed", "run.cancelled", "run.failed"}:
                        states = dict.fromkeys(states, "")
                    data = event.get("data")
                    if not isinstance(data, dict) or data.get("run_id") != run_id:
                        continue
                    task = data.get("task_id")
                    if (
                        not isinstance(task, str)
                        or task not in states
                        or event.get("subject") != task
                    ):
                        continue
                    if kind in {
                        "task.completed",
                        "assignment.completed",
                        "task.cancelled",
                        "assignment.cancelled",
                        "task.failed",
                        "assignment.failed",
                    }:
                        states[task] = "closed"
                    elif kind == "task.started" and states[task]:
                        states[task] = "starting"
                    elif kind == "assignment.started" and states[task] == "starting":
                        states[task] = "reopened"
        except (FileNotFoundError, JournalError):
            continue
        confirmed.update(
            (run_id, task) for task, state in states.items() if state == "reopened"
        )
    return confirmed
