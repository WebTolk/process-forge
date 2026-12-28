"""Director's scoped agent leases in the Workplace state store."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from sqlite3 import Connection
from time import time_ns

from processforge_core.database import Database
from processforge_core.runtime.state_contracts import (
    Change,
    ForeignSource,
    Key,
    MessageConflict,
    Source,
    StaleRevision,
    State,
)
from processforge_core.runtime.workplace_state import WorkplaceState, workplace_state

OWNER = "director.leases"
DELIVERY_TARGET = "runtime.director"


class LeaseStatus(StrEnum):
    """Describe the last recorded lifecycle state of an issuance."""

    ACTIVE = "active"
    RELEASED = "released"
    REVOKED = "revoked"
    EXPIRED = "expired"


_TERMINAL_STATUS = {
    "release": LeaseStatus.RELEASED,
    "revoke": LeaseStatus.REVOKED,
    "expire": LeaseStatus.EXPIRED,
}


class LeaseDenied(Exception):
    """Signal a denied action or invalid stored lease."""


def lease_key(
    project_id: str, process_id: str, run_id: str, task_id: str, lease_id: str
) -> Key:
    """Identify a lease by every scope component and its own ID."""
    return Key("lease", (project_id, process_id, run_id, task_id, lease_id))


@dataclass(frozen=True, slots=True)
class LeaseHolder:
    """Bind the exact agent and session to an independently admitted access ID."""

    agent_id: str
    session_id: str
    access_id: str

    def __post_init__(self) -> None:
        """Require each opaque component without normalizing its spelling."""
        for value in (self.agent_id, self.session_id, self.access_id):
            if not isinstance(value, str) or not value:
                raise ValueError("expected a nonempty holder identity component")


@dataclass(frozen=True, slots=True)
class Lease:
    """Describe a recorded issuance and revision, without proving current access."""

    source: Source
    key: Key
    holder: LeaseHolder
    issue: int
    revision: int
    status: LeaseStatus
    issued_at: int
    expires_at: int
    updated_at: int


class DirectorLeases:
    """Apply already admitted Director operations in one bound Workplace."""

    def __init__(
        self,
        database: Database,
        source: Source,
        *,
        clock: Callable[[], int] | None = None,
    ) -> None:
        """Bind the store and an optional trusted UTC-seconds clock."""
        if source.owner != OWNER:
            raise ForeignSource("expected the Director lease owner")
        self._database = database
        self._source = source
        self._clock = _utc_now if clock is None else clock

    def read(self, key: Key) -> Lease | None:
        """Read the recorded state of one exact key."""
        _check_key(key)
        with workplace_state(self._database, self._source) as tx:
            return self._read(tx, key)

    def counts(
        self, workplace: Path, *, now: int, limit: int, deadline: float | None = None
    ) -> tuple[dict[str, int], bool]:
        """Observe current terms without expiring, renewing or authorizing a lease."""
        _check_second(now)
        counts = dict.fromkeys(("held", "expired", "inactive"), 0)
        with workplace_state(
            self._database, self._source, workplace=workplace, deadline=deadline
        ) as tx:
            states, complete = tx.bounded_current(limit)
            for state in states:
                lease, _ = _decode_transition(tx, state)
                if lease.updated_at > now:
                    raise LeaseDenied("lease observation is in the future")
                if lease.status is LeaseStatus.ACTIVE:
                    counts["held" if _in_term(lease, now) else "expired"] += 1
                elif lease.status is LeaseStatus.EXPIRED:
                    counts["expired"] += 1
                else:
                    counts["inactive"] += 1
        return counts, complete

    def due(self, now: int, limit: int) -> tuple[Lease, ...]:
        """Read an inclusive batch by deadline and full key without claiming it."""
        _check_second(now)
        if type(limit) is not int or limit <= 0:
            raise ValueError("expected a positive batch limit")
        with workplace_state(self._database, self._source) as tx:
            return _decode_leases(tx, tx.due(now, limit))

    def read_import(
        self, tx: WorkplaceState, *, now: int
    ) -> tuple[tuple[Lease, ...], tuple[Lease, ...]]:
        """Read all initial issuances and the actual due batch in one snapshot."""
        if tx.source != self._source:
            raise ForeignSource()
        _check_second(now)
        states = tx.snapshot().states
        if any(state.revision != 1 for state in states):
            raise LeaseDenied("expected initial lease revisions")
        current = _decode_leases(tx, states)
        due = _decode_leases(tx, tx.due(now, len(states) + 1))
        return current, due

    def grant(
        self,
        key: Key,
        holder: LeaseHolder,
        *,
        expected_revision: int,
        message_id: str,
        expires_at: int,
    ) -> Lease:
        """Create an issuance on an absent key or after a terminal transition."""
        _check_second(expires_at)
        return self._apply(
            "grant", key, holder, expected_revision, message_id, expires_at=expires_at
        )

    def renew(self, expected: Lease, *, message_id: str, expires_at: int) -> Lease:
        """Extend the live issuance without changing its number or holder."""
        _check_second(expires_at)
        return self._update("renew", expected, message_id, expires_at=expires_at)

    def release(self, expected: Lease, *, message_id: str) -> Lease:
        """Close a live issuance at its holder's request."""
        return self._update("release", expected, message_id)

    def revoke(self, expected: Lease, *, message_id: str) -> Lease:
        """Close an active record by an independently admitted Director decision."""
        return self._update("revoke", expected, message_id)

    def expire(self, expected: Lease, *, message_id: str) -> Lease:
        """Close an observed issuance if its revision is current and its term is due."""
        return self._update("expire", expected, message_id)

    @contextmanager
    def authorized(
        self, expected: Lease, *, key: Key, holder: LeaseHolder
    ) -> Iterator[Connection]:
        """Guard short local SQL after the caller has checked its capsule and ACL.

        Supply the independently admitted key and holder for this operation.
        Use the connection only within the context and leave transaction control
        to the store.
        """
        self._check_expected(expected)
        with workplace_state(self._database, self._source, write=True) as tx:
            if expected.key != key or expected.holder != holder:
                raise LeaseDenied("lease does not match the admitted scope and holder")
            current = self._read_expected(tx, key, expected.revision)
            lease = _match_active(current, holder, expected.issue)
            _require_live(lease, self._now())
            yield tx.connection

    def _update(
        self,
        operation: str,
        expected: Lease,
        message_id: str,
        *,
        expires_at: int | None = None,
    ) -> Lease:
        """Apply an operation addressed to an observed issuance."""
        self._check_expected(expected)
        return self._apply(
            operation,
            expected.key,
            expected.holder,
            expected.revision,
            message_id,
            issue=expected.issue,
            expires_at=expires_at,
        )

    def _apply(
        self,
        operation: str,
        key: Key,
        holder: LeaseHolder,
        expected_revision: int,
        message_id: str,
        *,
        issue: int | None = None,
        expires_at: int | None = None,
    ) -> Lease:
        """Resolve message identity before deciding and committing a new transition."""
        _check_key(key)
        if not isinstance(holder, LeaseHolder):
            raise ValueError("expected an exact lease holder")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected a nonnegative lease revision")
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("expected a nonempty message ID")

        with workplace_state(self._database, self._source, write=True) as tx:
            prior = tx.prior(message_id)
            if prior is not None:
                if (
                    prior.change.source != self._source
                    or prior.change.key != key
                    or prior.change.expected != expected_revision
                    or prior.change.target != DELIVERY_TARGET
                ):
                    raise MessageConflict(message_id)
                saved, saved_operation = _decode_transition(tx, prior.state)
                # The accepted holder and supplied deadline survive normalization.
                # A grant has no expected issuance. Its result has a new one.
                if (
                    saved_operation != operation
                    or saved.holder != holder
                    or (issue is not None and saved.issue != issue)
                    or (expires_at is not None and saved.expires_at != expires_at)
                ):
                    raise MessageConflict(message_id)
                return saved

            current = self._read_expected(tx, key, expected_revision)
            updated = _next_lease(
                self._source,
                key,
                current,
                holder,
                operation=operation,
                issue=issue,
                expires_at=expires_at,
                now=self._now(),
            )

            tx.apply(
                Change(
                    self._source,
                    key,
                    expected_revision,
                    message_id,
                    _encode(updated, operation),
                    updated.expires_at
                    if updated.status is LeaseStatus.ACTIVE
                    else None,
                    DELIVERY_TARGET,
                )
            )
            return updated

    def _read(self, tx: WorkplaceState, key: Key) -> Lease | None:
        """Decode the current record in the caller's transaction."""
        state = tx.read(key)
        return None if state is None else _decode_transition(tx, state)[0]

    def _read_expected(
        self, tx: WorkplaceState, key: Key, expected: int
    ) -> Lease | None:
        """Reject a stale revision before making a decision about current state."""
        current = self._read(tx, key)
        actual = 0 if current is None else current.revision
        if expected != actual:
            raise StaleRevision(key, expected, actual)
        return current

    def _check_expected(self, expected: Lease) -> None:
        """Validate the caller's binding and concurrency identity."""
        if expected.source != self._source:
            raise ForeignSource("lease belongs to another source binding")
        _check_key(expected.key)
        if not isinstance(expected.holder, LeaseHolder):
            raise ValueError("expected an exact lease holder")
        for value in (expected.issue, expected.revision):
            if type(value) is not int or value < 1:
                raise ValueError("expected a positive lease issuance and revision")

    def _now(self) -> int:
        """Read current UTC seconds with the write transaction held."""
        now = self._clock()
        _check_second(now)
        return now


