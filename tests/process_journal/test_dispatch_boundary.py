"""Verify the journal origin of selected dispatch positions."""

from pathlib import Path

import pytest

from processforge_core import sqlite_storage
from processforge_core.process_event_journal import (
    DispatchBoundary,
    ProcessEventJournal,
)


def test_cursor_uses_reserving_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the actual page's store and sequence when the initial probe differs."""
    probe = tmp_path / "probe.sqlite3"
    selected = tmp_path / "selected.sqlite3"
    journal = ProcessEventJournal()
    events = [{"event_id": "first"}, {"event_id": "second"}]
    journal.append_many(probe, events, queue_dispatch=True)
    journal.append(selected, {"event_id": "unqueued"})
    journal.append_many(selected, events, queue_dispatch=True)
    original = journal.next_dispatch_page(probe)[0][1]
    (_, first), (_, second) = journal.next_dispatch_page(selected)
    assert first.store_id and first.store_id != original.store_id
    assert first.through == 2 and second.through == 3
    assert first.with_previous(second) == second
    assert second.with_previous(first) == second
    assert first.with_previous(original) == original

    connect = journal.connection

    def switch_on_reservation(path: Path, *, writable: bool = False, **kwargs):
        return connect(selected if writable else path, writable=writable, **kwargs)

    monkeypatch.setattr(journal, "connection", switch_on_reservation)
    assert journal.next_dispatch_page(probe, limit=1) == [("first", first)]
    assert journal.next_dispatch_batch(probe, limit=1) == ["second"]


def test_unidentified_page_cannot_be_confirmed_by_a_later_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never infer the source of a failed selection from a later empty queue."""
    path = tmp_path / "events.sqlite3"
    journal = ProcessEventJournal()
    journal.append(path, {"event_id": "pending"}, queue_dispatch=True)
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_storage, "_unbound_file_id", lambda _: None)
        [(event_id, position)] = journal.next_dispatch_page(path)
    assert position == DispatchBoundary(None, 1)
    identified = journal.next_dispatch_page(path)[0][1]
    assert identified.store_id
    assert position.with_previous(identified) == position
    assert identified.with_previous(position) == position
    journal.complete_dispatch(path, event_id)
    with pytest.raises(
        sqlite_storage.JournalError, match="journal_dispatch_identity_unknown"
    ):
        journal.dispatch_boundary(path, position)
