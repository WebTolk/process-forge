"""Confirm a frozen Workplace import through the two owners' query interfaces."""

from __future__ import annotations

from ..agents.director_leases import (
    OWNER,
    DirectorLeases,
    Lease,
    LeaseHolder,
    LeaseStatus,
    initial_lease,
)
from ..agents.presence_repository import (
    PRESENCE_OWNER,
    Presence,
    PresenceObservation,
    PresenceRepository,
    initial_presence,
    presence_status,
)
from ..database import Database
from ..maintenance.contracts import MaintenanceError
from .state_contracts import ForeignSource, Source, State
from .workplace_state import WorkplaceState


def _check_presence(
    source: Source, expected: State, found: Presence | None, now: int
) -> None:
    deadline = expected.due_at
    if (
        type(found) is not Presence
        or type(found.revision) is not int
        or found.revision != 1
        or type(found.observation) is not PresenceObservation
        or type(found.observation.generation) is not int
        or found.observation.generation != 1
        or type(found.observation.confirmed_at) is not int
        or type(found.fresh_until) is not type(deadline)
        or found.fresh_until != deadline
        or found.status != presence_status(deadline, now)
    ):
        raise MaintenanceError("workplace_import_conflict")
    try:
        actual = initial_presence(
            source,
            found.agent_id,
            found.session_id,
            found.observation,
            found.fresh_until,
        )
    except ValueError as error:
        raise MaintenanceError("workplace_import_conflict") from error
    if actual != expected:
        raise MaintenanceError("workplace_import_conflict")


def _presence(
    repository: PresenceRepository,
    tx: WorkplaceState,
    states: tuple[State, ...],
    now: int,
) -> None:
    exact, indexed = repository.read_import(tx, now=now)
    if len(exact) != len(states):
        raise MaintenanceError("workplace_import_conflict")
    sessions: dict[str, State | None] = {}
    for state, found in zip(states, exact, strict=True):
        _check_presence(repository.source, state, found, now)
        session = state.key.parts[1]
        sessions[session] = None if session in sessions else state

    if indexed.keys() != sessions.keys():
        raise MaintenanceError("workplace_import_session_conflict")
    for session, unique in sessions.items():
        if unique is not None:
            _check_presence(repository.source, unique, indexed[session], now)
        elif indexed[session] is not None:
            raise MaintenanceError("workplace_import_session_conflict")


def _lease_state(source: Source, lease: Lease | None) -> State:
    # The source isn't encoded in the state value. Check it independently.
    if (
        type(lease) is not Lease
        or type(lease.source) is not Source
        or lease.source != source
        or type(lease.source.generation) is not int
        or type(lease.holder) is not LeaseHolder
        or type(lease.status) is not LeaseStatus
    ):
        raise MaintenanceError("workplace_import_conflict")
    return initial_lease(lease)


def _leases(
    repository: DirectorLeases,
    tx: WorkplaceState,
    states: tuple[State, ...],
    now: int,
) -> None:
    current, due = repository.read_import(tx, now=now)
    if tuple(_lease_state(tx.source, item) for item in current) != states:
        raise MaintenanceError("workplace_import_conflict")
    # Only active issuances have a deadline in the approved initial state.
    deadlines = sorted(
        (state.due_at, state.key.parts, state)
        for state in states
        if state.due_at is not None and state.due_at <= now
    )
    expected = tuple(state for _, _, state in deadlines)
    if tuple(_lease_state(tx.source, item) for item in due) != expected:
        raise MaintenanceError("workplace_import_conflict")


def verify_import_reads(
    database: Database,
    source: Source,
    *,
    tx: WorkplaceState,
    states: tuple[State, ...],
    now: int,
) -> None:
    """Compare the owner's snapshot in full key order, independent of file order."""
    ordered = tuple(sorted(states, key=lambda state: state.key.parts))
    if source.owner == PRESENCE_OWNER:
        _presence(PresenceRepository(database, source), tx, ordered, now)
    elif source.owner == OWNER:
        _leases(DirectorLeases(database, source), tx, ordered, now)
    else:
        raise ForeignSource()