def _match_active(lease: Lease | None, holder: LeaseHolder, issue: int | None) -> Lease:
    """Require the exact recorded holder of the expected active issuance."""
    if (
        lease is None
        or lease.status is not LeaseStatus.ACTIVE
        or lease.holder != holder
        or lease.issue != issue
    ):
        raise LeaseDenied("expected issuance and holder are no longer active")
    return lease


def _in_term(lease: Lease, now: int) -> bool:
    """Use the same exclusive end for an observation and a guarded operation."""
    return lease.issued_at <= now < lease.expires_at


def _require_live(lease: Lease, now: int) -> None:
    """Require current time within the live issuance and after its last update."""
    if now < lease.updated_at or not _in_term(lease, now):
        raise LeaseDenied("lease is outside its valid term")


def _transition(
    lease: Lease, operation: str, expires_at: int | None, now: int
) -> Lease:
    """Advance the existing issuance and keep the original issue time."""
    if operation in ("renew", "release"):
        _require_live(lease, now)
    if operation == "renew":
        if expires_at is None:
            raise LeaseDenied("renewal requires an expiry time")
        if expires_at <= lease.expires_at:
            raise LeaseDenied("renewal must extend the current term")
        return replace(
            lease, revision=lease.revision + 1, expires_at=expires_at, updated_at=now
        )
    if operation == "expire" and now < lease.expires_at:
        raise LeaseDenied("lease deadline has not arrived")
    return replace(
        lease,
        revision=lease.revision + 1,
        status=_TERMINAL_STATUS[operation],
        updated_at=now,
    )


