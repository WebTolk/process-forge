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
