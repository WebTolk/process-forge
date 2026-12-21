"""Exercise scheduler rechecks against disposable Workplace registries."""

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Barrier, Event

import pytest

from processforge_core.database import Database, DatabaseError
from processforge_core.runtime import workplace_state as state
from processforge_core.runtime.due_queue import (
    _PICK,
    _WAKE,
    DUE_OWNER,
    DUE_SCHEMA,
    MAX_BATCH,
    DueQueue,
    Reservation,
)
from processforge_core.runtime.state_contracts import ForeignSource, Key

from .workplace import prepared_workplace

KEY = Key("inspect", ("run", "task"))
SCHEMAS = (DUE_SCHEMA,)
MAX_INT = 2**63 - 1


@dataclass
class Clock:
    """Supply controlled UTC seconds across connections."""

    now: int = 100

    def __call__(self) -> int:
        """Return the current test time."""
        return self.now


@pytest.fixture
def clock() -> Clock:
    """Start each example at the same instant."""
    return Clock()


@pytest.fixture
def queue(tmp_path: Path, clock: Clock) -> DueQueue:
    """Bind the scheduler with room for a real competing writer."""
    db, source = prepared_workplace(tmp_path, DUE_OWNER, *SCHEMAS)
    return DueQueue(Database(db.driver, db.target, timeout_ms=5000), source, clock)


def _take(queue: DueQueue, project: str = "a") -> Reservation:
    """Expect exactly one available recheck."""
    (ticket,) = queue.reserve({project: 1}, limit=1, ttl=10)
    return ticket


def test_free_deadline_retry_and_release(queue: DueQueue, clock: Clock) -> None:
    """Keep the closest signal and allow a new change to interrupt backoff."""
    assert queue.next_due() is None
    for due_at in (120, 110, 110, 115):
        queue.enqueue("a", KEY, due_at=due_at)
    assert queue.next_due() == 110
    assert queue.reserve({"a": 2}, limit=2, ttl=10) == ()
    clock.now = 110
    first = _take(queue)
    assert queue.retry(first, due_at=150)
    assert not queue.release(first)
    assert queue.next_due() == 150
    queue.enqueue("b", KEY)
    assert _take(queue, "b").project_id == "b"
    queue.enqueue("a", KEY, due_at=115)
    assert queue.next_due() == 115
    clock.now = 115
    second = _take(queue)
    assert queue.release(second)
    assert queue.next_due() == 115
    assert queue.acknowledge(_take(queue))
    assert queue.next_due() == 120


def test_component_boundaries_and_budgets(queue: DueQueue) -> None:
    """Keep equal deadlines and opaque identities distinct in each round."""
    first = Key("c", ("x/y", "z\0"))
    second = Key("c", ("x", "y/z\0"))
    third = Key("b/c", first.parts)
    for project, key in (("a/b", first), ("a/b", second), ("a", third), ("A", first)):
        queue.enqueue(project, key)
    batch = queue.reserve({"a/b": 2, "a": 1, "A": 0}, limit=4, ttl=10)
    assert [(r.project_id, r.key) for r in batch] == [
        ("a", third),
        ("a/b", first),
        ("a/b", second),
    ]
    assert _take(queue, "A").key == first
    assert queue.reserve({"A": 1, "a": 1, "a/b": 2}, limit=4, ttl=10) == ()


@pytest.mark.parametrize("deadline", [99, 100])
def test_one_turn_survives_restart(queue: DueQueue, deadline: int) -> None:
    """Let B run despite a continuous supply of older or equal A deadlines."""
    for i in range(4):
        queue.enqueue("a", Key("inspect", (str(i),)), due_at=deadline)
    queue.enqueue("b", KEY)
    for expected in ("a", "b", "a", "b"):
        queue = DueQueue(queue.database, queue.source, queue.clock)
        (ticket,) = queue.reserve({"b": 1, "a": 4}, limit=1, ttl=10)
        assert ticket.project_id == expected
        assert queue.acknowledge(ticket)
        queue.enqueue(expected, ticket.key, due_at=deadline if expected == "a" else 100)


