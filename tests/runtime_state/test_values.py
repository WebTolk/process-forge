"""Check the shared boundary values separately from the adapter examples."""

from dataclasses import replace

import pytest

from processforge_core.runtime.state_contracts import Change, Cursor, Key, Receipt

from .conftest import SOURCE, ContractStore


def test_reject_ambiguous_source() -> None:
    """Reject alternate UUID spellings, empty owners and invalid generations."""
    with pytest.raises(ValueError):
        replace(SOURCE, database_uuid=SOURCE.database_uuid.replace("-", ""))
    with pytest.raises(ValueError):
        replace(SOURCE, owner="")
    for generation in (0, -1, True):
        with pytest.raises(ValueError):
            replace(SOURCE, generation=generation)


@pytest.mark.parametrize(
    ("kind", "parts"),
    [("", ("agent",)), ("session", ()), ("session", ("agent", ""))],
)
def test_incomplete_key(kind: str, parts: tuple[str, ...]) -> None:
    """Keep an incomplete identity from selecting another state."""
    with pytest.raises(ValueError):
        Key(kind, parts)


def test_keys_preserve_opaque_components(store: ContractStore) -> None:
    """Do not join, fold case or normalize independent identity components."""
    keys = (
        Key("session", ("a/b", "c")),
        Key("session", ("a", "b/c")),
        Key("session", ("A", "b/c")),
    )
    for index, key in enumerate(keys):
        change = Change(SOURCE, key, 0, str(index), str(index), 0, "panel")
        assert store.apply(change).state.revision == 1

    assert tuple(state.key for state in store.due(0, 3)) == (keys[2], keys[1], keys[0])


def test_reject_missing_delivery_identity() -> None:
    """Require the same nonempty delivery identifiers on writes and receipts."""
    key = Key("run", ("r",))
    for message_id, target in (("", "panel"), ("m", "")):
        with pytest.raises(ValueError):
            Change(SOURCE, key, 0, message_id, "active", None, target)
        with pytest.raises(ValueError):
            Receipt(SOURCE, message_id, target)


def test_reject_ambiguous_integer_inputs() -> None:
    """Reject a boolean masquerading as a cursor, deadline or revision."""
    key = Key("run", ("r",))
    change = Change(SOURCE, key, 0, "m", "active", None, "panel")
    with pytest.raises(ValueError):
        Cursor(SOURCE, False)
    with pytest.raises(ValueError):
        replace(change, due_at=False)
    for expected in (-1, False):
        with pytest.raises(ValueError):
            replace(change, expected=expected)
