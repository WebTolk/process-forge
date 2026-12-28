"""Store admitted Ledger presence observations in one Workplace registry."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Literal

from processforge_core.database import Database, DatabaseError, SchemaDefinition
from processforge_core.maintenance.execution_migration import _hash
from processforge_core.runtime.state_contracts import (
    Change,
    Fact,
    ForeignSource,
    Key,
    MessageConflict,
    Source,
    StaleRevision,
    State,
)
from processforge_core.runtime.workplace_state import WorkplaceState, workplace_state

PRESENCE_OWNER = "ledger.presence"
PRESENCE_TARGET = "runtime.presence"

_DDL = (
    """CREATE TABLE ledger_presence_sessions (
        database_uuid TEXT NOT NULL,
        binding_generation INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        project_id TEXT,
        PRIMARY KEY (database_uuid, binding_generation, session_id, agent_id)
    ) WITHOUT ROWID""",
    """CREATE INDEX ledger_presence_by_project
        ON ledger_presence_sessions (
            database_uuid, binding_generation, session_id, project_id
        )""",
)
PRESENCE_SCHEMA = SchemaDefinition(
    "ledger_presence",
    1,
    _DDL,
    _hash({"namespace": "ledger_presence", "version": 1, "statements": _DDL}),
)
_SCHEMAS = (PRESENCE_SCHEMA,)
_SESSION_QUERY = """
    SELECT agent_id, project_id FROM ledger_presence_sessions
    WHERE database_uuid = ? AND binding_generation = ? AND session_id = ?
"""
_BY_SESSION = _SESSION_QUERY + " LIMIT 2"
_BY_PROJECT = _SESSION_QUERY + " AND project_id = ? LIMIT 2"


class AmbiguousPresence(Exception):
    """Report multiple exact matches for a session selector."""


class InvalidPresenceTransition(Exception):
    """Reject an observation inconsistent with the current session."""


class _Operation(StrEnum):
    """Identify the admitted operation in the stored fact."""

    CHECK_IN = "check_in"
    HEARTBEAT = "heartbeat"
    CHECK_OUT = "check_out"
    IMPORT_OPEN = "import_open"
    IMPORT_CLOSED = "import_closed"


def _optional_id(value: str | None) -> None:
    """Accept an omitted identifier or a nonempty exact string."""
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError("invalid presence identifier")


def _session_key(agent_id: str, session_id: str) -> Key:
    """Keep agent and session identities as separate exact key parts."""
    return Key("presence", (agent_id, session_id))


@dataclass(frozen=True, slots=True)
class PresenceObservation:
    """Carry an observation whose origin and session were admitted by the caller."""

    generation: int
    project_id: str | None
    observation_source: str
    confirmed_at: int
    task_id: str | None = None

    def __post_init__(self) -> None:
        """Validate exact identifiers, a positive generation and UTC seconds."""
        if (
            type(self.generation) is not int
            or self.generation < 1
            or type(self.confirmed_at) is not int
            or not isinstance(self.observation_source, str)
            or not self.observation_source
        ):
            raise ValueError("invalid presence observation")
        _optional_id(self.project_id)
        _optional_id(self.task_id)


_Status = Literal["online", "stale", "checked_out"]


def presence_status(due_at: int | None, now: int) -> _Status:
    """Evaluate the Ledger's exclusive freshness deadline."""
    if due_at is None:
        return "checked_out"
    return "stale" if due_at <= now else "online"


@dataclass(frozen=True, slots=True)
class Presence:
    """Return a session observation and its freshness at the requested time."""

    agent_id: str
    session_id: str
    revision: int
    observation: PresenceObservation
    fresh_until: int | None
    status: _Status


def _valid_freshness(
    operation: _Operation, confirmed_at: int, fresh_until: int | None
) -> bool:
    """Require an expiry strictly after confirmation for an open session."""
    if operation in (_Operation.CHECK_OUT, _Operation.IMPORT_CLOSED):
        return fresh_until is None
    return type(fresh_until) is int and fresh_until > confirmed_at


