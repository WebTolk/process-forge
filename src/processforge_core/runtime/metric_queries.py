"""Collect bounded Runtime observations from explicitly selected state owners."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from ..agents.director_leases import DirectorLeases, LeaseDenied
from ..agents.presence_repository import PresenceRepository
from ..configuration import MetricsConfig
from ..database import DatabaseError
from ..executions.model import ExecutionError
from ..executions.sqlite_repository import SQLiteExecutionRepository
from ..work.repository import SqlWorkRepository
from .health import reportable_project_id
from .host_registry import HostRegistry
from .metrics import (
    FIELDS,
    Budget,
    MetricReading,
    RegistrationInspection,
    RuntimeMetrics,
    inspect_registration,
    registrations,
)
from .state_contracts import ForeignSource, Source

_ProjectGroup = Literal["work", "workers"]


@dataclass(frozen=True, slots=True)
class ProjectSource:
    """Bind one authorized project group to an A1 stream and storage generation."""

    project_id: str
    source: Source
    storage_generation: int

    def __post_init__(self) -> None:
        """Keep the original store generation independent of the positive A1 generation."""
        if (
            not self.project_id
            or self.source.owner not in ("work", "workers")
            or type(self.storage_generation) is not int
            or self.storage_generation < 0
        ):
            raise ValueError("invalid project metric source")

    def read(
        self,
        repository: SqlWorkRepository | SQLiteExecutionRepository,
        *,
        instance_id: str,
        now: int,
        limit: int,
        deadline: float,
    ) -> ProjectCounts:
        """Read the selected owner, retaining its exact binding even for zero counts."""
        store_id: str | None
        if self.source.owner == "work" and isinstance(repository, SqlWorkRepository):
            runs = repository.run_counts(
                self.project_id, limit=limit, deadline=deadline
            )
            store_id = runs.binding.store_id
            generation = runs.binding.generation
            counts = {"in_progress": runs.in_progress, "blocked": runs.blocked}
            complete = runs.complete
        elif self.source.owner == "workers" and isinstance(
            repository, SQLiteExecutionRepository
        ):
            if repository.project_id != self.project_id:
                raise ForeignSource()
            active = repository.current(limit=limit, deadline=deadline)
            state = active.readiness
            if not state.ready or state.authority != "sql":
                if state.reason == "database_deadline_exceeded":
                    raise TimeoutError
                raise ForeignSource()
            if any(row.key.project_id != self.project_id for row in active.records):
                raise ForeignSource()
            store_id = state.store_id
            generation = state.generation
            counts = {"running": len(active.records)}
            complete = active.complete
        else:
            raise ForeignSource()
        if (
            store_id != UUID(self.source.database_uuid).hex
            or generation != self.storage_generation
        ):
            raise ForeignSource()
        return ProjectCounts(self, instance_id, now, counts, complete)


@dataclass(frozen=True, slots=True)
class ProjectCounts:
    """A previously observed contribution, never its own authorization to reuse it."""

    binding: ProjectSource
    instance_id: str
    observed_at: int
    counts: dict[str, int]
    complete: bool


# The operation owner selects the current source independently for each group.
# A missing selection is distinct from a selected but inaccessible repository.
ProjectSelection = tuple[
    ProjectSource, SqlWorkRepository | SQLiteExecutionRepository | ProjectCounts
]
SelectProject = Callable[[Path, str, _ProjectGroup], ProjectSelection | None]


def _project_reading(
    select: SelectProject,
    root: Path,
    project_id: str,
    name: _ProjectGroup,
    *,
    instance_id: str,
    now: int,
    limit: int,
    deadline: float,
) -> MetricReading | None:
    """Check current authority before including a live or previously supplied fact."""
    selected = select(root, project_id, name)
    if selected is None:
        return None
    binding, value = selected
    if binding.project_id != project_id or binding.source.owner != name:
        raise ForeignSource()
    if not isinstance(value, ProjectCounts):
        value = binding.read(
            value, instance_id=instance_id, now=now, limit=limit, deadline=deadline
        )
    if value.binding != binding or value.instance_id != instance_id:
        raise ForeignSource()
    if (
        type(value.observed_at) is not int
        or type(value.complete) is not bool
        or set(value.counts) != set(FIELDS[name])
        or any(type(n) is not int or n < 0 for n in value.counts.values())
        or sum(value.counts.values()) > limit
    ):
        raise ValueError("invalid project metric")
    return MetricReading(
        dict(value.counts), value.observed_at, None if value.complete else "coverage"
    )


def _failure(error: Exception) -> MetricReading:
    """Expose only the existing safe diagnostics for an individual refused query."""
    if isinstance(error, TimeoutError) or (
        isinstance(error, DatabaseError) and error.code == "database_deadline_exceeded"
    ):
        issue = "budget"
    elif isinstance(error, OSError):
        issue = "unreadable"
    elif isinstance(error, (ValueError, LeaseDenied)):
        issue = "invalid"
    else:
        issue = "coverage"
    return MetricReading(None, None, issue)


def _workplace_reading(
    workplace: Path, owner: PresenceRepository | DirectorLeases, now: int, limit: int
) -> MetricReading:
    """Observe one Workplace owner without extending its deadline to the next owner."""
    budget = Budget()
    try:
        counts, complete = owner.counts(
            workplace, now=now, limit=limit, deadline=budget.deadline
        )
        budget.check()
        if isinstance(owner, PresenceRepository):
            counts["offline"] = counts.pop("checked_out")
        return MetricReading(counts, now, None if complete else "budget")
    except (DatabaseError, ForeignSource, LeaseDenied, OSError, ValueError) as error:
        return _failure(error)


def _inspect(workplace: Path) -> RegistrationInspection:
    """Use a published SQL registration without loading the legacy sessions file."""
    budget = Budget()
    try:
        cache = HostRegistry(workplace).published_snapshot(
            budget=budget, sessions=False
        )
        if cache is not None:
            return inspect_registration(cache, budget=budget)
    except TimeoutError:
        return RegistrationInspection(
            [], registrations({}), {}, {}, "host_registration_budget_exceeded"
        )
    except (OSError, ValueError, DatabaseError):
        return RegistrationInspection(
            [], registrations({}), {}, {}, "host_registration_invalid"
        )
    return RegistrationInspection(
        [], registrations({}), {}, {}, "host_registration_unavailable"
    )


def read_metrics(
    workplace: Path,
    *,
    instance_id: str,
    now: int,
    presence: PresenceRepository,
    leases: DirectorLeases,
    select: SelectProject,
    service_state: Mapping[str, object] | None = None,
    interval_seconds: float | None = None,
    limit: int = 128,
) -> RuntimeMetrics:
    """Collect one authorized sample. The operation owner supplies sources and time."""
    if (
        not instance_id
        or type(now) is not int
        or type(limit) is not int
        or not 1 <= limit <= 1000
    ):
        raise ValueError("invalid metric observation")
    if interval_seconds is not None:
        interval_seconds = MetricsConfig(interval_seconds).interval_seconds
    routes = _inspect(workplace)
    fault = routes.fault
    projects: dict[str, dict[str, MetricReading | None]] = {}
    names: tuple[_ProjectGroup, ...] = ("workers", "work")
    for root, project_id in routes.project_ids.items():
        if not reportable_project_id(project_id):
            fault = fault or "project_identity_invalid"
            continue
        readings: dict[str, MetricReading | None] = {}
        projects[project_id] = readings
        for name in names:
            if root in routes.unavailable:
                readings[name] = MetricReading(None, None, "unreadable")
                continue
            budget = Budget()
            try:
                readings[name] = _project_reading(
                    select,
                    root,
                    project_id,
                    name,
                    instance_id=instance_id,
                    now=now,
                    limit=limit,
                    deadline=budget.deadline,
                )
                budget.check()
            except (
                DatabaseError,
                ExecutionError,
                ForeignSource,
                OSError,
                ValueError,
            ) as error:
                readings[name] = _failure(error)

    health = None
    scheduler_failed = None
    if service_state is not None and service_state.get("instance_id") == instance_id:
        state = service_state.get("health")
        if isinstance(state, str) and state in (
            "ready",
            "degraded",
            "stopping",
            "stopped",
        ):
            health = state
        scheduler_failed = bool(service_state.get("last_scheduler_error"))
    registration = MetricReading(
        routes.registration["observed"],
        now,
        "coverage" if fault or not routes.complete else None,
    )
    return RuntimeMetrics(
        instance_id,
        now,
        interval_seconds,
        registration,
        fault,
        _workplace_reading(workplace, presence, now, limit),
        _workplace_reading(workplace, leases, now, limit),
        projects,
        scheduler_failed,
        health,
    )
