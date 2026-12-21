"""Exercise the state contracts across transactions in the real Host registry."""

import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest

from processforge_core.database import Database, DatabaseError
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import (
    Change,
    Cursor,
    CursorExpired,
    ForeignSource,
    Key,
    Receipt,
    Source,
    StaleRevision,
)
from processforge_core.runtime.workplace_state import workplace_state

from .workplace import prepared_workplace


def _change(source: Source, message: str = "first") -> Change:
    """Build an admitted write for a new key."""
    return Change(source, Key("key", ("id",)), 0, message, "value", 12, "reader")


def test_reopen_after_receipt_and_later_update(tmp_path: Path) -> None:
    """An acknowledged ID still denotes its original fact on a new connection."""
    db, source = prepared_workplace(tmp_path, "one")
    change = _change(source)
    receipt = Receipt(source, change.message_id, change.target)
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(change)
    with workplace_state(db, source, write=True) as tx:
        assert tx.acknowledge(receipt)
        second = tx.apply(replace(change, expected=1, message_id="next", due_at=None))
    with workplace_state(db, source, write=True) as tx:
        assert tx.apply(change) == first
        assert not tx.acknowledge(receipt)
    with workplace_state(db, source) as tx:
        assert tx.read(change.key) == second.state
        assert tx.due(12, 1) == ()
        assert tx.pending("reader", 1) == (second,)
        assert tx.changes(Cursor(source, 0), 2) == (first, second)
        assert tx.connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert list(tmp_path.rglob("*.sqlite3")) == [db.target.path]


def test_owner_positions_are_independent_of_global_history(tmp_path: Path) -> None:
    """Equal IDs and positions in distinct streams share no state or receipts."""
    db, one = prepared_workplace(tmp_path, "a")
    two = replace(one, owner="a/1")
    with workplace_state(db, one, write=True) as tx:
        tx.connection.execute(
            "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,1)",
            (two.owner,),
        )
        first = tx.apply(_change(one))
        History.insert(tx.connection, "ledger", "", {}, item_id="first")
    with workplace_state(db, two, write=True) as tx:
        assert tx.prior("first") is None
        other = tx.apply(replace(_change(two), value="other"))
        assert other.cursor.position == 1
        assert tx.acknowledge(Receipt(two, "first", "reader"))
    with workplace_state(db, one) as tx:
        assert tx.pending("reader", 1) == (first,)
        assert tx.snapshot().states == (first.state,)
        assert tx.changes(Cursor(one, 0), 9) == (first,)


def test_literal_keys_match_python_tuple_order(tmp_path: Path) -> None:
    """Keep punctuation, tuple prefixes, Unicode and embedded NULs distinct."""
    db, source = prepared_workplace(tmp_path, "owner")
    keys = [
        Key("a", ("a/b",)),
        Key("a", ("a", "b")),
        Key("a", ("a",)),
        Key("a", ("a\x00",)),
        Key("a", ("a!",)),
        Key("a", ("Я",)),
        Key("a", ("я",)),
        Key("a/", ("a",)),
        Key("b", ("x", "y")),
    ]
    with workplace_state(db, source, write=True) as tx:
        for i, key in enumerate(reversed(keys)):
            tx.apply(replace(_change(source, str(i)), key=key))
    with workplace_state(db, source) as tx:
        expected = sorted(keys, key=lambda k: (k.kind, k.parts))
        states = tx.snapshot().states
        assert [s.key for s in states] == expected
        assert tx.due(12, 100) == states
        assert tuple(tx.read(k) for k in expected) == states