def test_batch_budget_is_per_project(queue: DueQueue) -> None:
    """Stop only the exhausted project and resume after the last actual turn."""
    for project in ("a", "b", "c"):
        for i in range(3):
            queue.enqueue(project, Key("inspect", (str(i),)))
    batch = queue.reserve({"a": 2, "b": 1}, limit=5, ttl=10)
    assert [r.project_id for r in batch] == ["a", "b", "a"]
    batch = queue.reserve({"a": 1, "b": 2, "c": 2}, limit=3, ttl=10)
    assert [r.project_id for r in batch] == ["b", "c", "a"]


@pytest.mark.parametrize("action", ["acknowledge", "retry", "release"])
@pytest.mark.parametrize("due_at", [100, 125])
def test_busy_signal_wins(
    queue: DueQueue, clock: Clock, action: str, due_at: int
) -> None:
    """Never move a newer change to the prior attempt's completion or retry time."""
    queue.enqueue("a", KEY)
    first = _take(queue)
    for requested in (due_at + 1, due_at, due_at + 2):
        queue.enqueue("a", KEY, due_at=requested)
    assert queue.next_due() == first.expires_at
    assert queue.reserve({"a": 1}, limit=1, ttl=10) == ()
    if action == "retry":
        assert queue.retry(first, due_at=150)
    elif action == "release":
        assert queue.release(first)
    else:
        assert queue.acknowledge(first)
    assert not queue.acknowledge(first)
    assert queue.next_due() == due_at
    clock.now = due_at
    assert queue.acknowledge(_take(queue))
    assert queue.next_due() is None


def test_recreated_key_and_forged_responses(queue: DueQueue) -> None:
    """Reject replay even after deletion and reissue in the very same second."""
    queue.enqueue("a", KEY)
    old = _take(queue)
    assert queue.acknowledge(old)
    assert queue.next_due() is None
    queue = replace(queue)
    queue.enqueue("a", KEY)
    current = _take(queue)
    assert current.expires_at == old.expires_at
    assert current.revision > old.revision
    for wrong in (
        old,
        replace(old, revision=current.revision),
        replace(current, revision=old.revision),
        replace(current, project_id="b"),
        replace(current, key=Key("other", KEY.parts)),
        replace(current, key=Key(KEY.kind, ("other",))),
        replace(current, expires_at=current.expires_at + 1),
    ):
        assert not queue.acknowledge(wrong)
        assert not queue.retry(wrong, due_at=999)
        assert not queue.release(wrong)
    assert queue.acknowledge(current)
    with state.workplace_state(queue.database, queue.source, schemas=SCHEMAS) as tx:
        assert tx.snapshot().cursor.position == 0
        pending = tx.connection.execute("SELECT COUNT(*) FROM runtime_state_pending")
        assert pending.fetchone() == (0,)


