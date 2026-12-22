"""Classify Runtime observations without granting authority or reading projects."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..common.clock import now_utc
from ..configuration import ConfigurationError
from ..database import DatabaseError
from ..executions.model import ExecutionError
from ..maintenance.contracts import MaintenanceError
from ..maintenance.diagnostics import (
    IdentityObservation,
    ScopedMaintenanceError,
    WorkplaceDocument,
    shared_validation_failure,
    workplace_document,
)
from ..sqlite_storage import JournalError

if TYPE_CHECKING:
    from ..process_event_journal import DispatchBoundary


@dataclass
class TickObservation:
    """Record only operations actually attempted in one host tick."""

    current: str | None = None
    results: dict[str, str | None] = field(default_factory=dict)
    dispatch: DispatchBoundary | None = None
    dispatch_identity: IdentityObservation = field(default_factory=IdentityObservation)

    def finish(self, code: str | None = None) -> None:
        """Record the outcome of the current project check, if one was entered."""
        if self.current is not None:
            self.results[self.current] = code
            self.current = None


_ACTIONS = {
    "registration": "Restore project access and verify the registered manifest.",
    "configuration": "Check the project configuration and retry the operation.",
    "director": "Check project handoffs and retry the Director pass.",
    "inspector": "Check run assignments and project storage, then retry Inspector.",
    "dispatch": "Check pending event delivery and retry dispatch.",
    "projection": "Check project inputs and retry projection.",
    "temporary_files": "Check temporary file policy and report permissions.",
    "last_event": "Check event storage identity and access, then retry status.",
}


def reportable_project_id(project_id: str) -> bool:
    """Keep exact, path-free project identifiers in Runtime diagnostics."""
    return re.fullmatch(r"[\w.-]+", project_id) is not None


def _code(value: object, fallback: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", value):
        return value
    return fallback


def project_error(operation: str, error: BaseException) -> str | None:
    """Return a known local failure, leaving mixed and unknown causes shared."""
    if shared_validation_failure(error):
        return None
    if isinstance(error, (DatabaseError, ConfigurationError)):
        return None
    # Director calls Workplace presence, Ledger and lease owners inside the tick.
    if operation not in {"inspector", "projection", "dispatch", "last_event"}:
        return None
    if isinstance(error, ExecutionError) and error.code in {
        "execution_storage_not_ready",
        "execution_identity_conflict",
    }:
        return error.code
    if isinstance(error, MaintenanceError):
        origin = error.origin if isinstance(error, ScopedMaintenanceError) else None
        # The same readers validate project and Workplace documents. A call
        # on behalf of one project does not identify the failing document.
        if error.code in {
            "execution_source_invalid",
            "execution_source_too_large",
            "migration_source_changed",
            "migration_source_not_regular",
            "migration_source_unavailable",
            "storage_fresh_receipt_invalid",
            "storage_fresh_target_conflict",
            "storage_identity_conflict",
        }:
            return error.code if origin == "project" else None
        if error.code in {
            "execution_storage_not_ready",
            "journal_migration_incomplete",
            "journal_migration_required",
            "migration_source_manifest_invalid",
            "project_journal_migration_required",
            "project_journal_plan_conflict",
            "storage_activity_unknown",
            "storage_migration_required",
            "storage_project_event_maintenance_busy",
            "storage_resume_required",
        }:
            return error.code
        return None
    if isinstance(error, JournalError):
        code = str(error).partition(":")[0]
        if code.startswith(("journal_", "storage_")):
            return _code(code, "journal_read_failed")
        return "journal_read_failed"
    if isinstance(error, OSError):
        return f"{operation}_io_failed"
    if (
        operation == "inspector"
        and isinstance(error, SystemExit)
        and str(error).startswith("FAIL: task/assignment not found:")
    ):
        return "assignment_not_found"
    return None


class RuntimeHealth:
    """Retain independent failures until the same check succeeds."""

    def __init__(self) -> None:
        """Start with no recorded failures for this Runtime instance."""
        self._shared: dict[tuple[str, Path | WorkplaceDocument | None], str] = {}
        self._warnings: dict[tuple[str, Path], dict[str, str]] = {}
        self._dispatch: dict[tuple[Path, str], DispatchBoundary] = {}

    def begin_tick(self, root: Path, project_id: str) -> TickObservation:
        """Carry the previous delivery boundary outside the Runtime state lock."""
        return TickObservation(
            dispatch=self._dispatch.get((root, project_id)),
            dispatch_identity=IdentityObservation(scheduled_dispatch=True),
        )

    def shared(
        self, operation: str, code: str | None, root: Path | None = None
    ) -> None:
        """Update one shared check, including a scoped call into a shared owner."""
        key = operation, root
        if code is None:
            self._shared.pop(key, None)
        else:
            self._shared[key] = code

    def recovered_documents(
        self, operation: str, observation: IdentityObservation
    ) -> None:
        """Clear only failures for documents actually read by the same check."""
        for document in observation.verified:
            self._shared.pop((operation, document), None)

    def project(
        self, root: Path, project_id: str, operation: str, code: str | None
    ) -> None:
        """Update the confirmed operation only, never infer success from silence."""
        key = operation, root
        if code is None:
            self.shared(operation, None, root)
            if self._warnings.get(key, {}).get("project_id") == project_id:
                self._warnings.pop(key)
            return
        if not reportable_project_id(project_id):
            self.shared(operation, "project_identity_invalid", root)
            return
        self._warnings[key] = {
            "project_id": project_id,
            "operation": operation,
            "code": _code(code, f"{operation}_failed"),
            "observed_at": now_utc(),
            "next_action": (
                "Verify project storage identity and maintenance state before retrying."
                if code.startswith(
                    (
                        "storage_",
                        "execution_",
                        "journal_",
                        "project_journal_",
                        "migration_",
                    )
                )
                else _ACTIONS[operation]
            ),
        }

    def registration(
        self,
        roots: list[Path],
        project_ids: dict[Path, str],
        unavailable: dict[Path, str],
        fault: str | None,
        *,
        fresh: bool = True,
    ) -> None:
        """Apply verified routes and local refusals even on partial coverage."""
        if fault:
            self.shared("host_cache", _code(fault, "registration_failed"))
        elif fresh:
            self.shared("host_cache", None)
        if fresh:
            for root in roots:
                self.project(root, project_ids[root], "registration", None)
        for root, code in unavailable.items():
            self.project(root, project_ids[root], "registration", code)
        if fresh and not fault:
            # Only a trustworthy inventory can retire vanished registrations.
            for key, warning in list(self._warnings.items()):
                if project_ids.get(key[1]) != warning["project_id"]:
                    del self._warnings[key]
            for root, project_id in list(self._dispatch):
                if project_ids.get(root) != project_id:
                    del self._dispatch[root, project_id]
            for operation, scope in list(self._shared):
                if isinstance(scope, Path) and scope not in project_ids:
                    del self._shared[operation, scope]

    def failure(
        self, root: Path, project_id: str, operation: str, error: BaseException
    ) -> None:
        """Localize known causes and keep unknown service faults visible."""
        if operation in {"last_event", "dispatch"}:
            document = workplace_document(error)
            if document is not None:
                self._shared[operation, document] = f"{operation}_failed"
                return
        code = project_error(operation, error)
        if code is None:
            self.shared(operation, f"{operation}_failed", root)
        else:
            self.project(root, project_id, operation, code)

    def tick(
        self,
        root: Path,
        project_id: str,
        observation: TickObservation,
        *,
        payload: dict[str, Any] | None = None,
        status: int = 0,
        error: BaseException | None = None,
    ) -> None:
        """Apply host evidence independently of Inspector task outcomes."""
        self.recovered_documents("dispatch", observation.dispatch_identity)
        current = observation.current
        results = observation.results
        if observation.dispatch is not None:
            # One page can fail a delivery and then stop on a shared error.
            # Keep the first fact even though dispatch did not finish.
            if (
                error is not None
                and current == "dispatch"
                and observation.dispatch != self._dispatch.get((root, project_id))
            ):
                self.project(root, project_id, "dispatch", "dispatch_pending")
            self._dispatch[root, project_id] = observation.dispatch
        elif "dispatch" in results and results["dispatch"] is None:
            self._dispatch.pop((root, project_id), None)
        for operation, result in results.items():
            if error is not None and operation == current:
                continue
            if operation == "director" and result is not None:
                # The Director also uses shared leases and presence. A nonzero
                # exit cannot be attributed to this project alone.
                self.shared(operation, result, root)
            else:
                if operation == "dispatch" and result == "dispatch_pending":
                    # The page ran to completion. The previous database fault
                    # has recovered even if earlier deliveries remain pending.
                    self.shared(operation, None, root)
                self.project(root, project_id, operation, result)
        if error is not None:
            if current is None:
                self.shared("tick", "scheduler_tick_failed", root)
            else:
                self.failure(root, project_id, current, error)
            return

        if payload is None:
            self.shared("tick", "scheduler_result_missing", root)
            return
        items = payload.get("projects", [])
        operational = payload.get("scheduler_status")
        task_failed = operational == "ok" and any(
            item.get("inspector_result", {}).get("failed") for item in items
        )
        explained = {code for code in results.values() if code is not None}
        # A structured storage refusal must be attributed by the host. A
        # missing operation cannot be inferred from the set of selected jobs.
        for item in items:
            if "storage_error" in item:
                code = item["storage_error"]["code"]
                if code not in explained:
                    self.shared("tick", _code(code, "storage_check_failed"), root)
                    return
        unexplained = (
            operational == "failed" or (status and not task_failed)
        ) and not explained
        if status not in (0, 1) or unexplained:
            self.shared(
                "tick", f"scheduler pass failed with status {status or 1}", root
            )
        elif results:
            # Reaching the return proves the final shared publication ran.
            self.shared("tick", None, root)

    def failed(self, operation: str) -> bool:
        """Check all outstanding failures for one scheduled job."""
        return any(job == operation for job, _ in self._shared) or any(
            job == operation for job, _ in self._warnings
        )

    def publish(self, state: dict[str, Any]) -> None:
        """Project independent facts onto the existing service diagnostics."""
        errors: dict[str, str] = {}
        common = []
        for (operation, scope), code in self._shared.items():
            message = f"{operation}: {code}"
            common.append(message)
            key = str(scope) if isinstance(scope, Path) else operation
            errors[key] = "; ".join(filter(None, (errors.get(key), message)))
        for (operation, root), warning in self._warnings.items():
            code = warning["code"]
            if operation == "temporary_files":
                errors[f"temporary_files:{root}"] = code
            else:
                key = str(root)
                errors[key] = "; ".join(
                    filter(None, (errors.get(key), f"{operation}: {code}"))
                )
        if errors:
            state["project_errors"] = errors
        else:
            state.pop("project_errors", None)
        state["project_warnings"] = list(self._warnings.values())
        recovering = "last_scheduler_error" in state
        if common:
            state["last_scheduler_error"] = "; ".join(common)
        else:
            state.pop("last_scheduler_error", None)
        if state.get("status") == "ready":
            if common:
                state["health"] = "degraded"
            elif recovering or "health" not in state:
                state["health"] = "ready"