@pytest.mark.parametrize("write", [True, False])
def test_existing_history_is_never_upgraded(tmp_path: Path, write: bool) -> None:
    """Require explicit schema preparation, including on the write path."""
    HostRegistry(tmp_path).initialize_new_workplace()
    history = History(tmp_path, "workplace")
    with history.write_connection() as con:
        versions = con.execute("SELECT * FROM pf_schema_versions").fetchall()
    db = history.database()
    assert db is not None
    store_id = db.target.identity.store_id
    assert store_id is not None
    source = Source("owner", str(UUID(store_id)), 1)
    with pytest.raises(DatabaseError, match="database_schema_unsupported"):
        with workplace_state(db, source, write=write):
            pytest.fail("unprepared store")
    with history.connection() as check:
        assert check is not None
        assert check.execute("SELECT * FROM pf_schema_versions").fetchall() == versions
        assert (
            check.execute("PRAGMA table_info(runtime_state_current)").fetchall() == []
        )


def test_binding_checks_do_not_follow_a_replacement(tmp_path: Path) -> None:
    """Refuse wildcard, foreign, stale and reselected identities."""
    db, source = prepared_workplace(tmp_path, "owner")
    for foreign in (
        replace(source, owner="other"),
        replace(source, generation=2),
        replace(source, database_uuid=str(uuid4())),
    ):
        with pytest.raises(ForeignSource):
            with workplace_state(db, foreign, write=True):
                pytest.fail("foreign source")
    identity = db.target.identity
    for invalid in (
        replace(identity, store_id=None),
        replace(identity, scope="project"),
        replace(identity, owner_id=str(tmp_path.parent)),
    ):
        other = Database(db.driver, replace(db.target, identity=invalid))
        with pytest.raises(ForeignSource):
            with workplace_state(other, source):
                pytest.fail("foreign target")
    with workplace_state(db, source, write=True) as tx:
        tx.connection.execute("UPDATE runtime_state_sources SET generation=2")
    with pytest.raises(ForeignSource):
        with workplace_state(db, source):
            pytest.fail("superseded generation")
    with workplace_state(db, replace(source, generation=2)) as tx:
        assert tx.snapshot().states == ()


@pytest.mark.parametrize(
    "failure",
    [
        "UPDATE host_control SET published=0",
        "UPDATE history_control SET state='importing'",
        "UPDATE pf_schema_versions SET version=2 WHERE namespace='runtime_state'",
        "UPDATE pf_store_meta SET store_id='11111111111111111111111111111111'",
    ],
)
def test_incomplete_or_foreign_registry(tmp_path: Path, failure: str) -> None:
    """Verify publication, history, schema and physical binding inside SQL."""
    db, source = prepared_workplace(tmp_path, "owner")
    with workplace_state(db, source, write=True) as tx:
        tx.connection.execute(failure)
    with pytest.raises((MaintenanceError, DatabaseError)):
        with workplace_state(db, source, write=True):
            pytest.fail("incomplete or foreign database")


def test_missing_store_and_read_only_access(tmp_path: Path) -> None:
    """Never recreate a missing registry or promote a reader to a writer."""
    db, source = prepared_workplace(tmp_path, "owner")
    with pytest.raises(DatabaseError):
        with workplace_state(db, source) as tx:
            tx.apply(_change(source))
    with workplace_state(db, source) as tx:
        assert tx.snapshot().cursor.position == 0
    db.target.path.unlink()
    with pytest.raises(DatabaseError, match="database_missing"):
        with workplace_state(db, source, write=True):
            pytest.fail("missing registry")
    assert not db.target.path.exists()


def test_delivery_failure_rolls_back_fact_and_state(tmp_path: Path) -> None:
    """Interrupt after the current pointer changes and retry the same ID."""
    db, source = prepared_workplace(tmp_path, "owner")
    change = _change(source)
    with pytest.raises(DatabaseError, match="database_constraint_failed"):
        with workplace_state(db, source, write=True) as tx:
            tx.connection.execute(
                "CREATE TEMP TRIGGER fail_delivery BEFORE INSERT ON runtime_state_pending "
                "BEGIN SELECT RAISE(ABORT,'stop'); END"
            )
            tx.apply(change)
    with workplace_state(db, source, write=True) as tx:
        assert tx.prior("first") is None
        assert tx.snapshot().states == ()
        assert tx.pending("reader", 1) == ()
        assert tx.apply(change).cursor.position == 1


