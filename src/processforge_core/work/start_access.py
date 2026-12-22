"""Share one project start exclusion without waiting under an inner gate."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..executions.model import ExecutionError
from ..project.coordination_state import ProjectCoordinationStateService, WorkExecutor
from ..project.metadata import ProjectMetadataReader
from ..runtime.execution_admission import ExecutionAdmission, registry_file_lock
from .start_index import Publications, publications
from .start_intent import StartIntentError, present
from .start_witness import Copies

_KEY = ".process-execution-start.yaml"
_TIMEOUT = 30.0


@dataclass
class _Lease:
    key: tuple[int, int, Path]
    active: bool = True
    compatible: Publications | None = None


_LEASES: ContextVar[tuple[_Lease, ...]] = ContextVar("work_start_leases", default=())


class _Busy(StartIntentError):
    def __init__(self) -> None:
        super().__init__("work_start_busy")


def _inherited(project: Path, workplace: Path | None = None) -> bool:
    """Observe either selected gate before trying to wait on the start key."""
    if ExecutionAdmission.held(project, None):
        return True
    if workplace is None:
        declared = ProjectCoordinationStateService().resolve_project_workplace_manifest(
            project
        )
        workplace = declared.parent.resolve() if declared else None
    return workplace is not None and ExecutionAdmission.held(None, workplace)


@contextmanager
def start_lock(flow: Path, *, timeout: float = _TIMEOUT) -> Iterator[_Lease]:
    """Reuse only an active process, thread and project specific start key."""
    path = flow / "runs" / _KEY
    key = (os.getpid(), threading.get_ident(), path.absolute())
    for held in _LEASES.get():
        if held.active and held.key == key:
            yield held
            return
    if timeout > 0 and _inherited(flow.parent):
        timeout = 0.0
    with ExitStack() as stack:
        try:
            stack.enter_context(
                registry_file_lock(
                    path, timeout_seconds=timeout, stale_after_seconds=300
                )
            )
        except SystemExit as error:
            if getattr(error, "registry_lock_reason", None) == "contention_timeout":
                raise _Busy() from error
            raise
        lease = _Lease(key)
        token = _LEASES.set((*_LEASES.get(), lease))
        try:
            yield lease
        finally:
            lease.active = False
            _LEASES.reset(token)


@contextmanager
def admitted_start(
    project: Path,
    workplace: Path | None,
    coordination: ProjectCoordinationStateService,
    owner: WorkExecutor,
) -> Iterator[None]:
    """Try under admission, release before waiting, then recheck the binding."""
    flow = ProjectMetadataReader(project).flow_root()
    deadline = time.monotonic() + _TIMEOUT
    declared = coordination.resolve_project_workplace_manifest(project)
    inherited = _inherited(project, workplace)
    with coordination.mutation_admission(project, workplace), ExitStack() as stack:
        _, refusal = coordination.work_write_route(project, workplace, owner)
        if refusal or declared != coordination.resolve_project_workplace_manifest(
            project
        ):
            raise ExecutionError(refusal or "work_coordination_owner_changed")
        try:
            stack.enter_context(start_lock(flow, timeout=0.0))
        except _Busy:
            if inherited:
                raise
        else:
            yield
            return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _Busy()
    with start_lock(flow, timeout=remaining):
        with coordination.mutation_admission(project, workplace):
            if declared != coordination.resolve_project_workplace_manifest(project):
                raise ExecutionError("work_coordination_owner_changed")
            yield


@contextmanager
def compatible_write(
    project: Path,
    *,
    run_id: str = "",
    assignment_id: str = "",
    events: bool = False,
    nested_worker: bool = False,
) -> Iterator[Publications]:
    """Protect legacy writers before any effect, including event-producing ones."""
    metadata = ProjectMetadataReader(project)
    flow = metadata.flow_root()
    with start_lock(flow, timeout=0.0) as lease, ExitStack() as stack:
        if events:
            owner = ProjectCoordinationStateService()
            declared = owner.resolve_project_workplace_manifest(project)
            workplace = declared.parent.resolve() if declared else None
            if (
                nested_worker or _inherited(project, workplace)
            ) and not ExecutionAdmission.held(project, workplace):
                raise StartIntentError("work_coordination_owner_changed")
            stack.enter_context(owner.mutation_admission(project, workplace))
            if declared != owner.resolve_project_workplace_manifest(project):
                raise StartIntentError("work_coordination_owner_changed")
        if lease.compatible is None:
            lease.compatible = publications(flow, metadata.project_id())
        lease.compatible.check_free(run_id, assignment_id)
        yield lease.compatible


@contextmanager
def preparation_access(
    project: Path, assignment_id: str, *, worker_locked: bool
) -> Iterator[Publications]:
    """Serialize external worker checks with start commits before trying the key."""
    with ExitStack() as stack:
        # A planner holding only the worker lock must never wait for admission.
        if not worker_locked and not _inherited(project):
            stack.enter_context(
                ProjectCoordinationStateService().mutation_admission(project, None)
            )
        with compatible_write(project, assignment_id=assignment_id) as records:
            yield records


def inspect_publications(project: Path, *, apply: bool) -> dict[str, Any]:
    """Audit history without creating locks, or update under admitted exclusion."""
    metadata = ProjectMetadataReader(project)
    flow = metadata.flow_root()
    project_id = metadata.project_id()
    marker = flow / "runs" / f".{_KEY}.lock"
    if not apply and present(marker):
        raise _Busy()
    if apply:
        with start_lock(flow, timeout=0.0) as lease:
            lease.compatible = None
            return publications(flow, project_id, audit=True).audit(apply=True)
    observed = publications(flow, project_id, audit=True)
    if (
        observed.copies != Copies.read(flow, project_id, audit=True)
        or project_id != metadata.project_id()
        or present(marker)
    ):
        raise StartIntentError("work_start_concurrent_change")
    return observed.audit(apply=False)