@dataclass(frozen=True, slots=True)
class _PresenceValue:
    """Retain the exact input and the resulting task in the same fact."""

    operation: _Operation
    observation: PresenceObservation
    task_id: str | None

    def encode(self) -> str:
        """Encode a presence value for the A1 state owner."""
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_state(cls, state: State) -> _PresenceValue:
        """Decode a stored presence value and reject inconsistent state."""
        try:
            data = json.loads(state.value)
            operation = _Operation(data["operation"])
            observation = PresenceObservation(**data["observation"])
            task_id = data["task_id"]
            _optional_id(task_id)
        except (KeyError, TypeError, ValueError) as error:
            raise DatabaseError("database_corrupt") from error

        observed_task = observation.task_id
        if (
            (
                (operation is _Operation.CHECK_IN or observed_task is not None)
                and task_id != observed_task
            )
            or (operation is _Operation.CHECK_OUT and observed_task is not None)
            or (
                state.revision == 1
                and operation in (_Operation.HEARTBEAT, _Operation.CHECK_OUT)
            )
            or (
                operation in (_Operation.IMPORT_OPEN, _Operation.IMPORT_CLOSED)
                and (
                    state.revision != 1
                    or observation.generation != 1
                    or task_id != observed_task
                )
            )
            or not _valid_freshness(operation, observation.confirmed_at, state.due_at)
        ):
            raise DatabaseError("database_corrupt")
        return cls(operation, observation, task_id)

    def effective_observation(self) -> PresenceObservation:
        """Reflect the current task even when the signal omitted it."""
        return replace(self.observation, task_id=self.task_id)