def _next_lease(
    source: Source,
    key: Key,
    current: Lease | None,
    holder: LeaseHolder,
    *,
    operation: str,
    issue: int | None,
    expires_at: int | None,
    now: int,
) -> Lease:
    """Derive a legal lease from its predecessor and operation time."""
    if current is not None and now < current.updated_at:
        raise LeaseDenied("lease time precedes the last transition")
    if operation != "grant":
        lease = _match_active(current, holder, issue)
        return _transition(lease, operation, expires_at, now)
    if current is not None and current.status is LeaseStatus.ACTIVE:
        raise LeaseDenied("close the current issuance before regranting")
    if expires_at is None:
        raise LeaseDenied("grant requires an expiry time")
    if expires_at <= now:
        raise LeaseDenied("lease expires at or before issuance")
    return Lease(
        source,
        key,
        holder,
        1 if current is None else current.issue + 1,
        1 if current is None else current.revision + 1,
        LeaseStatus.ACTIVE,
        now,
        expires_at,
        now,
    )


def _decode_leases(tx: WorkplaceState, states: tuple[State, ...]) -> tuple[Lease, ...]:
    """Apply the exact read's transition checks to each selected issuance."""
    return tuple(_decode_transition(tx, state)[0] for state in states)


def _decode_transition(tx: WorkplaceState, state: State) -> tuple[Lease, str]:
    """Validate the stored operation against its immediate predecessor."""
    lease, operation = _decode(tx.source, state)
    previous = tx.previous(state)
    if operation == "import":
        if previous is not None:
            raise LeaseDenied("import requires a new lease key")
        return lease, operation
    predecessor = None if previous is None else _decode(tx.source, previous)[0]
    expected = _next_lease(
        tx.source,
        lease.key,
        predecessor,
        lease.holder,
        operation=operation,
        issue=lease.issue,
        expires_at=lease.expires_at,
        now=lease.updated_at,
    )
    if lease != expected:
        raise LeaseDenied("stored lease does not match its transition")
    return lease, operation