@pytest.mark.parametrize(
    ("failure", "raised", "reason"),
    [
        (KeyboardInterrupt, KeyboardInterrupt, "stop"),
        (InterruptedError, DatabaseError, "database_io_failed"),
    ],
)
def test_acknowledgement_and_state_rollback_together(
    tmp_path: Path,
    failure: type[BaseException],
    raised: type[BaseException],
    reason: str,
) -> None:
    """Preserve cancellation and the native driver's mapping of I/O failures."""
    db, source = prepared_workplace(tmp_path, "owner")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(_change(source))
    with pytest.raises(raised, match=reason):
        with workplace_state(db, source, write=True) as tx:
            assert tx.acknowledge(Receipt(source, "first", "reader"))
            tx.apply(replace(_change(source, "second"), expected=1))
            raise failure("stop")
    with workplace_state(db, source) as tx:
        assert tx.pending("reader", 3) == (first,)
        assert tx.snapshot().cursor == first.cursor
        assert tx.read(first.state.key) == first.state


def test_lost_position_and_gap_require_a_snapshot(tmp_path: Path) -> None:
    """Reject both the missing cursor itself and pages that cross a hole."""
    db, source = prepared_workplace(tmp_path, "owner")
    with workplace_state(db, source, write=True) as tx:
        for i in range(3):
            tx.apply(replace(_change(source, str(i)), expected=i))
        assert tx.acknowledge(Receipt(source, "1", "reader"))
        tx.connection.execute("DELETE FROM runtime_state_revisions WHERE revision=2")
        tx.connection.execute(
            "DELETE FROM history_records WHERE kind='runtime_state' AND position=2"
        )
    with workplace_state(db, source) as tx:
        for after in (0, 1, 2):
            with pytest.raises(CursorExpired):
                tx.changes(Cursor(source, after), 3)
        assert tx.changes(tx.snapshot().cursor, 1) == ()


def test_concurrent_writers_only_one_revision_wins(tmp_path: Path) -> None:
    """Race separate connections with the same expectation and distinct IDs."""
    db, source = prepared_workplace(tmp_path, "owner")
    start = Barrier(2, timeout=10)

    def contender(message: str) -> bool:
        """Return whether this contender committed the revision."""
        start.wait()
        try:
            with workplace_state(db, source, write=True) as tx:
                tx.apply(_change(source, message))
        except StaleRevision as exc:
            assert exc.actual == 1
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(contender, ("left", "right"))) == [False, True]
    with workplace_state(db, source) as tx:
        assert tx.snapshot().cursor.position == 1
        assert len(tx.pending("reader", 2)) == 1


def test_consistent_snapshot_during_a_write(tmp_path: Path) -> None:
    """A concurrent uncommitted fact cannot advance the reader's boundary."""
    db, source = prepared_workplace(tmp_path, "owner")
    written = Event()

    def insert() -> None:
        """Hold the write until the read transaction releases its snapshot."""
        with workplace_state(db, source, write=True) as tx:
            tx.apply(_change(source))
            written.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with workplace_state(db, source) as tx:
            before = tx.snapshot()
            writer = pool.submit(insert)
            assert written.wait(timeout=10)
            assert tx.snapshot() == before
            assert tx.pending("reader", 1) == ()
        writer.result(timeout=10)
    with workplace_state(db, source) as tx:
        assert tx.snapshot().cursor.position == 1
        assert len(tx.changes(before.cursor, 1)) == 1


def test_foreign_pointer_and_lost_tail_fail_closed(tmp_path: Path) -> None:
    """A broken index must never supply another stream's payload or reuse a slot."""
    db, source = prepared_workplace(tmp_path, "one")
    with workplace_state(db, source, write=True) as tx:
        tx.apply(_change(source))
        seq = History.insert(tx.connection, "ledger", "", {"test": 1})
        tx.connection.execute("UPDATE runtime_state_current SET seq=?", (seq,))
        tx.connection.execute("UPDATE runtime_state_sources SET position=0")
    with workplace_state(db, source) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.read(_change(source).key)
    with pytest.raises(DatabaseError, match="database_corrupt"):
        with workplace_state(db, source, write=True) as tx:
            tx.apply(replace(_change(source, "second"), key=Key("key", ("new",))))
    with workplace_state(db, source) as tx:
        assert tx.prior("second") is None


