"""Behavior shared by Runtime state store implementations."""

from dataclasses import replace

import pytest

from processforge_core.runtime.state_contracts import (
    Change,
    Cursor,
    CursorExpired,
    Fact,
    ForeignSource,
    Key,
    MessageConflict,
    Receipt,
    Snapshot,
    Source,
    StaleRevision,
    State,
    UnknownDelivery,
)

from .conftest import SOURCE, ContractStore

LEASE = Key("lease", ("project", "primary"))
ORIGIN = Cursor(SOURCE, 0)
OTHER_OWNER = replace(SOURCE, owner="other")
OTHER_DATABASE = replace(SOURCE, database_uuid="00000000-0000-4000-8000-000000000002")
OTHER_GENERATION = replace(SOURCE, generation=2)
FOREIGN_SOURCES = (
    pytest.param(OTHER_OWNER, id="owner"),
    pytest.param(OTHER_DATABASE, id="database"),
    pytest.param(OTHER_GENERATION, id="generation"),
)


def _change(
    key: Key,
    message_id: str,
    *,
    expected: int = 0,
    value: str = "active",
    due_at: int | None = None,
    target: str = "worker",
) -> Change:
    """Build an admitted change for the fixture source."""
    return Change(SOURCE, key, expected, message_id, value, due_at, target)


ORIGINAL_CHANGE = _change(LEASE, "first", due_at=10)


def test_empty_store_starts_at_position_zero(store: ContractStore) -> None:
    """Expose absence and an empty stream at the initial cursor."""
    assert store.read(LEASE) is None
    assert store.snapshot() == Snapshot(ORIGIN, ())
    assert store.changes(ORIGIN, 1) == ()
    assert store.due(10, 1) == ()
    assert store.pending("worker", 1) == ()


def test_apply_preserves_aba_and_each_admitted_fact(store: ContractStore) -> None:
    """Advance the source position and each key's revision independently."""
    other_key = Key("lease", ("project", "secondary"))
    other = _change(other_key, "other")
    revoke = _change(LEASE, "revoke", expected=1, value="revoked")
    restore = _change(LEASE, "restore", expected=2, due_at=10)
    same_value = _change(LEASE, "same-value", expected=3, due_at=10)

    active = State(LEASE, 1, "active", 10)
    other_active = State(other_key, 1, "active", None)
    revoked = State(LEASE, 2, "revoked", None)
    restored = State(LEASE, 3, "active", 10)
    latest = State(LEASE, 4, "active", 10)
    facts = (
        Fact(Cursor(SOURCE, 1), ORIGINAL_CHANGE, active),
        Fact(Cursor(SOURCE, 2), other, other_active),
        Fact(Cursor(SOURCE, 3), revoke, revoked),
        Fact(Cursor(SOURCE, 4), restore, restored),
        Fact(Cursor(SOURCE, 5), same_value, latest),
    )

    for fact in facts:
        assert store.apply(fact.change) == fact
        assert store.read(fact.state.key) == fact.state

    assert store.read(other_key) == other_active
    assert store.snapshot() == Snapshot(Cursor(SOURCE, 5), (latest, other_active))
    assert store.changes(ORIGIN, 10) == facts
    assert store.pending("worker", 10) == facts


def test_stale_write_to_missing_key_leaves_id_available(store: ContractStore) -> None:
    """Report a missing key's actual revision as zero."""
    change = _change(LEASE, "create", expected=1)
    with pytest.raises(StaleRevision) as error:
        store.apply(change)

    assert (error.value.key, error.value.expected, error.value.actual) == (LEASE, 1, 0)
    assert store.read(LEASE) is None
    assert store.snapshot() == Snapshot(ORIGIN, ())
    assert store.changes(ORIGIN, 1) == ()
    assert store.pending("worker", 1) == ()

    retry = replace(change, expected=0)
    assert store.apply(retry) == Fact(
        Cursor(SOURCE, 1), retry, State(LEASE, 1, "active", None)
    )


@pytest.mark.parametrize(
    "conflict",
    [
        pytest.param(replace(ORIGINAL_CHANGE, key=Key("run", ("r",))), id="key"),
        pytest.param(replace(ORIGINAL_CHANGE, expected=1), id="expected"),
        pytest.param(replace(ORIGINAL_CHANGE, value="revoked"), id="value"),
        pytest.param(replace(ORIGINAL_CHANGE, due_at=None), id="due-at"),
        pytest.param(replace(ORIGINAL_CHANGE, target="observer"), id="target"),
    ],
)
def test_same_message_id_rejects_changed_payload(
    store: ContractStore, conflict: Change
) -> None:
    """Report conflicts before revision checks and preserve the original fact."""
    original = store.apply(ORIGINAL_CHANGE)

    with pytest.raises(MessageConflict):
        store.apply(conflict)

    assert store.snapshot() == Snapshot(original.cursor, (original.state,))
    assert store.changes(ORIGIN, 2) == (original,)
    assert store.pending("worker", 2) == (original,)
    assert store.pending("observer", 2) == ()
    assert store.apply(ORIGINAL_CHANGE) == original