def initial_lease(lease: Lease) -> State:
    """Capture a verified issuance in a fresh stream without granting access."""
    if lease.source.owner != OWNER:
        raise ForeignSource()
    due = lease.expires_at if lease.status is LeaseStatus.ACTIVE else None
    value = _encode(lease, "import")
    state = State(lease.key, lease.revision, value, due)
    _decode(lease.source, state)
    return state


def _encode(lease: Lease, operation: str) -> str:
    """Persist the accepted operation and the lease data owned by Director."""
    return json.dumps(
        {
            "operation": operation,
            "holder": asdict(lease.holder),
            "issue": lease.issue,
            "status": lease.status,
            "issued_at": lease.issued_at,
            "expires_at": lease.expires_at,
            "updated_at": lease.updated_at,
        },
        separators=(",", ":"),
    )


def _decode(source: Source, state: State) -> tuple[Lease, str]:
    """Recover and validate a current record or a historical result."""
    try:
        _check_key(state.key)
        data = json.loads(state.value)
        holder = LeaseHolder(**data["holder"])
        issue: object = data["issue"]
        status = LeaseStatus(data["status"])
        operation: object = data["operation"]
        issued_at: int = data["issued_at"]
        expires_at: int = data["expires_at"]
        updated_at: int = data["updated_at"]
        for second in (issued_at, expires_at, updated_at):
            _check_second(second)
    except (KeyError, TypeError, ValueError) as exc:
        raise LeaseDenied("invalid stored lease data") from exc

    if (
        type(issue) is not int
        or type(state.revision) is not int
        or not 1 <= issue <= state.revision
    ):
        raise LeaseDenied("invalid stored issuance or revision")
    if not isinstance(operation, str):
        raise LeaseDenied("invalid stored lease operation")
    expected_status = (
        LeaseStatus.ACTIVE
        if operation in ("grant", "renew")
        else _TERMINAL_STATUS.get(operation)
    )
    if operation == "import":
        if (
            state.revision != 1
            or issue != 1
            or (status is LeaseStatus.EXPIRED and updated_at < expires_at)
        ):
            raise LeaseDenied("invalid initial lease")
    elif status is not expected_status:
        raise LeaseDenied("stored lease operation and status disagree")
    if issued_at >= expires_at or updated_at < issued_at:
        raise LeaseDenied("stored lease times are out of order")
    if (
        (operation == "grant" and updated_at != issued_at)
        or (operation in ("renew", "release") and updated_at >= expires_at)
        or (operation == "expire" and updated_at < expires_at)
    ):
        raise LeaseDenied("stored lease operation time is outside its allowed term")
    expected_due = expires_at if status is LeaseStatus.ACTIVE else None
    if state.due_at != expected_due or (
        expected_due is not None and type(state.due_at) is not int
    ):
        raise LeaseDenied("stored lease index and expiry disagree")

    return (
        Lease(
            source,
            state.key,
            holder,
            issue,
            state.revision,
            status,
            issued_at,
            expires_at,
            updated_at,
        ),
        operation,
    )


def _check_key(key: Key) -> None:
    """Require the complete Director lease key."""
    if not isinstance(key, Key) or key.kind != "lease" or len(key.parts) != 5:
        raise ValueError("expected a full Director lease key")


def _check_second(value: int) -> None:
    """Require an exact UTC epoch second representable by the SQL store."""
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError("expected an integer UTC second in the SQL range")


def _utc_now() -> int:
    """Read the wall clock in whole UTC epoch seconds."""
    return time_ns() // 1_000_000_000