def test_consistency_of_indexed_deadline_and_delivery(tmp_path: Path) -> None:
    """Never use another key's deadline or deliver a message to another target."""
    db, source = prepared_workplace(tmp_path, "one")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(_change(source))
        tx.connection.execute("UPDATE runtime_state_current SET due_at=11")
        tx.connection.execute("UPDATE runtime_state_pending SET target='wrong'")
    with workplace_state(db, source) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.read(first.state.key)
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.due(11, 1)
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.pending("wrong", 1)


@pytest.mark.parametrize("broken_json", [True, False])
def test_malformed_history_record(tmp_path: Path, broken_json: bool) -> None:
    """Reject invalid JSON and strings that tuple() would split into key parts."""
    db, source = prepared_workplace(tmp_path, "one")
    change = replace(_change(source), key=Key("key", ("i", "d")))
    with workplace_state(db, source, write=True) as tx:
        tx.apply(change)
        row = tx.connection.execute(
            "SELECT record FROM history_records WHERE kind='runtime_state'"
        ).fetchone()
        record = json.loads(row[0])
        record["parts"] = "id"
        tx.connection.execute(
            "UPDATE history_records SET record=? WHERE kind='runtime_state'",
            ("{" if broken_json else json.dumps(record),),
        )
    with workplace_state(db, source) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.read(change.key)
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.prior(change.message_id)


def test_predecessor_is_local_to_the_historical_key(tmp_path: Path) -> None:
    """Ignore interleaved facts and reject a missing or misdirected predecessor."""
    db, source = prepared_workplace(tmp_path, "one")
    change = _change(source)
    other = replace(change, key=Key("key", ("another",)), message_id="other")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(change)
        tx.apply(other)
        second = tx.apply(replace(change, expected=1, message_id="second"))
        third = tx.apply(replace(change, expected=2, message_id="third"))
        assert tx.previous(first.state) is None
        assert tx.previous(second.state) == first.state
        assert tx.previous(third.state) == second.state
        tx.connection.execute(
            "UPDATE runtime_state_revisions SET seq="
            "(SELECT seq FROM history_records WHERE item_id='other') WHERE revision=1"
        )
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.previous(second.state)
        tx.connection.execute("DELETE FROM runtime_state_revisions WHERE revision=1")
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.previous(second.state)


def test_same_deadline_cannot_hide_a_rolled_back_pointer(tmp_path: Path) -> None:
    """Reject a valid older fact even when its key and due time still match."""
    db, source = prepared_workplace(tmp_path, "one")
    change = _change(source)
    with workplace_state(db, source, write=True) as tx:
        tx.apply(change)
        tx.apply(replace(change, expected=1, message_id="new", value="changed"))
        tx.connection.execute(
            "UPDATE runtime_state_current SET seq="
            "(SELECT seq FROM history_records WHERE item_id='first')"
        )
    with workplace_state(db, source) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.read(change.key)
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.snapshot()
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.due(12, 1)


def test_lost_current_pointer_is_not_a_new_key(tmp_path: Path) -> None:
    """A missing projection cannot restart the revision count of an existing key."""
    db, source = prepared_workplace(tmp_path, "one")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(_change(source))
        tx.connection.execute("DELETE FROM runtime_state_current")
    with pytest.raises(DatabaseError, match="database_corrupt"):
        with workplace_state(db, source, write=True) as tx:
            tx.apply(_change(source, "again"))
    with workplace_state(db, source) as tx:
        with pytest.raises(DatabaseError, match="database_corrupt"):
            tx.snapshot()
        assert tx.changes(Cursor(source, 0), 1) == (first,)
        assert tx.pending("reader", 3) == (first,)
        assert tx.prior("again") is None