@pytest.mark.parametrize("source", FOREIGN_SOURCES)
def test_apply_rejects_foreign_source_before_message_lookup(
    store: ContractStore, source: Source
) -> None:
    """Reject foreign sources for both known and new message IDs."""
    original = store.apply(ORIGINAL_CHANGE)
    renew = _change(LEASE, "renew", expected=1, due_at=20)

    with pytest.raises(ForeignSource):
        store.apply(replace(ORIGINAL_CHANGE, source=source))
    with pytest.raises(ForeignSource):
        store.apply(replace(renew, source=source))

    assert store.snapshot() == Snapshot(original.cursor, (original.state,))
    assert store.changes(ORIGIN, 2) == (original,)
    assert store.pending("worker", 2) == (original,)
    assert store.apply(renew) == Fact(
        Cursor(SOURCE, 2), renew, State(LEASE, 2, "active", 20)
    )


def test_snapshot_orders_keys_and_marks_the_change_feed(store: ContractStore) -> None:
    """Page through history and continue from a consistent snapshot cursor."""
    run = store.apply(_change(Key("run", ("a",)), "run"))
    second = store.apply(_change(Key("lease", ("b",)), "second"))
    child = store.apply(_change(Key("lease", ("a", "child")), "child"))
    first = store.apply(_change(Key("lease", ("a",)), "first"))

    snapshot = store.snapshot()
    assert snapshot == Snapshot(
        Cursor(SOURCE, 4), (first.state, child.state, second.state, run.state)
    )
    page = store.changes(ORIGIN, 2)
    assert page == (run, second)
    assert store.changes(page[-1].cursor, 2) == (child, first)
    assert store.changes(snapshot.cursor, 2) == ()

    renew = _change(first.state.key, "renew", expected=1, due_at=20)
    renewal = Fact(Cursor(SOURCE, 5), renew, State(first.state.key, 2, "active", 20))
    assert store.apply(renew) == renewal
    assert store.changes(snapshot.cursor, 2) == (renewal,)
    assert store.snapshot() == Snapshot(
        renewal.cursor, (renewal.state, child.state, second.state, run.state)
    )
    assert snapshot.states == (first.state, child.state, second.state, run.state)


@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param(Cursor(SOURCE, -1), id="negative"),
        pytest.param(Cursor(SOURCE, 2), id="future"),
        pytest.param(Cursor(OTHER_OWNER, 1), id="owner"),
        pytest.param(Cursor(OTHER_DATABASE, 1), id="database"),
        pytest.param(Cursor(OTHER_GENERATION, 1), id="generation"),
    ],
)
def test_invalid_cursor_requires_a_fresh_snapshot(
    store: ContractStore, cursor: Cursor
) -> None:
    """Reject an invalid boundary and resume from a valid snapshot."""
    original = store.apply(ORIGINAL_CHANGE)

    with pytest.raises(CursorExpired):
        store.changes(cursor, 1)

    snapshot = store.snapshot()
    assert snapshot == Snapshot(Cursor(SOURCE, 1), (original.state,))
    assert store.changes(ORIGIN, 1) == (original,)
    assert store.changes(snapshot.cursor, 1) == ()


def test_due_orders_eligible_states_by_time_and_full_key(store: ContractStore) -> None:
    """Read an inclusive, bounded due list without changing state."""
    store.apply(_change(Key("lease", ("future",)), "future", due_at=11))
    store.apply(_change(Key("lease", ("unscheduled",)), "unscheduled"))
    run = store.apply(_change(Key("run", ("a",)), "run", due_at=10))
    child = store.apply(_change(Key("lease", ("b", "child")), "child", due_at=10))
    parent = store.apply(_change(Key("lease", ("b",)), "parent", due_at=10))
    overdue = store.apply(_change(Key("run", ("z",)), "overdue", due_at=9))
    before = store.snapshot()

    assert store.due(8, 6) == ()
    assert store.due(10, 2) == (overdue.state, parent.state)
    assert store.due(10, 6) == (overdue.state, parent.state, child.state, run.state)
    assert store.snapshot() == before
    assert store.changes(before.cursor, 1) == ()


