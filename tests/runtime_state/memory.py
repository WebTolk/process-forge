"""In-memory reference adapter for the Runtime state contracts."""

from __future__ import annotations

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


class MemoryStore:
    """Keep state, history, and delivery receipts for one source in memory."""

    def __init__(self, source: Source) -> None:
        """Bind the store to a single source."""
        self._source = source
        self._states: dict[Key, State] = {}
        self._facts: list[Fact] = []
        self._by_message: dict[str, Fact] = {}
        self._acknowledged: set[str] = set()

    def read(self, key: Key) -> State | None:
        """Return the latest state for a key, if present."""
        return self._states.get(key)

    def snapshot(self) -> Snapshot:
        """Return current states in key order with their history boundary."""
        keys = sorted(self._states, key=_key_order)
        return Snapshot(
            Cursor(self._source, len(self._facts)),
            tuple(self._states[key] for key in keys),
        )

    def changes(self, after: Cursor, limit: int) -> tuple[Fact, ...]:
        """Return the next page of history after a valid cursor."""
        _require_positive_limit(limit)
        if after.source != self._source or not 0 <= after.position <= len(self._facts):
            raise CursorExpired()
        return tuple(self._facts[after.position : after.position + limit])

    def due(self, now: int, limit: int) -> tuple[State, ...]:
        """Return current states due by now in deadline and key order."""
        _require_positive_limit(limit)
        scheduled: list[tuple[int, State]] = []
        for state in self._states.values():
            due_at = state.due_at
            if due_at is not None and due_at <= now:
                scheduled.append((due_at, state))
        scheduled.sort(key=lambda item: (item[0], _key_order(item[1].key)))
        return tuple(state for _, state in scheduled[:limit])

    def apply(self, change: Change) -> Fact:
        """Record a new change or return the fact for an exact retry."""
        self._require_source(change.source)
        previous = self._by_message.get(change.message_id)
        if previous is not None:
            if previous.change != change:
                raise MessageConflict()
            return previous

        current = self.read(change.key)
        actual = current.revision if current is not None else 0
        if change.expected != actual:
            raise StaleRevision(change.key, change.expected, actual)

        state = State(change.key, actual + 1, change.value, change.due_at)
        fact = Fact(Cursor(self._source, len(self._facts) + 1), change, state)
        self._states[change.key] = state
        self._facts.append(fact)
        self._by_message[change.message_id] = fact
        return fact

    def pending(self, target: str, limit: int) -> tuple[Fact, ...]:
        """Return unacknowledged facts for the target in history order."""
        _require_positive_limit(limit)
        pending: list[Fact] = []
        for fact in self._facts:
            change = fact.change
            if change.target != target or change.message_id in self._acknowledged:
                continue
            pending.append(fact)
            if len(pending) == limit:
                break
        return tuple(pending)

    def acknowledge(self, receipt: Receipt) -> bool:
        """Record a valid receipt and report whether it is new."""
        self._require_source(receipt.source)
        fact = self._by_message.get(receipt.message_id)
        if fact is None or fact.change.target != receipt.target:
            raise UnknownDelivery()
        if receipt.message_id in self._acknowledged:
            return False
        self._acknowledged.add(receipt.message_id)
        return True

    def _require_source(self, source: Source) -> None:
        """Reject writes and receipts from a different source."""
        if source != self._source:
            raise ForeignSource()


def _key_order(key: Key) -> tuple[str, tuple[str, ...]]:
    """Return the ordering components of a state key."""
    return key.kind, key.parts


def _require_positive_limit(limit: int) -> None:
    """Reject nonpositive limits for bounded reads."""
    if limit <= 0:
        raise ValueError("limit must be positive")
