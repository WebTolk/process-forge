"""Direct worker and terminal boundaries for the Core-owned Work start journal."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from ..configuration import ConfigurationError
from ..database import DatabaseError
from ..diagnostics import refuse_project_write
from ..executions.model import ExecutionError
from .context_documents import ContextContractInputs
from .start_intent import (
    StartIntentError,
    intent_path,
    owns_publication,
    pending_reason,
)
from .start_store import StartStore


def observe_locked_work(
    project: Path, run_path: Path, run: dict[str, Any], task: dict[str, Any]
) -> None:
    from .history_catalog import WorkHistoryCatalog

    WorkHistoryCatalog.observe_locked_documents(project, run_path, run, task)


@contextmanager
def first_receipt_publication(
    project: Path, run_path: Path, assignment: dict[str, Any]
) -> Iterator[None]:
    """Keep the project writer and tracked YAML stable through the first receipt's atomic link."""
    from .history_catalog import WorkHistoryCatalog
    from .history_changes import tracks_work_documents
    from .projection import HISTORICAL_STATUSES

    flow = run_path.parents[2]
    if not (
        flow / "data/execution-storage.json"
    ).is_file() and not tracks_work_documents(flow):
        yield
        return
    store = StartStore.open(project)
    documents: dict[str, dict[str, Any]] = {}
    failure: Exception | None = None
    with ExitStack() as locks, store.database.transaction() as session:
        catalog = WorkHistoryCatalog(store.database, flow)
        try:
            uses_history = catalog.execution_ready(session)
        except StartIntentError as error:
            raise ExecutionError(error.code) from error
        if not uses_history:
            # The first import takes this writer too and cannot overtake the link.
            yield
            return
        if not store.ready():
            raise ExecutionError("work_start_storage_unavailable")
        reason = catalog.observe_execution_sources(
            session, locks, run_path.parent.name, assignment["id"], documents=documents
        )
        if not reason:
            reason = store.pending_reason(
                run_path,
                assignment,
                required=owns_publication(assignment) or intent_path(run_path).exists(),
                active=True,
                executing=True,
                observed_session=session,
            )
        run = documents.get("run", {})
        if not reason and (not run or documents.get("assignment") != assignment):
            reason = "execution_identity_conflict"
        if not reason and run.get("status") in HISTORICAL_STATUSES:
            reason = "work_is_terminal"
        if not reason and any(
            member.get("id") == assignment["id"]
            and member.get("status") in HISTORICAL_STATUSES
            for member in run.get("tasks", [])
            if isinstance(member, dict)
        ):
            reason = "work_write_scope_released"
        if not reason:
            try:
                yield
            except Exception as error:
                failure = error
    if reason:
        raise ExecutionError(reason)
    if failure is not None:
        raise failure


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
            executing=executing,
            active=executing
            or (
                not allow_released
                and assignment.get("status")
                not in {"done", "completed", "cancelled", "failed"}
            ),
        )
    except DatabaseError as error:
        refuse_project_write()
        return error.code
    except (ConfigurationError, ExecutionError, StartIntentError) as error:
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
    validate_terminal_capsule(project, assignment)
    begin_terminal_members(project, run_path, [assignment])


def validate_terminal_capsule(project: Path, assignment: dict[str, Any]) -> None:
    if owns_publication(assignment) or (assignment.get("process_execution") or {}).get(
        "assignment_capsule_checksum"
    ):
        from .context_read import WorkContextReadService

        result = WorkContextReadService(project).validation(
            assignment, allow_released=True
        )
        if result["status"] == "blocked":
            raise StartIntentError(result["reason"])


_TERMINAL = {"done", "completed", "cancelled", "failed"}


def terminal_members(
    project: Path, run: dict[str, Any], final_assignment: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Select the tasks being retired, checking the Run index against task documents."""
    inputs = ContextContractInputs()
    members = {final_assignment["id"]: final_assignment} if final_assignment else {}
    for item in run.get("tasks", []):
        task_id = item.get("id")
        if task_id in members:
            continue
        if item.get("status") not in _TERMINAL:
            if item.get("blocking", True) is False:
                continue
            raise StartIntentError("blocking_assignment_incomplete")
        try:
            path = inputs.assignment_path(project, task_id)
            task = inputs.load_yaml_document(path)
        except (OSError, ValueError) as error:
            raise StartIntentError("run_task_state_inconsistent") from error
        if (task.get("run_id"), task.get("id"), task.get("status")) != (
            run["id"],
            task_id,
            item["status"],
        ):
            raise StartIntentError("run_task_state_inconsistent")
        members[task_id] = task
    return list(members.values())


def begin_run_terminal(
    project: Path,
    run_path: Path,
    run: dict[str, Any],
    final_assignment: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    members = terminal_members(project, run, final_assignment)
    for task in members:
        if task is not final_assignment:
            validate_terminal_capsule(project, task)
    begin_terminal_members(project, run_path, members)
    return members


def _terminal_store(
    project: Path, run_path: Path, members: list[dict[str, Any]]
) -> tuple[StartStore | None, bool]:
    managed = (
        any(owns_publication(task) for task in members)
        or (run_path.parent.parent / ".work-start-storage/start-intent.json").exists()
    )
    try:
        store = StartStore.open(project)
    except StartIntentError as error:
        if error.code == "storage_migration_required" and not managed:
            return None, False
        raise
    if managed and not store.ready():
        raise StartIntentError("work_start_storage_unavailable")
    return store, managed


def begin_terminal_members(
    project: Path, run_path: Path, members: list[dict[str, Any]]
) -> None:
    if members:
        store, _ = _terminal_store(project, run_path, members)
        if store:
            # Retiring an old owner must remain possible when overlap prevents migration.
            store.begin_terminal(members)


def terminal_run_reason(project: Path, run_path: Path, run: dict[str, Any]) -> str:
    try:
        members = terminal_members(project, run)
        store, managed = _terminal_store(project, run_path, members)
        return (
            store.terminal_run_reason(run["id"], members, managed=managed)
            if store
            else ""
        )
    except (
        ConfigurationError,
        DatabaseError,
        ExecutionError,
        StartIntentError,
    ) as error:
        return error.code


def reopen_standalone(project: Path, assignment: dict[str, Any]) -> None:
    if owns_publication(assignment):
        return
    try:
        store = StartStore.open(project)
    except StartIntentError as error:
        if error.code == "storage_migration_required":
            return
        raise
    store.resume_standalone(assignment)