def test_due_check_cannot_overwrite_a_renewal(store: ContractStore) -> None:
    """Reject an expiration based on the revision observed before renewal."""
    original = store.apply(ORIGINAL_CHANGE)
    (observed,) = store.due(10, 1)
    assert observed == original.state
    renew = _change(LEASE, "renew", expected=observed.revision, due_at=20)
    renewal = Fact(Cursor(SOURCE, 2), renew, State(LEASE, 2, "active", 20))
    assert store.apply(renew) == renewal

    expire = _change(LEASE, "expire", expected=observed.revision, value="expired")
    with pytest.raises(StaleRevision) as error:
        store.apply(expire)

    assert (error.value.key, error.value.expected, error.value.actual) == (LEASE, 1, 2)
    assert store.read(LEASE) == renewal.state
    assert store.snapshot() == Snapshot(renewal.cursor, (renewal.state,))
    assert store.changes(ORIGIN, 3) == (original, renewal)
    assert store.pending("worker", 3) == (original, renewal)
    assert store.due(10, 1) == ()

    (current,) = store.due(20, 1)
    assert current == renewal.state
    retry = replace(expire, expected=current.revision)
    assert store.apply(retry) == Fact(
        Cursor(SOURCE, 3), retry, State(LEASE, 3, "expired", None)
    )
    assert store.due(20, 1) == ()


def test_replay_and_acknowledgment_preserve_history(store: ContractStore) -> None:
    """Redeliver only to the intended recipient until acknowledgment."""
    original = store.apply(ORIGINAL_CHANGE)
    other = store.apply(_change(Key("run", ("r",)), "other", target="observer"))
    current = store.apply(_change(LEASE, "renew", expected=1, due_at=20))
    before = store.snapshot()
    receipt = Receipt(SOURCE, "first", "worker")

    assert store.pending("worker", 1) == (original,)
    assert store.pending("observer", 1) == (other,)
    assert store.pending("worker", 3) == (original, current)
    assert store.apply(ORIGINAL_CHANGE) == original
    assert store.pending("worker", 3) == (original, current)

    assert store.acknowledge(receipt) is True
    assert store.pending("worker", 1) == (current,)
    assert store.acknowledge(receipt) is False
    assert store.apply(replace(ORIGINAL_CHANGE)) == original
    assert store.pending("worker", 3) == (current,)
    assert store.pending("observer", 1) == (other,)
    assert store.read(LEASE) == current.state
    assert store.snapshot() == before
    assert store.changes(ORIGIN, 4) == (original, other, current)


@pytest.mark.parametrize(
    "receipt",
    [
        pytest.param(Receipt(SOURCE, "missing", "worker"), id="unknown-message"),
        pytest.param(Receipt(SOURCE, "first", "observer"), id="wrong-target"),
    ],
)
def test_acknowledge_rejects_unknown_delivery(
    store: ContractStore, receipt: Receipt
) -> None:
    """Keep a delivery pending after an unmatched receipt."""
    original = store.apply(ORIGINAL_CHANGE)

    with pytest.raises(UnknownDelivery):
        store.acknowledge(receipt)

    assert store.pending("worker", 1) == (original,)
    assert store.snapshot() == Snapshot(original.cursor, (original.state,))
    assert store.changes(ORIGIN, 2) == (original,)
    assert store.acknowledge(Receipt(SOURCE, "first", "worker")) is True


@pytest.mark.parametrize("source", FOREIGN_SOURCES)
def test_acknowledge_rejects_foreign_source(
    store: ContractStore, source: Source
) -> None:
    """Require the delivery's exact source in a receipt."""
    original = store.apply(ORIGINAL_CHANGE)
    receipt = Receipt(source, "first", "worker")

    with pytest.raises(ForeignSource):
        store.acknowledge(receipt)

    assert store.pending("worker", 1) == (original,)
    assert store.snapshot() == Snapshot(original.cursor, (original.state,))
    assert store.changes(ORIGIN, 2) == (original,)
    assert store.acknowledge(replace(receipt, source=SOURCE)) is True


@pytest.mark.parametrize("limit", [0, -1])
def test_changes_requires_positive_limit(store: ContractStore, limit: int) -> None:
    """Reject nonpositive change page sizes, including on an empty feed."""
    with pytest.raises(ValueError):
        store.changes(ORIGIN, limit)


@pytest.mark.parametrize("limit", [0, -1])
def test_due_requires_positive_limit(store: ContractStore, limit: int) -> None:
    """Reject nonpositive due page sizes, including on an empty queue."""
    with pytest.raises(ValueError):
        store.due(10, limit)


@pytest.mark.parametrize("limit", [0, -1])
def test_pending_requires_positive_limit(store: ContractStore, limit: int) -> None:
    """Reject nonpositive delivery page sizes, including with no deliveries."""
    with pytest.raises(ValueError):
        store.pending("worker", limit)
