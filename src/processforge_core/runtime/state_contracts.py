"""Internal ports for already admitted Runtime state changes in one source.

Each source has its own cursor. Revisions belong to individual keys. No port
grants authority, performs delivery, or chooses a persistent store.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


def _identifier(value: str) -> None:
    """Reject missing identities without normalizing opaque components."""
    if not isinstance(value, str) or not value:
        raise ValueError("expected a nonempty identifier")


def _integer(value: int) -> None:
    """Reject lossy comparisons, in particular True equalling revision 1."""
    if type(value) is not int:
        raise ValueError("expected an integer")


@dataclass(frozen=True, slots=True)
class Source:
    """Identify a logical owner, physical database and binding generation."""

    owner: str
    database_uuid: str
    generation: int

    def __post_init__(self) -> None:
        """Require one canonical spelling of a physical identity."""
        _identifier(self.owner)
        _identifier(self.database_uuid)
        _integer(self.generation)
        if str(UUID(self.database_uuid)) != self.database_uuid or self.generation < 1:
            raise ValueError("invalid source binding")


@dataclass(frozen=True, slots=True)
class Key:
    """Keep ordered identity components distinct even if they contain separators."""

    kind: str
    parts: tuple[str, ...]

    def __post_init__(self) -> None:
        """Require a hashable key with at least one component."""
        _identifier(self.kind)
        if not isinstance(self.parts, tuple) or not self.parts:
            raise ValueError("expected a nonempty tuple of identity components")
        for part in self.parts:
            _identifier(part)


@dataclass(frozen=True, slots=True)
class Cursor:
    """Mark a position to be checked against a source's retained range on read."""

    source: Source
    position: int

    def __post_init__(self) -> None:
        """Leave range checks to the reader, including negative positions."""
        _integer(self.position)


@dataclass(frozen=True, slots=True)
class State:
    """Describe a committed revision and optional deadline in UTC epoch seconds."""

    key: Key
    revision: int
    value: str
    due_at: int | None


@dataclass(frozen=True, slots=True)
class Change:
    """Request a conditional write with one addressed mandatory message.

    Expected revision zero means the key must be absent. A message ID is
    unique across the source, including all targets and previously sent facts.
    """

    source: Source
    key: Key
    expected: int
    message_id: str
    value: str
    due_at: int | None
    target: str

    def __post_init__(self) -> None:
        """Reject ambiguous versions, payloads, deadlines and delivery identities."""
        _identifier(self.message_id)
        _identifier(self.target)
        _integer(self.expected)
        if self.expected < 0 or not isinstance(self.value, str):
            raise ValueError("invalid change")
        if self.due_at is not None:
            _integer(self.due_at)


@dataclass(frozen=True, slots=True)
class Fact:
    """Preserve the accepted request, its stream position and resulting state."""

    cursor: Cursor
    change: Change
    state: State


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Pair current states in full key order with their inclusive high-water mark."""

    cursor: Cursor
    states: tuple[State, ...]


@dataclass(frozen=True, slots=True)
class Receipt:
    """Identify the addressed message committed by the recipient."""

    source: Source
    message_id: str
    target: str

    def __post_init__(self) -> None:
        """Require both parts of the delivery identity within this source."""
        _identifier(self.message_id)
        _identifier(self.target)


class StaleRevision(Exception):
    """Reject a new message whose expected key revision no longer holds."""

    def __init__(self, key: Key, expected: int, actual: int) -> None:
        """Expose conflict details to a caller that must reread the key."""
        self.key = key
        self.expected = expected
        self.actual = actual
        super().__init__(key, expected, actual)


class CursorExpired(Exception):
    """Require a new snapshot for a foreign or unavailable cursor."""


class ForeignSource(Exception):
    """Reject a change or receipt for a different source binding."""


class MessageConflict(Exception):
    """Reject reuse of a source message ID with different request fields."""


class UnknownDelivery(Exception):
    """Reject an unknown message or a receipt for the wrong target."""


class StateReader(Protocol):
    """Read current state and follow its changes within one bound source."""

    def read(self, key: Key) -> State | None:
        """Return the last committed revision or None for an absent key."""
        ...

    def snapshot(self) -> Snapshot:
        """Read the state and cursor in a single consistent snapshot."""
        ...

    def changes(self, after: Cursor, limit: int) -> tuple[Fact, ...]:
        """Read strictly after the cursor in order or raise CursorExpired.

        Reject nonpositive limits with ValueError. Never silently skip a gap.
        """
        ...


class DueReader(Protocol):
    """Find expired deadlines without granting or extending ownership."""

    def due(self, now: int, limit: int) -> tuple[State, ...]:
        """Read deadlines through now by time then full key, without claiming.

        Reject nonpositive limits with ValueError. Recheck authority and the
        observed revision before committing any result.
        """
        ...


class StateWriter(Protocol):
    """Commit a change, mandatory fact and delivery intent as one operation."""

    def apply(self, change: Change) -> Fact:
        """Check source, message identity, then expected key revision.

        Return the original fact for exact retries, even after acknowledgement.
        Raise ForeignSource, MessageConflict or StaleRevision without mutation.
        """
        ...


class Delivery(Protocol):
    """Read and confirm a source's addressed delivery intents."""

    def pending(self, target: str, limit: int) -> tuple[Fact, ...]:
        """Read unconfirmed facts in order, rejecting nonpositive limits with ValueError."""
        ...

    def acknowledge(self, receipt: Receipt) -> bool:
        """Confirm after recipient commit and return False on an exact repeat.

        Reject ForeignSource or UnknownDelivery without changing the stream.
        """
        ...