@dataclass(frozen=True, slots=True)
class PresenceRepository:
    """Read or record presence for the bound Ledger source."""

    database: Database
    source: Source

    def __post_init__(self) -> None:
        """Require the Ledger owner before opening the physical registry."""
        if self.source.owner != PRESENCE_OWNER:
            raise ForeignSource(self.source)

    def find(
        self,
        *,
        session_id: str,
        now: int,
        agent_id: str | None = None,
        project_id: str | None = None,
    ) -> Presence | None:
        """Read one exact session, raising on ambiguity."""
        if not isinstance(session_id, str) or not session_id or type(now) is not int:
            raise ValueError("invalid presence selector")
        _optional_id(agent_id)
        _optional_id(project_id)
        with workplace_state(self.database, self.source, schemas=_SCHEMAS) as tx:
            indexed = None
            if agent_id is None:
                indexed = self._find_indexed(tx, session_id, project_id)
                if indexed is None:
                    return None
                agent_id = indexed[0]
            state = tx.read(_session_key(agent_id, session_id))
            if state is None:
                if indexed is not None:
                    raise DatabaseError("database_corrupt")
                return None
            found = _read_presence(tx, state, now)
            actual_project = found.observation.project_id
            if indexed is not None and indexed[1] != actual_project:
                raise DatabaseError("database_corrupt")
            if project_id is not None and project_id != actual_project:
                return None
            return found

    def read_import(
        self, tx: WorkplaceState, *, now: int
    ) -> tuple[tuple[Presence, ...], dict[str, Presence | None]]:
        """Read a reconciled initial stream in key order and resolve its index.

        Every indexed session has an entry. None denotes an ambiguous selector.
        The caller owns the bound read transaction and the maintenance freeze.
        """
        if tx.source != self.source:
            raise ForeignSource()
        if type(now) is not int:
            raise ValueError("invalid presence time")
        states = tx.snapshot().states
        if any(state.revision != 1 for state in states):
            raise DatabaseError("database_corrupt")
        exact = tuple(_read_presence(tx, state, now) for state in states)
        remaining = {(item.agent_id, item.session_id): item for item in exact}
        sessions: dict[str, Presence | None] = {}
        for agent, session, project in _session_rows(tx, len(states) + 1):
            match = remaining.pop((agent, session), None)
            if match is None or match.observation.project_id != project:
                raise DatabaseError("database_corrupt")
            sessions[session] = None if session in sessions else match
        if remaining:
            raise DatabaseError("database_corrupt")
        return exact, sessions

    def counts(
        self, workplace: Path, *, now: int, limit: int, deadline: float | None = None
    ) -> tuple[dict[str, int], bool]:
        """Count checked current sessions without recording expiry or exposing IDs."""
        if type(now) is not int:
            raise ValueError("invalid presence time")
        counts = dict.fromkeys(("online", "stale", "checked_out"), 0)
        with workplace_state(
            self.database,
            self.source,
            schemas=_SCHEMAS,
            workplace=workplace,
            deadline=deadline,
        ) as tx:
            states, complete = tx.bounded_current(limit)
            for state in states:
                if state.key.kind != "presence" or len(state.key.parts) != 2:
                    raise DatabaseError("database_corrupt")
                value = _decode_presence(tx, state)
                if value.observation.confirmed_at > now:
                    raise ValueError("presence observation is in the future")
                counts[presence_status(state.due_at, now)] += 1
        return counts, complete

    def _find_indexed(
        self, tx: WorkplaceState, session_id: str, project_id: str | None
    ) -> tuple[str, str | None] | None:
        """Look up at most two rows within the transaction's physical binding."""
        binding = (tx.source.database_uuid, tx.source.generation, session_id)
        if project_id is None:
            rows = tx.connection.execute(_BY_SESSION, binding).fetchall()
        else:
            rows = tx.connection.execute(_BY_PROJECT, (*binding, project_id)).fetchall()
        if len(rows) == 2:
            raise AmbiguousPresence(session_id)
        if not rows:
            return None
        agent_id, indexed_project = rows[0]
        return agent_id, indexed_project

    def check_in(
        self,
        agent_id: str,
        session_id: str,
        observation: PresenceObservation,
        *,
        expected: int,
        message_id: str,
        fresh_until: int,
    ) -> Fact:
        """Record the first observation of a newer admitted session generation."""
        fact = self._record(
            _Operation.CHECK_IN,
            _session_key(agent_id, session_id),
            observation,
            expected,
            message_id,
            fresh_until,
        )
        if fact is None:
            raise RuntimeError("check-in did not record a presence fact")
        return fact

    def heartbeat(
        self,
        agent_id: str,
        session_id: str,
        observation: PresenceObservation,
        *,
        expected: int,
        message_id: str,
        fresh_until: int,
    ) -> Fact | None:
        """Record activity or return None for an equivalent same-second heartbeat.

        A coalesced signal leaves its ID unclaimed. A retry is evaluated against
        the supplied revision again.
        """
        return self._record(
            _Operation.HEARTBEAT,
            _session_key(agent_id, session_id),
            observation,
            expected,
            message_id,
            fresh_until,
        )

    def check_out(
        self,
        agent_id: str,
        session_id: str,
        observation: PresenceObservation,
        *,
        expected: int,
        message_id: str,
    ) -> Fact:
        """Confirm the exit of the admitted current generation."""
        fact = self._record(
            _Operation.CHECK_OUT,
            _session_key(agent_id, session_id),
            observation,
            expected,
            message_id,
            None,
        )
        if fact is None:
            raise RuntimeError("check-out did not record a presence fact")
        return fact

    def _record(
        self,
        operation: _Operation,
        key: Key,
        observation: PresenceObservation,
        expected: int,
        message_id: str,
        fresh_until: int | None,
    ) -> Fact | None:
        """Resolve identity, revision and transition before recording one fact."""
        if (
            type(expected) is not int
            or expected < 0
            or not isinstance(message_id, str)
            or not message_id
            or (fresh_until is not None and type(fresh_until) is not int)
        ):
            raise ValueError("invalid presence write")
        with workplace_state(
            self.database, self.source, write=True, schemas=_SCHEMAS
        ) as tx:
            prior = tx.prior(message_id)
            if prior is not None:
                prior_value = _decode_presence(tx, prior.state)
                if (
                    prior.change.value != prior.state.value
                    or prior.change.due_at != prior.state.due_at
                ):
                    raise DatabaseError("database_corrupt")
                if (
                    prior.change.key != key
                    or prior.change.expected != expected
                    or prior.change.due_at != fresh_until
                    or prior.change.target != PRESENCE_TARGET
                    or prior_value.operation is not operation
                    or prior_value.observation != observation
                ):
                    raise MessageConflict(message_id)
                return prior

            current = tx.read(key)
            actual = 0 if current is None else current.revision
            if expected != actual:
                raise StaleRevision(key, expected, actual)
            previous = None if current is None else _decode_presence(tx, current)
            task_id = _next_task(operation, previous, observation)
            if not _valid_freshness(operation, observation.confirmed_at, fresh_until):
                raise ValueError("presence freshness must follow confirmation")
            value = _PresenceValue(operation, observation, task_id)
            if (
                operation is _Operation.HEARTBEAT
                and previous is not None
                and previous.operation is operation
                and current is not None
                and current.due_at == fresh_until
                and previous.effective_observation() == value.effective_observation()
            ):
                return None

            fact = tx.apply(
                Change(
                    tx.source,
                    key,
                    expected,
                    message_id,
                    value.encode(),
                    fresh_until,
                    PRESENCE_TARGET,
                )
            )
            if operation is _Operation.CHECK_IN:
                _index_session(tx, key, observation.project_id)
            return fact