@pytest.mark.parametrize("message_id", ["first", "next"])
def test_displaced_intent_rejects_receipts(tmp_path: Path, message_id: str) -> None:
    """Reject the replay and the first confirmation of the displaced message."""
    db, source = prepared_workplace(tmp_path, "one")
    receipt = Receipt(source, "first", "reader")
    with workplace_state(db, source, write=True) as tx:
        tx.apply(_change(source))
        tx.apply(replace(_change(source, "next"), expected=1))
        assert tx.acknowledge(receipt)
        tx.connection.execute("UPDATE runtime_state_pending SET position=1")
    with pytest.raises(DatabaseError, match="database_corrupt"):
        with workplace_state(db, source, write=True) as tx:
            tx.acknowledge(Receipt(source, message_id, "reader"))
    with workplace_state(db, source) as tx:
        rows = tx.connection.execute(
            "SELECT p.position,h.item_id FROM runtime_state_pending p "
            "JOIN history_records h ON h.seq=p.seq"
        )
        assert rows.fetchall() == [(1, "next")]


def test_indexed_deadlines_revisions_and_receipts(tmp_path: Path) -> None:
    """Check the query plans for deadlines, predecessors and repeated receipts."""
    db, source = prepared_workplace(tmp_path, "one")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(_change(source))
        second = tx.apply(replace(_change(source, "next"), expected=1))
        receipt = Receipt(source, "first", "reader")
        assert tx.acknowledge(receipt)
    with workplace_state(db, source, write=True) as tx:
        statements: list[str] = []
        tx.connection.set_trace_callback(statements.append)
        assert tx.due(12, 1) == (second.state,)
        assert tx.previous(second.state) == first.state
        assert not tx.acknowledge(receipt)
        tx.connection.set_trace_callback(None)
        plan = [
            row[3]
            for sql in statements
            for row in tx.connection.execute("EXPLAIN QUERY PLAN " + sql)
        ]
        assert any("runtime_state_due" in step for step in plan)
        assert any("runtime_state_pending_seq" in step for step in plan)
        assert any("SEARCH v USING PRIMARY KEY" in step for step in plan)
        assert any("SEARCH r USING PRIMARY KEY" in step for step in plan)
        assert not any("SCAN " in step or "TEMP B-TREE" in step for step in plan)


def _exit_before_commit(root: Path, change: Change) -> None:
    """Abandon a physical rollback journal in an isolated child process."""
    db = History(root, "workplace").database()
    assert db is not None
    with workplace_state(db, change.source, write=True) as tx:
        tx.connection.execute("PRAGMA cache_size=1")
        assert tx.acknowledge(Receipt(change.source, "first", "reader"))
        assert tx.apply(change).cursor.position == 2
        os._exit(73)


def test_reopen_after_writer_dies_before_commit(tmp_path: Path) -> None:
    """Roll back every projection and accept the interrupted message exactly once."""
    db, source = prepared_workplace(tmp_path, "one")
    with workplace_state(db, source, write=True) as tx:
        first = tx.apply(_change(source))
    change = replace(_change(source, "next"), expected=1, value="x" * 65536)
    child = multiprocessing.get_context("spawn").Process(
        target=_exit_before_commit, args=(tmp_path, change)
    )
    child.start()
    try:
        child.join(timeout=60)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=10)
        child.close()
    assert Path(str(db.target.path) + "-journal").is_file()
    with workplace_state(db, source, write=True) as tx:
        assert tx.snapshot().states == (first.state,)
        assert tx.snapshot().cursor == first.cursor
        assert tx.pending("reader", 2) == (first,)
        assert tx.prior("next") is None
        second = tx.apply(change)
        assert second.cursor.position == 2
    with workplace_state(db, source) as tx:
        assert tx.previous(second.state) == first.state
        assert tx.pending("reader", 3) == (first, second)
        assert tx.prior("next") == second
        assert tx.connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not tx.connection.execute("PRAGMA foreign_key_check").fetchall()
