"""Observe an exact execution and decide when to check its evidence again.

The caller supplies current access and dependency facts from their owners.
Nothing here probes a process, persists a decision or authorizes an action.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from ..executions.model import ExecutionKey, ExecutionRecord, ProcessIdentity

Acceptance = Literal["unknown", "pending", "accepted", "rejected"]
CollectionCheck = Literal[
    "unknown", "not_due", "pending", "recovery_required", "verified"
]
Recheck = Literal["unavailable", "due", "deferred", "resolved"]


@dataclass(frozen=True, slots=True)
class AttemptVersion:
    """Bind evidence to the exact owner, execution revision and dependencies."""

    key: ExecutionKey
    generation: int
    revision: int
    launch_token: str | None = field(repr=False)
    process: ProcessIdentity | None = field(repr=False)
    dependencies: str = field(repr=False)

    @classmethod
    def of(cls, record: ExecutionRecord, dependencies: str) -> AttemptVersion:
        """Take only the identity needed for comparison, never the raw payload."""
        if not isinstance(dependencies, str) or not dependencies.strip():
            raise ValueError("missing dependency identity")
        return cls(
            record.key,
            record.generation,
            record.revision,
            record.launch_token,
            record.process,
            dependencies,
        )


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """Keep capture, recovery and semantic acceptance independent."""

    version: AttemptVersion
    captured: bool | None
    recovery_required: bool | None
    acceptance: Acceptance = "unknown"

    def __post_init__(self) -> None:
        """Only explicit owner facts may establish capture or acceptance."""
        for flag in (self.captured, self.recovery_required):
            if flag is not None and type(flag) is not bool:
                raise ValueError("invalid collection evidence")
        if self.acceptance not in ("unknown", "pending", "accepted", "rejected"):
            raise ValueError("invalid acceptance")


@dataclass(frozen=True, slots=True)
class RetryFailure:
    """Carry one failure series. All times are integer UTC seconds."""

    version: AttemptVersion
    reason: str
    evidence_ref: str = field(repr=False)
    first_at: int
    last_at: int
    count: int
    retry_at: int

    def __post_init__(self) -> None:
        """Keep diagnostic codes safe and the retry interval ordered."""
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]*", self.reason)
            or not self.evidence_ref.strip()
        ):
            raise ValueError("invalid failure evidence")
        if (
            any(
                type(n) is not int
                for n in (self.first_at, self.last_at, self.retry_at, self.count)
            )
            or self.count < 1
            or not self.first_at <= self.last_at <= self.retry_at
        ):
            raise ValueError("invalid failure interval")

    @classmethod
    def record(
        cls,
        version: AttemptVersion,
        *,
        reason: str,
        evidence_ref: str,
        now: int,
        retry_at: int,
        previous: RetryFailure | None = None,
    ) -> RetryFailure:
        """Count an actual failed check, never an intervening automatic poll."""
        first, count = now, 1
        if (
            previous is not None
            and previous.version == version
            and previous.reason == reason
        ):
            if now < previous.last_at:
                raise ValueError("out-of-order failure")
            first, count = previous.first_at, previous.count + 1
        return cls(version, reason, evidence_ref, first, now, count, retry_at)


@dataclass(frozen=True, slots=True)
class AttemptObservation:
    """Separate physical history and reported collection from verified facts."""

    phase: str = "unknown"
    outcome: str | None = None
    history_seq: int | None = None
    collection: str | None = None
    check: CollectionCheck = "unknown"
    acceptance: Acceptance = "unknown"
    recheck: Recheck = "unavailable"


def _collection_check(
    record: ExecutionRecord, evidence: AttemptEvidence | None
) -> CollectionCheck:
    if record.phase in ("starting", "running", "stopping"):
        return "not_due"
    if record.phase == "unresolved" or evidence is None or evidence.captured is None:
        return "unknown"
    if evidence.captured is True:
        return "verified"
    # A new receipt can invalidate an old refusal before SQL is updated.
    if evidence.recovery_required is True:
        return "recovery_required"
    if evidence.recovery_required is None or record.collection == "collected":
        return "unknown"
    if record.phase == "prepared":
        return "not_due"
    return "pending" if record.outcome == "completed" else "unknown"


def observe_attempt(
    key: ExecutionKey,
    record: ExecutionRecord | None,
    *,
    access_current: bool,
    dependencies: str,
    now: int,
    evidence: AttemptEvidence | None = None,
    failure: RetryFailure | None = None,
    explicit: bool = False,
) -> AttemptObservation:
    """Report one exact owner read and the disposition of its previous delay."""
    if access_current is not True or record is None or record.key != key:
        return AttemptObservation()
    if type(now) is not int:
        raise ValueError("expected an integer UTC second")
    version = AttemptVersion.of(record, dependencies)
    stale = evidence is not None and evidence.version != version
    check = _collection_check(record, None if stale else evidence)
    acceptance: Acceptance = "unknown"
    recheck: Recheck = "due"
    if check == "verified" and evidence is not None:
        acceptance = evidence.acceptance
        recheck = "resolved"
    elif (
        not explicit
        and not stale
        and failure is not None
        and failure.version == version
        and now < failure.retry_at
    ):
        recheck = "deferred"
    return AttemptObservation(
        record.phase,
        record.outcome,
        record.history_seq,
        record.collection,
        check,
        acceptance,
        recheck,
    )
