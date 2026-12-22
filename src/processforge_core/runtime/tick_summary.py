"""Decide when an Inspector observation needs another full publication."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .inspector_observations import AttemptVersion
from .state_contracts import Key, StaleRevision

_TASK_LISTS = (
    "started",
    "running",
    "observed",
    "historical_observed",
    "collected",
    "skipped",
    "blocked_overlap",
    "failed",
)
_Holds = tuple[tuple[str, str, str], ...]


@dataclass(frozen=True, slots=True)
class TickPolicy:
    """Supply live owner evidence and explicitly agreed maximum signal gaps.

    Each agreement names the entire selected route, not just a reusable hook ID.
    No agreement is inferred from a subscription or the scheduler interval.
    """

    inspector: str
    attempts: tuple[AttemptVersion, ...] | None
    heartbeat_seconds: int
    agreements: tuple[tuple[dict[str, Any], int], ...] = ()
    diagnostic: bool = False
    next_pass_within_seconds: int | None = None

    def cadence(
        self, targets: list[dict[str, Any]]
    ) -> tuple[int, tuple[int | None, ...]]:
        """Retain the agreement of each selected route, in delivery order."""
        interval = self.heartbeat_seconds
        if type(interval) is not int or interval <= 0:
            raise ValueError("invalid tick heartbeat")
        step = self.next_pass_within_seconds
        if step is not None and (type(step) is not int or step <= 0):
            raise ValueError("invalid tick period")
        limits: list[int | None] = []
        for target in targets:
            gaps = [gap for route, gap in self.agreements if route == target]
            if not gaps or any(type(gap) is not int or gap <= 0 for gap in gaps):
                limits.append(None)
            else:
                limits.append(min(gaps))
                interval = min(interval, *gaps)
        return interval, tuple(limits)


@dataclass(frozen=True, slots=True)
class TickSummary:
    """Retain the current series and the exact recoverable operator view."""

    revision: int
    first_id: str
    last_id: str
    first_at: datetime
    last_at: datetime
    last_full_at: datetime
    count: int
    signature: str | None
    recovery: _Holds
    report_ref: str
    report: bytes = field(repr=False)

    def replacement_for(self, path: Path) -> bytes | None:
        """Compare outside SQL with the writer's path, never a path from an event."""
        try:
            actual = path.read_bytes()
        except FileNotFoundError:
            return self.report
        return None if actual == self.report else self.report


def _repeatable(
    data: dict[str, Any], project: str, policy: TickPolicy, holds: _Holds
) -> bool:
    """Coalesce observations, never actions or uncorroborated failures."""
    if not policy.inspector or policy.attempts is None:
        return False
    if data["started"] or data["collected"]:
        return False
    if set(data["failed"]) != {task for task, _, _ in holds}:
        return False
    keys = {item.key.task_id: item.key for item in policy.attempts}
    if len(keys) != len(policy.attempts) or any(
        key.project_id != project or key.run_id not in data["runs"]
        for key in keys.values()
    ):
        return False
    if any(
        task not in keys
        for name in ("running", "observed", "historical_observed")
        for task in data[name]
    ):
        return False
    return all(
        task in keys and str(keys[task].attempt) == attempt and reason
        for task, attempt, reason in holds
    )


@dataclass(frozen=True, slots=True)
class TickObservation:
    """Prepare immutable comparison inputs before entering the journal writer."""

    project: str
    event_id: str
    at: datetime
    signature: str | None
    recovery: _Holds
    report_ref: str
    report: bytes = field(repr=False)
    interval: int
    every_delivery: bool
    diagnostic: bool
    next_pass_within_seconds: int | None

    @classmethod
    def capture(
        cls,
        event: dict[str, Any],
        report: bytes,
        policy: TickPolicy,
        targets: list[dict[str, Any]],
        *,
        history: bool,
    ) -> TickObservation:
        """Bind the complete result, owner versions and effective route policy."""
        data = event.get("data")
        project = event.get("project")
        event_id = event.get("event_id")
        if (
            event.get("event_type") != "supervisor.tick.completed"
            or not isinstance(event_id, str)
            or not event_id
            or not isinstance(project, dict)
            or not isinstance(project.get("project_id"), str)
            or not project["project_id"]
            or not isinstance(data, dict)
            or not isinstance(data.get("report"), str)
            or not data["report"]
            or not isinstance(report, bytes)
            or not report
            or type(data.get("start_allowed")) is not bool
            or not all(
                isinstance(data.get(key), list)
                for key in (*_TASK_LISTS, "runs", "recovery_required")
            )
        ):
            raise ValueError("invalid completed tick")
        at = datetime.fromisoformat(event["time"])
        if at.utcoffset() is None:
            raise ValueError("missing tick timezone")
        holds = tuple(
            (item["task_id"], item["attempt"], item["reason"])
            for item in data["recovery_required"]
        )
        interval, limits = policy.cadence(targets)
        step = policy.next_pass_within_seconds
        signature = None
        if _repeatable(data, project["project_id"], policy, holds):
            # Correlation and time identify a pass, not its observed state.
            stable = {
                key: value
                for key, value in event.items()
                if key not in {"event_id", "time", "correlation_id"}
            }
            inputs = (
                stable,
                policy.inspector,
                [asdict(item) for item in policy.attempts or ()],
                targets,
                limits,
                policy.heartbeat_seconds,
                step,
                history,
                hashlib.sha256(report).hexdigest(),
            )
            raw = json.dumps(
                inputs, sort_keys=True, allow_nan=False, separators=(",", ":")
            )
            signature = hashlib.sha256(raw.encode()).hexdigest()
        return cls(
            project["project_id"],
            event_id,
            at,
            signature,
            holds,
            data["report"],
            report,
            interval,
            None in limits or step is None,
            policy.diagnostic,
            step,
        )

    def advance(
        self, previous: TickSummary | None, expected: int
    ) -> tuple[TickSummary, bool]:
        """Build one new revision and decide whether a full signal is due."""
        actual = previous.revision if previous else 0
        if type(expected) is not int or expected != actual:
            raise StaleRevision(Key("inspector", (self.project,)), expected, actual)
        if (
            previous is not None
            and self.signature is not None
            and self.signature == previous.signature
            and self.at >= previous.last_at
        ):
            # A pass exactly at the deadline is safe. Do not skip the last
            # opportunity when the agreed gap is not a multiple of the period.
            elapsed = (self.at - previous.last_full_at).total_seconds()
            full = (
                self.diagnostic
                or elapsed >= self.interval
                or (
                    self.next_pass_within_seconds is not None
                    and elapsed + self.next_pass_within_seconds > self.interval
                )
            )
            first_id, first_at, count = (
                previous.first_id,
                previous.first_at,
                previous.count + 1,
            )
            last_full = self.at if full else previous.last_full_at
        else:
            full = True
            first_id, first_at, count, last_full = self.event_id, self.at, 1, self.at
        return TickSummary(
            actual + 1,
            first_id,
            self.event_id,
            first_at,
            self.at,
            last_full,
            count,
            self.signature,
            self.recovery,
            self.report_ref,
            self.report,
        ), full
