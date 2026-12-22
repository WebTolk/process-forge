"""Existing bounded Continuation control-document, path and writer checks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .paths import WorkPaths


@dataclass(frozen=True, kw_only=True)
class ContinuationRecordReader:
    """Read bounded continuation records from their resolved project paths."""

    path_resolver: Callable[[], Callable[[str], Path]] = field(
        repr=False, compare=False
    )
    selector: Callable[[], Callable[[str], str]] = field(repr=False, compare=False)
    bounded_reader: Callable[[], Callable[[Path, int], bytes]] = field(
        repr=False, compare=False
    )
    yaml_loader: Callable[[], Callable[[str], Any]] = field(repr=False, compare=False)
    error: Callable[[], type[ValueError]] = field(repr=False, compare=False)
    workplace: Callable[[], Path | None] = field(repr=False, compare=False)
    leases_directory: Callable[[], Callable[[Path], Path]] = field(
        repr=False, compare=False
    )
    control_loader: Callable[[], Callable[[Path], dict]] = field(
        repr=False, compare=False
    )

    def record_path(self, continuation_id: str) -> Path:
        """Resolve the retained record path for the selected continuation."""
        return self.path_resolver()(
            ".pf/continuations/" + self.selector()(continuation_id) + ".yaml"
        )

    def selection_path(self, session_id: str) -> Path:
        """Locate the continuation selection record owned by a session."""
        if not isinstance(session_id, str) or not session_id or len(session_id) > 256:
            raise self.error()("invalid_session")
        return self.path_resolver()(
            ".pf/continuations/selections/"
            + hashlib.sha256(session_id.encode()).hexdigest()
            + ".yaml"
        )

    def load(self, path: Path) -> dict:
        """Read the continuation record when its path is present."""
        if not path.exists():
            raise self.error()("continuation_not_found")
        data = self.yaml_loader()(
            self.bounded_reader()(path, 2 * 1024 * 1024).decode("utf-8-sig")
        )
        if not isinstance(data, dict):
            raise self.error()("continuation_state_invalid")
        return data

    def writer_check(self, binding: dict) -> None:
        """Report writer availability for the selected continuation context."""
        from ..database import DatabaseError
        from ..executions.composition import select_execution_storage
        from ..executions.model import ExecutionError
        from ..executions.projection import projected_payload

        workplace = self.workplace()
        project_root = self.path_resolver()(".pf/process-forge.yaml").parent.parent
        attempt_run_id = WorkPaths.attempt_run_key(binding["run_id"])
        try:
            route = select_execution_storage(project_root, workplace)
            record = (
                route.repository.load_latest(attempt_run_id, binding["assignment_id"])
                if route.repository is not None
                else None
            )
            # Stopping before launch keeps the prepared phase and its original attempt.
            cancelled_before_launch = (
                record is not None
                and record.phase == "prepared"
                and record.launch_token is None
                and record.process is None
                and record.collection == "pending"
                and projected_payload(record)["status"] == "cancelled"
            )
        except (OSError, ValueError, DatabaseError, ExecutionError):
            raise self.error()("worker_not_quiescent") from None
        if (
            record is not None
            and record.phase != "absent"
            and not cancelled_before_launch
        ):
            raise self.error()("worker_not_quiescent")
        status_path = self.path_resolver()(
            f".pf/runtime/agent-runs/{attempt_run_id}/{binding['assignment_id']}/status.json"
        )
        if route.repository is None and status_path.exists():
            status = self.control_loader()(status_path)
            if status.get("status") not in {
                "completed",
                "failed",
                "timed_out",
                "cancelled",
                "collected",
            }:
                raise self.error()("worker_not_quiescent")
        if workplace:
            for path in self.leases_directory()(workplace).glob("*.yaml"):
                lease = self.control_loader()(path)
                scope = lease.get("scope") or {}
                if lease.get("status") == "active" and all(
                    not scope.get(k) or scope[k] == binding[v]
                    for k, v in (
                        ("project_id", "project_id"),
                        ("run_id", "run_id"),
                        ("task_id", "assignment_id"),
                    )
                ):
                    raise self.error()("active_lease")