def _next_task(
    operation: _Operation,
    previous: _PresenceValue | None,
    observation: PresenceObservation,
) -> str | None:
    """Check generation, project and time before resolving the next task."""
    if operation in (_Operation.IMPORT_OPEN, _Operation.IMPORT_CLOSED):
        if previous is not None:
            raise InvalidPresenceTransition("import requires a new session key")
        return observation.task_id
    if (
        previous is not None
        and observation.confirmed_at < previous.observation.confirmed_at
    ):
        raise InvalidPresenceTransition("late presence observation")
    if operation is _Operation.CHECK_IN:
        if (
            previous is not None
            and observation.generation <= previous.observation.generation
        ):
            raise InvalidPresenceTransition("check-in requires a newer generation")
        return observation.task_id
    if (
        previous is None
        or previous.operation in (_Operation.CHECK_OUT, _Operation.IMPORT_CLOSED)
        or previous.observation.generation != observation.generation
        or previous.observation.project_id != observation.project_id
    ):
        raise InvalidPresenceTransition("session generation is not current and open")
    if operation is _Operation.CHECK_OUT and observation.task_id is not None:
        raise InvalidPresenceTransition("check-out cannot change the session task")
    return previous.task_id if observation.task_id is None else observation.task_id


def _decode_presence(tx: WorkplaceState, state: State) -> _PresenceValue:
    """Validate a stored value against its immediate predecessor."""
    value = _PresenceValue.from_state(state)
    prior = tx.previous(state)
    previous = None if prior is None else _PresenceValue.from_state(prior)
    try:
        task_id = _next_task(value.operation, previous, value.observation)
    except InvalidPresenceTransition as error:
        raise DatabaseError("database_corrupt") from error
    if value.task_id != task_id:
        raise DatabaseError("database_corrupt")
    return value


def _read_presence(tx: WorkplaceState, state: State, now: int) -> Presence:
    """Use the same validated projection for point and import reads."""
    if state.key.kind != "presence" or len(state.key.parts) != 2:
        raise DatabaseError("database_corrupt")
    agent, session = state.key.parts
    value = _decode_presence(tx, state)
    return Presence(
        agent,
        session,
        state.revision,
        value.effective_observation(),
        state.due_at,
        presence_status(state.due_at, now),
    )


def initial_presence(
    source: Source,
    agent_id: str,
    session_id: str,
    observation: PresenceObservation,
    fresh_until: int | None,
) -> State:
    """Describe the first observation in an isolated import, without a new login."""
    operation = (
        _Operation.IMPORT_CLOSED if fresh_until is None else _Operation.IMPORT_OPEN
    )
    if (
        source.owner != PRESENCE_OWNER
        or observation.generation != 1
        or not _valid_freshness(operation, observation.confirmed_at, fresh_until)
    ):
        raise ValueError("invalid initial observation")
    return State(
        _session_key(agent_id, session_id),
        1,
        _PresenceValue(operation, observation, observation.task_id).encode(),
        fresh_until,
    )


def _session_rows(
    tx: WorkplaceState, limit: int
) -> Iterable[tuple[str, str, str | None]]:
    """Read the actual session index for this physical binding in one query."""
    return tx.connection.execute(
        "SELECT agent_id,session_id,project_id FROM ledger_presence_sessions "
        "WHERE database_uuid=? AND binding_generation=? LIMIT ?",
        (tx.source.database_uuid, tx.source.generation, limit),
    )


def import_sessions(
    tx: WorkplaceState, facts: tuple[Fact, ...], *, create: bool
) -> bool:
    """Build an empty session index or compare the full imported projection."""
    existing = set(_session_rows(tx, len(facts) + 1))
    if create and existing:
        return False
    expected = set()
    for fact in facts:
        state = fact.state
        project = _decode_presence(tx, state).observation.project_id
        if create:
            _index_session(tx, state.key, project)
        expected.add((*state.key.parts, project))
    return create or existing == expected


def _index_session(tx: WorkplaceState, key: Key, project_id: str | None) -> None:
    """Update the session selector in the same transaction as the accepted fact."""
    agent_id, session_id = key.parts
    binding = (tx.source.database_uuid, tx.source.generation)
    tx.connection.execute(
        """
        INSERT INTO ledger_presence_sessions
            (database_uuid, binding_generation, session_id, agent_id, project_id)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (database_uuid, binding_generation, session_id, agent_id)
        DO UPDATE SET project_id = excluded.project_id
        """,
        (*binding, session_id, agent_id, project_id),
    )
