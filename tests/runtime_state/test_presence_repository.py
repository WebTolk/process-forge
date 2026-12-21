"""Ledger presence behavior on a prepared Workplace registry."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Barrier

import pytest

from processforge_core.agents.presence_repository import (
    _BY_PROJECT,
    _BY_SESSION,
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    AmbiguousPresence,
    InvalidPresenceTransition,
    PresenceObservation,
    PresenceRepository,
)
from processforge_core.database import DatabaseError
from processforge_core.runtime.state_contracts import (
    Change,
    Cursor,
    ForeignSource,
    Key,
    MessageConflict,
    Receipt,
    StaleRevision,
)
from processforge_core.runtime.workplace_state import workplace_state

from .workplace import prepared_workplace

OBSERVATION = PresenceObservation(1, "project", "host", 10, "task-a")
SCHEMAS = (PRESENCE_SCHEMA,)


@pytest.fixture
def repository(tmp_path: Path) -> PresenceRepository:
    """Bind the Ledger repository to an isolated real registry."""
    database, source = prepared_workplace(tmp_path, PRESENCE_OWNER, PRESENCE_SCHEMA)
    return PresenceRepository(database, source)


def test_lookup_uses_exact_keys_and_project_index(
    repository: PresenceRepository,
) -> None:
    """Find independent sessions and distinguish filtered absence from ambiguity."""
    other_project = replace(OBSERVATION, project_id="other-project")
    repository.check_in(
        "agent", "a:b", OBSERVATION, expected=0, message_id="pair", fresh_until=30
    )
    repository.check_in(
        "agent:a", "b", OBSERVATION, expected=0, message_id="separator", fresh_until=30
    )
    repository.check_in(
        "agent", "b", other_project, expected=0, message_id="second", fresh_until=30
    )

    with pytest.raises(AmbiguousPresence):
        repository.find(session_id="b", now=10)
    selected = repository.find(session_id="b", project_id="project", now=10)
    assert selected is not None
    assert (selected.agent_id, selected.session_id) == ("agent:a", "b")
    assert (
        repository.find(session_id="b", agent_id="agent", project_id="project", now=10)
        is None
    )
    exact = repository.find(
        session_id="b", agent_id="agent", project_id="other-project", now=10
    )
    assert exact is not None
    assert exact.observation == other_project
    parallel = repository.find(session_id="a:b", agent_id="agent", now=10)
    assert parallel is not None
    assert parallel.observation == OBSERVATION
    assert repository.find(session_id="unknown", now=10) is None

    with workplace_state(repository.database, repository.source, schemas=SCHEMAS) as tx:
        scope = (tx.source.database_uuid, tx.source.generation, "b")
        unfiltered_plan = tx.connection.execute(
            "EXPLAIN QUERY PLAN " + _BY_SESSION, scope
        ).fetchall()
        project_plan = tx.connection.execute(
            "EXPLAIN QUERY PLAN " + _BY_PROJECT, (*scope, "project")
        ).fetchall()
    assert any("SEARCH ledger_presence_sessions" in row[3] for row in unfiltered_plan)
    assert any(
        "SEARCH ledger_presence_sessions" in row[3]
        and "ledger_presence_by_project" in row[3]
        for row in project_plan
    )


def test_heartbeat_coalesces_only_equivalent_confirmed_activity(
    repository: PresenceRepository,
) -> None:
    """Keep the first heartbeat and an explicit same-second task change."""
    opened = repository.check_in(
        "agent", "session", OBSERVATION, expected=0, message_id="entry", fresh_until=30
    )
    other = repository.check_in(
        "agent",
        "another-session",
        replace(OBSERVATION, task_id="other-task"),
        expected=0,
        message_id="other-entry",
        fresh_until=30,
    )
    omitted_task = replace(OBSERVATION, task_id=None)
    first = repository.heartbeat(
        "agent", "session", omitted_task, expected=1, message_id="hb", fresh_until=30
    )
    assert first is not None
    assert first.state.revision == opened.state.revision + 1
    assert first.cursor.position == other.cursor.position + 1
    assert (
        repository.heartbeat(
            "agent",
            "session",
            OBSERVATION,
            expected=2,
            message_id="coalesced",
            fresh_until=30,
        )
        is None
    )

    changed = repository.heartbeat(
        "agent",
        "session",
        replace(OBSERVATION, task_id="task-b"),
        expected=2,
        message_id="change-task",
        fresh_until=30,
    )
    assert changed is not None
    assert changed.cursor.position == first.cursor.position + 1
    current = repository.find(session_id="session", now=10)
    assert current is not None
    assert current.revision == 3
    assert current.observation.task_id == "task-b"

    with workplace_state(
        repository.database, repository.source, write=True, schemas=SCHEMAS
    ) as tx:
        assert tx.prior("coalesced") is None
        assert tx.acknowledge(Receipt(tx.source, "hb", PRESENCE_TARGET))
    assert (
        repository.heartbeat(
            "agent",
            "session",
            omitted_task,
            expected=1,
            message_id="hb",
            fresh_until=30,
        )
        == first
    )
    with pytest.raises(MessageConflict):
        repository.heartbeat(
            "agent", "session", OBSERVATION, expected=1, message_id="hb", fresh_until=30
        )
    with pytest.raises(MessageConflict):
        repository.heartbeat(
            "agent",
            "another-session",
            omitted_task,
            expected=1,
            message_id="hb",
            fresh_until=30,
        )
    with pytest.raises(StaleRevision):
        repository.heartbeat(
            "agent",
            "session",
            OBSERVATION,
            expected=2,
            message_id="coalesced",
            fresh_until=30,
        )

    with workplace_state(repository.database, repository.source, schemas=SCHEMAS) as tx:
        assert tx.snapshot().cursor == changed.cursor
        assert tx.pending(PRESENCE_TARGET, 10) == (opened, other, changed)


def test_session_generation_and_status(repository: PresenceRepository) -> None:
    """Read staleness without writing and fence late signals and exited generations."""
    repository.check_in(
        "agent", "session", OBSERVATION, expected=0, message_id="entry", fresh_until=30
    )
    online = repository.find(session_id="session", now=29)
    stale = repository.find(session_id="session", now=30)
    assert online is not None and online.status == "online"
    assert stale is not None and stale.status == "stale"
    assert stale.revision == online.revision == 1
    assert stale.observation == online.observation == OBSERVATION
    for invalid in (
        replace(OBSERVATION, confirmed_at=9),
        replace(OBSERVATION, generation=2),
        replace(OBSERVATION, project_id="elsewhere"),
    ):
        with pytest.raises(InvalidPresenceTransition):
            repository.heartbeat(
                "agent",
                "session",
                invalid,
                expected=1,
                message_id="rejected",
                fresh_until=50,
            )

    exit_observation = replace(OBSERVATION, confirmed_at=35, task_id=None)
    exited = repository.check_out(
        "agent", "session", exit_observation, expected=1, message_id="exit"
    )
    assert exited.cursor.position == 2
    closed = repository.find(session_id="session", now=40)
    assert closed is not None and closed.status == "checked_out"
    assert closed.fresh_until is None
    assert closed.observation.task_id == "task-a"
    with pytest.raises(InvalidPresenceTransition):
        repository.heartbeat(
            "agent",
            "session",
            replace(exit_observation, confirmed_at=41),
            expected=2,
            message_id="late-heartbeat",
            fresh_until=50,
        )
    with pytest.raises(InvalidPresenceTransition):
        repository.check_in(
            "agent",
            "session",
            exit_observation,
            expected=2,
            message_id="same-generation",
            fresh_until=50,
        )

    next_generation = PresenceObservation(2, "other-project", "hook", 41)
    reopened = repository.check_in(
        "agent",
        "session",
        next_generation,
        expected=2,
        message_id="entry-2",
        fresh_until=50,
    )
    assert reopened.cursor.position == 3
    assert (
        repository.check_out(
            "agent", "session", exit_observation, expected=1, message_id="exit"
        )
        == exited
    )
    with pytest.raises(InvalidPresenceTransition):
        repository.check_out(
            "agent",
            "session",
            replace(exit_observation, confirmed_at=42),
            expected=3,
            message_id="old-exit",
        )
    assert repository.find(session_id="session", project_id="project", now=42) is None
    current = repository.find(session_id="session", project_id="other-project", now=42)
    assert current is not None and current.status == "online"
    assert current.observation == next_generation


@pytest.mark.parametrize(
    ("operation", "observed_task", "resolved_task", "confirmed_at", "due_at"),
    [
        pytest.param("heartbeat", "task-a", "task-b", 10, 30, id="contradictory-task"),
        pytest.param("heartbeat", None, "", 10, 30, id="invalid-inherited-task"),
        pytest.param("heartbeat", None, "task-b", 10, 30, id="wrong-inherited-task"),
        pytest.param("check_out", None, "task-b", 10, None, id="wrong-exit-task"),
        pytest.param("check_out", None, "task-a", 10, 30, id="exit-with-deadline"),
        pytest.param("heartbeat", "task-a", "task-a", 10, None, id="missing-deadline"),
        pytest.param(
            "heartbeat", "task-a", "task-a", 10, 10, id="deadline-at-confirmation"
        ),
        pytest.param(
            "heartbeat", "task-a", "task-a", True, 30, id="boolean-confirmation"
        ),
        pytest.param(
            "heartbeat", "task-a", "task-a", 10.5, 30, id="fractional-confirmation"
        ),
    ],
)
def test_rejects_corrupted_presence_without_writing(
    repository: PresenceRepository,
    operation: str,
    observed_task: str | None,
    resolved_task: str,
    confirmed_at: int | float,
    due_at: int | None,
) -> None:
    """Reject corrupt current and historical values without publishing a change."""
    opened = repository.check_in(
        "agent", "session", OBSERVATION, expected=0, message_id="entry", fresh_until=30
    )
    observation = replace(OBSERVATION, task_id=observed_task)
    observed = asdict(observation)
    observed["confirmed_at"] = confirmed_at
    value = json.dumps(
        {"operation": operation, "observation": observed, "task_id": resolved_task}
    )
    key = Key("presence", ("agent", "session"))
    with workplace_state(
        repository.database, repository.source, write=True, schemas=SCHEMAS
    ) as tx:
        corrupt = tx.apply(
            replace(
                opened.change,
                expected=1,
                message_id="corrupt",
                value=value,
                due_at=due_at,
            )
        )
        cursor = tx.snapshot().cursor
        pending = tx.pending(PRESENCE_TARGET, 10)
    assert cursor.position == 2
    assert pending == (opened, corrupt)

    with pytest.raises(DatabaseError, match="^database_corrupt$"):
        repository.find(session_id="session", now=10)
    with pytest.raises(DatabaseError, match="^database_corrupt$"):
        if operation == "check_out":
            repository.check_out(
                "agent", "session", observation, expected=1, message_id="corrupt"
            )
        else:
            repository.heartbeat(
                "agent",
                "session",
                observation,
                expected=1,
                message_id="corrupt",
                fresh_until=30 if due_at is None else due_at,
            )
    with pytest.raises(DatabaseError, match="^database_corrupt$"):
        repository.heartbeat(
            "agent",
            "session",
            replace(OBSERVATION, task_id=None),
            expected=2,
            message_id="next",
            fresh_until=30,
        )

    with workplace_state(repository.database, repository.source, schemas=SCHEMAS) as tx:
        assert tx.read(key) == corrupt.state
        assert tx.prior("corrupt") == corrupt
        assert tx.prior("next") is None
        assert tx.snapshot().cursor == cursor
        assert tx.pending(PRESENCE_TARGET, 10) == pending


@pytest.mark.parametrize("after_exit", [False, True], ids=["first", "after-exit"])
def test_rejects_stored_heartbeat_without_open_generation(
    repository: PresenceRepository, after_exit: bool
) -> None:
    """Reject a well-formed heartbeat with no open predecessor."""
    observation = replace(OBSERVATION, task_id=None)
    expected = 0
    if after_exit:
        repository.check_in(
            "agent",
            "session",
            OBSERVATION,
            expected=0,
            message_id="entry",
            fresh_until=30,
        )
        exited = repository.check_out(
            "agent", "session", observation, expected=1, message_id="exit"
        )
        expected = exited.state.revision

    value = json.dumps(
        {
            "operation": "heartbeat",
            "observation": asdict(observation),
            "task_id": OBSERVATION.task_id if after_exit else None,
        }
    )
    with workplace_state(
        repository.database, repository.source, write=True, schemas=SCHEMAS
    ) as tx:
        tx.apply(
            Change(
                tx.source,
                Key("presence", ("agent", "session")),
                expected,
                "corrupt-heartbeat",
                value,
                30,
                PRESENCE_TARGET,
            )
        )

    with pytest.raises(DatabaseError, match="^database_corrupt$"):
        repository.find(agent_id="agent", session_id="session", now=10)


def test_index_failure_rolls_back_fact_state_and_delivery(
    repository: PresenceRepository,
) -> None:
    """Leave a failed event ID free and retry it against the real registry."""
    with workplace_state(
        repository.database, repository.source, write=True, schemas=SCHEMAS
    ) as tx:
        tx.connection.execute(
            """CREATE TRIGGER reject_presence_index
               BEFORE INSERT ON ledger_presence_sessions
               BEGIN SELECT RAISE(ABORT, 'presence index fault'); END"""
        )

    with pytest.raises((sqlite3.IntegrityError, DatabaseError)):
        repository.check_in(
            "agent",
            "session",
            OBSERVATION,
            expected=0,
            message_id="retry",
            fresh_until=30,
        )

    with workplace_state(
        repository.database, repository.source, write=True, schemas=SCHEMAS
    ) as tx:
        assert tx.read(Key("presence", ("agent", "session"))) is None
        assert tx.prior("retry") is None
        assert tx.pending(PRESENCE_TARGET, 10) == ()
        assert tx.snapshot().cursor == Cursor(tx.source, 0)
        tx.connection.execute("DROP TRIGGER reject_presence_index")
    assert repository.find(session_id="session", now=10) is None
    fact = repository.check_in(
        "agent", "session", OBSERVATION, expected=0, message_id="retry", fresh_until=30
    )
    assert fact.cursor.position == 1
    with workplace_state(repository.database, repository.source, schemas=SCHEMAS) as tx:
        assert tx.pending(PRESENCE_TARGET, 10) == (fact,)


def test_rejects_foreign_source_and_missing_projection(
    repository: PresenceRepository, tmp_path: Path
) -> None:
    """Reject the wrong owner, physical binding or required schema."""
    database, source = repository.database, repository.source
    with pytest.raises(ForeignSource):
        PresenceRepository(database, replace(source, owner="director.leases"))
    for other in (
        replace(source, database_uuid="00000000-0000-4000-8000-000000000001"),
        replace(source, generation=source.generation + 1),
    ):
        with pytest.raises((ForeignSource, DatabaseError)):
            PresenceRepository(database, other).find(session_id="session", now=10)

    without_projection = tmp_path / "without-index"
    without_projection.mkdir()
    unprepared_db, unprepared_source = prepared_workplace(
        without_projection, PRESENCE_OWNER
    )
    unprepared = PresenceRepository(unprepared_db, unprepared_source)
    with pytest.raises(DatabaseError):
        unprepared.find(session_id="session", now=10)


def test_rejects_invalid_exact_arguments(repository: PresenceRepository) -> None:
    """Reject lossy numbers and empty identifiers before any write."""
    with pytest.raises(ValueError):
        replace(OBSERVATION, generation=True)
    with pytest.raises(ValueError):
        replace(OBSERVATION, confirmed_at=False)
    with pytest.raises(ValueError):
        replace(OBSERVATION, task_id="")
    with pytest.raises(ValueError):
        repository.find(session_id="session", now=True)
    with pytest.raises(ValueError):
        repository.check_in(
            "agent",
            "session",
            OBSERVATION,
            expected=False,
            message_id="entry",
            fresh_until=30,
        )
    with pytest.raises(ValueError):
        repository.check_in(
            "agent",
            "session",
            OBSERVATION,
            expected=0,
            message_id="entry",
            fresh_until=10,
        )
    assert repository.find(session_id="session", now=10) is None


def test_parallel_sessions_and_competing_heartbeats(
    repository: PresenceRepository,
) -> None:
    """Keep both sessions and accept only one update of the same revision."""
    start = Barrier(2, timeout=10)

    def arrive(session: str) -> None:
        """Register distinct sessions of one agent at the same time."""
        start.wait()
        repository.check_in(
            "agent",
            session,
            OBSERVATION,
            expected=0,
            message_id=session,
            fresh_until=30,
        )

    def heartbeat(task: str) -> bool:
        """Race two different task signals against the first session."""
        start.wait()
        try:
            repository.heartbeat(
                "agent",
                "one",
                replace(OBSERVATION, task_id=task),
                expected=1,
                message_id=task,
                fresh_until=30,
            )
        except StaleRevision as exc:
            assert exc.actual == 2
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(arrive, ("one", "two")))
        winners = list(pool.map(heartbeat, ("left", "right")))
    assert sorted(winners) == [False, True]
    first = repository.find(session_id="one", now=10)
    second = repository.find(session_id="two", now=10)
    assert first and first.revision == 2
    assert first.observation.task_id == ("left" if winners[0] else "right")
    assert second and second.revision == 1 and second.observation == OBSERVATION
    with workplace_state(repository.database, repository.source) as tx:
        assert tx.snapshot().cursor.position == 3
        assert len(tx.pending(PRESENCE_TARGET, 4)) == 3
