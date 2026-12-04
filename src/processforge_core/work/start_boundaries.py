"""Direct worker and terminal boundaries for the Core-owned Work start journal."""

from pathlib import Path
from typing import Any

from ..configuration import ConfigurationError
from ..database import DatabaseError
from ..executions.model import ExecutionError
from .start_intent import (
    StartIntentError,
    intent_path,
    owns_publication,
    pending_reason,
)
from .start_store import StartStore


def check_publication(
    project: Path,
    run_path: Path,
    project_id: str,
    assignment: dict[str, Any],
    *,
    executing: bool = False,
    allow_released: bool = False,
    reopening: bool = False,
) -> str:
    required = owns_publication(assignment)
    if (
        not required
        and not (
            run_path.parent.parent / ".work-start-storage/start-intent.json"
        ).exists()
    ):
        return pending_reason(run_path, project_id)
    try:
        store = StartStore.open(project)
        if not store.ready():
            return "work_start_storage_unavailable"
        return store.pending_reason(
            run_path,
            assignment,
            required=required or intent_path(run_path).exists(),
            terminal_view=not allow_released,
            reopening=reopening,
            active=executing
            or (
                not allow_released
                and assignment.get("status")
                not in {"done", "completed", "cancelled", "failed"}
            ),
        )
    except (
        ConfigurationError,
        DatabaseError,
        ExecutionError,
        StartIntentError,
    ) as error:
        return error.code


def release_paths(project: Path, run_path: Path, assignment: dict[str, Any]) -> None:
    if not owns_publication(assignment) and not intent_path(run_path).is_file():
        return
    if (
        not owns_publication(assignment)
        and not (
            run_path.parent.parent / ".work-start-storage/start-intent.json"
        ).exists()
    ):
        return
    store = StartStore.open(project)
    if not store.ready():
        raise StartIntentError("work_start_storage_unavailable")
    store.release(assignment)


def check_mutation(
    project: Path,
    run_path: Path,
    project_id: str,
    assignment_id: str = "",
    *,
    creating: bool = False,
) -> str:
    """Fence document writers before a pending publication materializes its YAML."""
    terminal = direct_terminal_reason(run_path)
    if terminal:
        return terminal
    if not (run_path.parent.parent / ".work-start-storage/start-intent.json").exists():
        return pending_reason(run_path, project_id)
    try:
        store = StartStore.open(project)
        if not store.ready():
            return "work_start_storage_unavailable"
        return store.mutation_reason(
            run_path.parent.name, assignment_id, creating=creating
        )
    except (
        ConfigurationError,
        DatabaseError,
        ExecutionError,
        StartIntentError,
    ) as error:
        return error.code


def direct_terminal_reason(run_path: Path) -> str:
    """Only the owning lifecycle operation may replay a pending terminal decision."""
    if run_path.with_name("completion-intent.yaml").is_file():
        return "completion_recovery_pending"
    if any(
        not p.with_suffix(".applied.json").is_file()
        for p in run_path.parent.glob("cancellation-*.yaml")
    ):
        return "cancellation_recovery_pending"
    return ""


def begin_direct_terminal(
    project: Path, run_path: Path, assignment: dict[str, Any]
) -> None:
    reason = direct_terminal_reason(run_path)
    if reason:
        raise StartIntentError(reason)
    if owns_publication(assignment) or (assignment.get("process_execution") or {}).get(
        "assignment_capsule_checksum"
    ):
        from .context_read import WorkContextReadService

        result = WorkContextReadService(project).validation(
            assignment, allow_released=True
        )
        if result["status"] == "blocked":
            raise StartIntentError(result["reason"])
    begin_terminal(project, run_path, assignment)


def begin_terminal(project: Path, run_path: Path, assignment: dict[str, Any]) -> None:
    try:
        store = StartStore.open(project)
    except StartIntentError as error:
        if error.code == "storage_migration_required" and not owns_publication(
            assignment
        ):
            return
        raise
    if owns_publication(assignment) or store.fence.exists():
        if not store.ready():
            raise StartIntentError("work_start_storage_unavailable")
        store.initialize()
    store.begin_terminal(assignment)


def reopen_standalone(project: Path, assignment: dict[str, Any]) -> None:
    if owns_publication(assignment):
        return
    try:
        store = StartStore.open(project)
    except StartIntentError as error:
        if error.code == "storage_migration_required":
            return
        raise
    store.resume_standalone(assignment["run_id"], assignment["id"])