def test_expiry_during_sql_wait(
    queue: DueQueue, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advance time only once a real competing BEGIN IMMEDIATE has started."""
    queue.enqueue("a", KEY)
    ticket = _take(queue)
    clock.now = ticket.expires_at - 1
    started = Event()
    transaction = state.transaction

    @contextmanager
    def traced(con: sqlite3.Connection) -> Iterator[None]:
        """Observe the native transaction without replacing the writer gate."""

        def observe(statement: str) -> None:
            """Notify the blocker when the writer requests the lock."""
            if statement == "BEGIN IMMEDIATE":
                started.set()

        con.set_trace_callback(observe)
        with transaction(con):
            yield

    monkeypatch.setattr(state, "transaction", traced)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with closing(sqlite3.connect(queue.database.target.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            answer = pool.submit(queue.acknowledge, ticket)
            assert started.wait(timeout=5)
            clock.now = ticket.expires_at
            blocker.rollback()
        assert not answer.result(timeout=5)
    assert not queue.retry(ticket, due_at=200)
    assert not queue.release(ticket)
    assert _take(queue).revision > ticket.revision


def test_competing_reservations(queue: DueQueue) -> None:
    """Give exactly one writer the turn and leave no transaction with the caller."""
    start = Barrier(2, timeout=5)

    def contender(worker: DueQueue) -> tuple[Reservation, ...]:
        """Race separate connections for the same key."""
        start.wait()
        return worker.reserve({"a": 1}, limit=1, ttl=10)

    queue.enqueue("a", KEY)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contender, (queue, replace(queue))))
    (winner,) = [ticket for batch in results for ticket in batch]
    assert queue.acknowledge(winner)


@pytest.mark.parametrize("pending", [None, 105, 130])
def test_recover_without_notification(
    queue: DueQueue, clock: Clock, pending: int | None
) -> None:
    """Recover a missed deadline and an expired reservation by index alone."""
    queue.enqueue("a", KEY, due_at=105)
    queue = replace(queue)
    assert queue.next_due() == 105
    clock.now = 106
    old = _take(queue)
    if pending is not None:
        queue.enqueue("a", KEY, due_at=pending)
    queue = replace(queue)
    assert queue.next_due() == 116
    clock.now = 117
    new = _take(queue)
    assert not queue.acknowledge(old)
    assert queue.acknowledge(new)
    assert queue.next_due() == (130 if pending == 130 else None)


def test_indexed_wake_and_pick(queue: DueQueue) -> None:
    """Seek the first deadline globally and per project past sleeping keys."""
    binding = (queue.source.database_uuid, queue.source.generation)
    with state.workplace_state(
        queue.database, queue.source, write=True, schemas=SCHEMAS
    ) as tx:
        con = tx.connection
        con.executemany(
            "INSERT INTO runtime_rechecks "
            "(database_uuid, generation, project_id, kind, parts, ready_at) "
            "VALUES (?, ?, 'a', 'inspect', ?, 1000)",
            ((*binding, f'["{i}"]') for i in range(256)),
        )
        for sql, params, index in (
            (_PICK, (*binding, "a", 100), "runtime_recheck_project"),
            (_WAKE, binding, "runtime_recheck_wake"),
        ):
            plan = con.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            assert any("SEARCH" in step[3] and index in step[3] for step in plan)
            assert not any("SCAN " in s[3] or "TEMP B-TREE" in s[3] for s in plan)
    assert queue.reserve({"a": 10}, limit=10, ttl=10) == ()
    assert queue.next_due() == 1000
    queue.enqueue("a", KEY)
    assert queue.next_due() == 100
    assert _take(queue).key == KEY
    assert queue.next_due() == 110


def test_cursor_failure_rolls_back_whole_batch(queue: DueQueue) -> None:
    """Abort the last write and recover both deadlines and the original turn."""
    for project in ("a", "b"):
        queue.enqueue(project, KEY)
    with state.workplace_state(
        queue.database, queue.source, write=True, schemas=SCHEMAS
    ) as tx:
        tx.connection.execute(
            "CREATE TRIGGER reject_turn AFTER INSERT ON runtime_recheck_cursor "
            "BEGIN SELECT RAISE(ABORT, 'cursor fault'); END"
        )
    with pytest.raises((DatabaseError, sqlite3.IntegrityError)):
        queue.reserve({"a": 1, "b": 1}, limit=2, ttl=10)
    with state.workplace_state(
        queue.database, queue.source, write=True, schemas=SCHEMAS
    ) as tx:
        tx.connection.execute("DROP TRIGGER reject_turn")
    batch = queue.reserve({"a": 1, "b": 1}, limit=2, ttl=10)
    assert [(r.project_id, r.revision) for r in batch] == [("a", 1), ("b", 2)]


def test_source_and_generation(queue: DueQueue) -> None:
    """Fence foreign owners, physical stores, generations and their old tickets."""
    source = queue.source
    queue.enqueue("a", KEY)
    old = _take(queue)
    for wrong in (
        replace(source, owner="ledger.presence"),
        replace(source, database_uuid="00000000-0000-4000-8000-000000000001"),
        replace(source, generation=2),
    ):
        with pytest.raises(ForeignSource):
            replace(queue, source=wrong).next_due()
        with pytest.raises(ForeignSource):
            queue.acknowledge(replace(old, source=wrong))

    with state.workplace_state(queue.database, source, write=True) as tx:
        tx.connection.execute(
            "UPDATE runtime_state_sources SET generation = 2 WHERE owner = ?",
            (DUE_OWNER,),
        )
    with pytest.raises(ForeignSource):
        queue.acknowledge(old)
    fresh = replace(queue, source=replace(source, generation=2))
    assert fresh.next_due() is None
    fresh.enqueue("a", KEY)
    current = _take(fresh)
    assert not fresh.acknowledge(replace(old, source=fresh.source))
    assert fresh.acknowledge(current)


def test_cold_and_unprepared(tmp_path: Path) -> None:
    """Reject missing schema on reads and writes without implicit installation."""
    queue = DueQueue(*prepared_workplace(tmp_path, DUE_OWNER))
    with pytest.raises(DatabaseError, match="database_schema_unsupported"):
        queue.enqueue("a", KEY)
    with pytest.raises(DatabaseError, match="database_schema_unsupported"):
        queue.next_due()


def test_numeric_boundaries(queue: DueQueue, clock: Clock) -> None:
    """Refuse lossy identities, deadlines, batch sizes and clock arithmetic."""
    with pytest.raises(ValueError):
        queue.enqueue("", KEY)
    queue.enqueue("a", KEY, due_at=-(2**63))
    for limit in (0, -1, MAX_BATCH + 1):
        with pytest.raises(ValueError):
            queue.reserve({"a": 1}, limit=limit, ttl=10)
    with pytest.raises(ValueError):
        queue.reserve({"a": 1}, limit=1, ttl=0)
    for value in (True, 2**63, -(2**63) - 1):
        with pytest.raises(ValueError):
            queue.enqueue("a", KEY, due_at=value)
        with pytest.raises(ValueError):
            queue.reserve({"a": value}, limit=1, ttl=10)
        with pytest.raises(ValueError):
            queue.reserve({"a": 1}, limit=value, ttl=10)
        with pytest.raises(ValueError):
            queue.reserve({"a": 1}, limit=1, ttl=value)
    clock.now = MAX_INT
    with pytest.raises(ValueError):
        _take(queue)
    clock.now = MAX_INT - 10
    ticket = _take(queue)
    assert ticket.expires_at == MAX_INT
    with pytest.raises(ValueError):
        queue.acknowledge(replace(ticket, revision=True))
    with pytest.raises(ValueError):
        queue.acknowledge(replace(ticket, expires_at=True))
    with pytest.raises(ValueError):
        queue.retry(ticket, due_at=True)
    clock.now = True
    with pytest.raises(ValueError):
        queue.acknowledge(ticket)
    clock.now = MAX_INT - 1
    assert queue.release(ticket)


def test_revision_exhaustion_rolls_back(queue: DueQueue) -> None:
    """Roll back earlier turns if the batch cannot fit in signed revisions."""
    queue.enqueue("a", KEY)
    assert queue.release(_take(queue))
    queue.enqueue("b", KEY)
    with state.workplace_state(
        queue.database, queue.source, write=True, schemas=SCHEMAS
    ) as tx:
        tx.connection.execute(
            "UPDATE runtime_recheck_cursor SET revision = ?", (MAX_INT - 1,)
        )
    with pytest.raises(ValueError):
        queue.reserve({"a": 1, "b": 1}, limit=2, ttl=10)
    (last,) = queue.reserve({"a": 1, "b": 1}, limit=1, ttl=10)
    assert (last.project_id, last.revision) == ("b", MAX_INT)
