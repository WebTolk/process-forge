"""Director lease behavior against an isolated Workplace registry."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Event

import pytest

from processforge_core.agents import director_leases
from processforge_core.agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    DirectorLeases,
    LeaseDenied,
    LeaseHolder,
    LeaseStatus,
    lease_key,
)
from processforge_core.database import (
    Database,
    DatabaseError,
    SchemaDefinition,
    SQLiteDriver,
)
from processforge_core.runtime.state_contracts import (
    Change,
    ForeignSource,
    Key,
    MessageConflict,
    Receipt,
    Source,
    StaleRevision,
)
from processforge_core.runtime.workplace_state import WorkplaceState, workplace_state

from .workplace import prepared_workplace

KEY = lease_key("project", "process", "run", "task", "lease")
HOLDER = LeaseHolder("agent", "session", "pinned-access")


@dataclass
class Clock:
    """Supply controlled UTC seconds to Director."""

    now: int = 100

    def __call__(self) -> int:
        """Return the current test time."""
        return self.now


@pytest.fixture
def store(tmp_path: Path) -> tuple[Database, Source]:
    """Prepare a separate Workplace for each test."""
    return prepared_workplace(tmp_path, OWNER)


@pytest.fixture
def clock() -> Clock:
    """Create a fresh clock for each test."""
    return Clock()


@pytest.fixture
def leases(store: tuple[Database, Source], clock: Clock) -> DirectorLeases:
    """Bind the Director adapter to the prepared registry."""
    database, source = store
    return DirectorLeases(database, source, clock=clock)


def test_lifecycle_and_reissuance(leases: DirectorLeases, clock: Clock) -> None:
    """Keep distinct revisions and issuance numbers across lifecycle changes."""
    assert leases.read(KEY) is None
    original = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    assert (original.issue, original.revision, original.issued_at) == (1, 1, 100)
    clock.now = 110
    renewed = leases.renew(original, message_id="renew", expires_at=140)
    assert (renewed.issue, renewed.revision, renewed.issued_at) == (1, 2, 100)
    assert renewed.expires_at == 140
    clock.now = 109
    with (
        pytest.raises(LeaseDenied),
        leases.authorized(renewed, key=KEY, holder=HOLDER),
    ):
        pytest.fail("guard admitted a time before the last renewal")
    clock.now = 110
    released = leases.release(renewed, message_id="release")
    assert released.status is LeaseStatus.RELEASED
    assert (released.issue, released.revision) == (1, 3)

    new_holder = replace(HOLDER, session_id="replacement")
    reissued = leases.grant(
        KEY, new_holder, expected_revision=3, message_id="reissue", expires_at=150
    )
    assert (reissued.issue, reissued.revision, reissued.issued_at) == (2, 4, 110)
    with pytest.raises(StaleRevision):
        leases.revoke(original, message_id="old-issuance")
    with pytest.raises(LeaseDenied):
        leases.revoke(replace(reissued, issue=original.issue), message_id="old-issue")
    with pytest.raises(LeaseDenied):
        leases.revoke(replace(reissued, holder=HOLDER), message_id="old-holder")

    revoked = leases.revoke(reissued, message_id="revoke")
    assert revoked.status is LeaseStatus.REVOKED
    assert (revoked.issue, revoked.revision) == (2, 5)
    assert leases.read(KEY) == revoked
    assert leases.due(200, 10) == ()


def test_due_orders_equal_deadlines_by_full_key(leases: DirectorLeases) -> None:
    """Honor the inclusive deadline and limit without mixing key components."""
    left = lease_key("project:x", "proc", "run", "task", "lease")
    right = lease_key("project", "x:proc", "run", "task", "lease")
    later = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="later", expires_at=130
    )
    left_lease = leases.grant(
        left, HOLDER, expected_revision=0, message_id="left", expires_at=120
    )
    right_lease = leases.grant(
        right, HOLDER, expected_revision=0, message_id="right", expires_at=120
    )

    assert leases.read(left) == left_lease
    assert leases.read(right) == right_lease
    assert leases.due(119, 10) == ()
    assert leases.due(120, 1) == (right_lease,)
    assert leases.due(130, 10) == (right_lease, left_lease, later)


def test_old_expiry_observation_cannot_replace_renewal(
    leases: DirectorLeases, clock: Clock
) -> None:
    """Recheck the observed revision and the current deadline at commit."""
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    clock.now = 119
    (observed,) = leases.due(120, 1)
    assert observed == granted
    renewed = leases.renew(granted, message_id="renew", expires_at=140)

    clock.now = 120
    with pytest.raises(StaleRevision):
        leases.expire(observed, message_id="expire")
    with pytest.raises(LeaseDenied):
        leases.expire(renewed, message_id="expire")
    assert leases.read(KEY) == renewed
    assert leases.due(120, 10) == ()

    clock.now = 140
    (observed,) = leases.due(clock.now, 1)
    expired = leases.expire(observed, message_id="expire")
    assert expired.status is LeaseStatus.EXPIRED
    assert (expired.issue, expired.revision) == (1, 3)
    assert leases.due(140, 10) == ()


def test_authority_requires_current_term_scope_and_holder(
    leases: DirectorLeases, clock: Clock
) -> None:
    """Reject future, expired, foreign, or revoked authority at the operation."""
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    with leases.authorized(granted, key=KEY, holder=HOLDER) as connection:
        assert connection.in_transaction

    wrong_key = lease_key("other", "process", "run", "task", "lease")
    with (
        pytest.raises(LeaseDenied),
        leases.authorized(granted, key=wrong_key, holder=HOLDER),
    ):
        pytest.fail("guard admitted a different scope")
    for holder in (
        replace(HOLDER, agent_id="other"),
        replace(HOLDER, session_id="other"),
        replace(HOLDER, access_id="other"),
    ):
        with (
            pytest.raises(LeaseDenied),
            leases.authorized(granted, key=KEY, holder=holder),
        ):
            pytest.fail("guard admitted an unrelated holder binding")

    for now in (99, 120):
        clock.now = now
        with (
            pytest.raises(LeaseDenied),
            leases.authorized(granted, key=KEY, holder=HOLDER),
        ):
            pytest.fail("guard admitted a time outside the term")

    clock.now = 120
    with pytest.raises(LeaseDenied):
        leases.renew(granted, message_id="late-renewal", expires_at=140)
    clock.now = 121
    revoked = leases.revoke(granted, message_id="revoke")
    with pytest.raises(LeaseDenied), leases.authorized(revoked, key=KEY, holder=HOLDER):
        pytest.fail("guard admitted a revoked issuance")


def test_guard_samples_time_after_entering_write_transaction(
    leases: DirectorLeases, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deny a lease that expires while waiting to enter the write transaction."""
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    clock.now = 119

    @contextmanager
    def open_at_deadline(
        database: Database, source: Source, *, write: bool = False
    ) -> Iterator[WorkplaceState]:
        """Advance the clock once the real transaction has been acquired."""
        with workplace_state(database, source, write=write) as tx:
            assert write and tx.connection.in_transaction
            clock.now = 120
            yield tx

    monkeypatch.setattr(director_leases, "workplace_state", open_at_deadline)
    with pytest.raises(LeaseDenied), leases.authorized(granted, key=KEY, holder=HOLDER):
        pytest.fail("guard reused a time read before the transaction")


def test_retry_returns_original_after_receipt_and_reissue(
    leases: DirectorLeases, store: tuple[Database, Source], clock: Clock
) -> None:
    """Recover the original result across time changes and detect changed input."""
    database, source = store
    original = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    clock.now = 110
    renewed = leases.renew(original, message_id="renew", expires_at=140)
    revoked = leases.revoke(renewed, message_id="revoke")
    current = leases.grant(
        KEY,
        HOLDER,
        expected_revision=revoked.revision,
        message_id="new",
        expires_at=150,
    )
    with workplace_state(database, source, write=True) as tx:
        assert tx.acknowledge(Receipt(source, "grant", DELIVERY_TARGET))
        assert tx.acknowledge(Receipt(source, "renew", DELIVERY_TARGET))
        before = tx.snapshot()
        pending = tx.pending(DELIVERY_TARGET, 10)
        assert tuple(fact.change.message_id for fact in pending) == ("revoke", "new")

    clock.now = 200
    replayed = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    assert replayed == original
    assert leases.renew(original, message_id="renew", expires_at=140) == renewed
    with pytest.raises(MessageConflict):
        leases.renew(original, message_id="renew", expires_at=141)
    with pytest.raises(MessageConflict):
        leases.renew(replace(original, issue=2), message_id="renew", expires_at=140)
    with pytest.raises(MessageConflict):
        leases.renew(
            replace(original, holder=replace(HOLDER, access_id="other")),
            message_id="renew",
            expires_at=140,
        )
    with pytest.raises(MessageConflict):
        leases.renew(replace(original, revision=2), message_id="renew", expires_at=140)
    with pytest.raises(MessageConflict):
        leases.renew(
            replace(original, key=lease_key("p", "process", "run", "task", "lease")),
            message_id="renew",
            expires_at=140,
        )
    with pytest.raises(MessageConflict):
        leases.release(original, message_id="renew")
    with (
        pytest.raises(StaleRevision),
        leases.authorized(renewed, key=KEY, holder=HOLDER),
    ):
        pytest.fail("historical retry authorized new work")
    assert leases.read(KEY) == current
    with workplace_state(database, source) as tx:
        assert tx.snapshot() == before
        assert tx.pending(DELIVERY_TARGET, 10) == pending


def test_rejected_new_mutations_leave_state_and_message_id_unchanged(
    leases: DirectorLeases, store: tuple[Database, Source], clock: Clock
) -> None:
    """Preserve the current state, cursor and pending facts on rejection."""
    database, source = store
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    clock.now = 101
    with workplace_state(database, source) as tx:
        before = tx.snapshot()
        pending = tx.pending(DELIVERY_TARGET, 10)

    with pytest.raises(LeaseDenied):
        leases.renew(granted, message_id="retry", expires_at=120)
    with pytest.raises(LeaseDenied):
        leases.grant(
            KEY, HOLDER, expected_revision=1, message_id="retry", expires_at=140
        )
    with pytest.raises(ValueError):
        leases.grant(
            KEY, HOLDER, expected_revision=True, message_id="retry", expires_at=140
        )
    with pytest.raises(ValueError):
        leases.renew(granted, message_id="retry", expires_at=True)
    with pytest.raises(ValueError):
        leases.due(120, True)
    with pytest.raises(ValueError):
        leases.read(Key("lease", ("project", "lease")))
    with pytest.raises(ForeignSource):
        leases.expire(
            replace(granted, source=replace(source, generation=source.generation + 1)),
            message_id="retry",
        )
    with pytest.raises(ForeignSource):
        DirectorLeases(database, replace(source, owner="ledger.presence"), clock=clock)
    with workplace_state(database, source) as tx:
        assert tx.snapshot() == before
        assert tx.pending(DELIVERY_TARGET, 10) == pending
        assert tx.prior("retry") is None

    assert leases.renew(granted, message_id="retry", expires_at=140).revision == 2


@pytest.mark.parametrize(
    ("overrides", "due_at", "reason"),
    [
        pytest.param({"issue": True}, 140, "issuance or revision", id="boolean-issue"),
        pytest.param({"issue": 1.0}, 140, "issuance or revision", id="float-issue"),
        pytest.param({"issue": 0}, 140, "issuance or revision", id="zero-issue"),
        pytest.param({"issue": 3}, 140, "issuance or revision", id="issue-vs-rev"),
        pytest.param({"issued_at": 100.5}, 140, "lease data", id="issued"),
        pytest.param({"expires_at": 140.5}, 140, "lease data", id="expires"),
        pytest.param({"updated_at": 110.5}, 140, "lease data", id="updated"),
        pytest.param(
            {"issued_at": -(2**63) - 1},
            140,
            "lease data",
            id="out-of-range-time",
        ),
        pytest.param(
            {"operation": "unknown"}, 140, "operation and status", id="unknown-op"
        ),
        pytest.param(
            {"operation": "revoke"}, 140, "operation and status", id="wrong-status"
        ),
        pytest.param({"status": "unknown"}, 140, "lease data", id="unknown-status"),
        pytest.param(
            {"updated_at": 99}, 140, "times are out of order", id="update-before-issue"
        ),
        pytest.param(
            {"issued_at": 140, "updated_at": 140},
            140,
            "times are out of order",
            id="expires-at-issue",
        ),
        pytest.param({"operation": "grant"}, 140, "operation time", id="late-grant"),
        pytest.param({"updated_at": 140}, 140, "operation time", id="late-renewal"),
        pytest.param(
            {"updated_at": 120},
            140,
            "outside its valid term",
            id="renewal-at-previous-deadline",
        ),
        pytest.param(
            {"expires_at": 120}, 120, "renewal must extend", id="unchanged-term"
        ),
        pytest.param(
            {"holder": asdict(replace(HOLDER, session_id="replacement"))},
            140,
            "expected issuance and holder",
            id="renewal-changes-holder",
        ),
        pytest.param(
            {"issue": 2}, 140, "expected issuance and holder", id="changed-issue"
        ),
        pytest.param(
            {"issued_at": 101}, 140, "does not match its transition", id="changed-start"
        ),
        pytest.param(
            {"operation": "grant", "issued_at": 110},
            140,
            "close the current issuance",
            id="regrant-while-active",
        ),
        pytest.param(
            {"operation": "release", "status": "released", "updated_at": 140},
            None,
            "operation time",
            id="late-release",
        ),
        pytest.param(
            {"operation": "expire", "status": "expired"},
            None,
            "operation time",
            id="early-expiry",
        ),
        pytest.param({}, 120, "index and expiry", id="early-index-deadline"),
        pytest.param({}, None, "index and expiry", id="missing-index-deadline"),
        pytest.param(
            {"operation": "revoke", "status": "revoked"},
            140,
            "index and expiry",
            id="terminal-index-deadline",
        ),
    ],
)
def test_corrupt_state_denies_authority_and_mutation(
    leases: DirectorLeases,
    store: tuple[Database, Source],
    clock: Clock,
    overrides: dict[str, object],
    due_at: int | None,
    reason: str,
) -> None:
    """Reject inconsistent stored leases without changing the state or delivery."""
    database, source = store
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    expected = replace(granted, revision=2, expires_at=140, updated_at=110)
    data: dict[str, object] = {
        "operation": "renew",
        "holder": asdict(HOLDER),
        "issue": expected.issue,
        "status": LeaseStatus.ACTIVE,
        "issued_at": expected.issued_at,
        "expires_at": expected.expires_at,
        "updated_at": expected.updated_at,
    }
    data.update(overrides)
    with workplace_state(database, source, write=True) as tx:
        tx.apply(
            Change(
                source,
                KEY,
                granted.revision,
                "renew",
                json.dumps(data),
                due_at,
                DELIVERY_TARGET,
            )
        )
        before = tx.snapshot()
        pending = tx.pending(DELIVERY_TARGET, 10)

    clock.now = 120
    with (
        pytest.raises(LeaseDenied, match=reason),
        leases.authorized(expected, key=KEY, holder=HOLDER),
    ):
        pytest.fail("guard admitted a corrupt lease")
    with pytest.raises(LeaseDenied, match=reason):
        leases.read(KEY)
    if due_at is not None:
        with pytest.raises(LeaseDenied, match=reason):
            leases.due(due_at, 10)
    with pytest.raises(LeaseDenied, match=reason):
        leases.renew(granted, message_id="renew", expires_at=140)
    with pytest.raises(LeaseDenied, match=reason):
        leases.revoke(expected, message_id="revoke")

    with workplace_state(database, source) as tx:
        assert tx.snapshot() == before
        assert tx.pending(DELIVERY_TARGET, 10) == pending
        assert tx.prior("revoke") is None


def test_older_current_pointer_denies_original_holder(
    leases: DirectorLeases, store: tuple[Database, Source], clock: Clock
) -> None:
    """Reject an older issuance projected as current with the same deadline."""
    database, source = store
    original = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    clock.now = 110
    revoked = leases.revoke(original, message_id="revoke")
    replacement = leases.grant(
        KEY,
        replace(HOLDER, session_id="replacement"),
        expected_revision=revoked.revision,
        message_id="reissue",
        expires_at=original.expires_at,
    )
    assert leases.read(KEY) == replacement

    with workplace_state(database, source, write=True) as tx:
        with closing(
            tx.connection.execute(
                "UPDATE runtime_state_current SET seq=("
                "SELECT seq FROM history_records WHERE kind=? "
                "AND stream=runtime_state_current.stream AND item_id=?)",
                ("runtime_state", "grant"),
            )
        ) as cursor:
            assert cursor.rowcount == 1

    with (
        pytest.raises(DatabaseError, match="database_corrupt"),
        leases.authorized(original, key=KEY, holder=HOLDER),
    ):
        pytest.fail("guard admitted a superseded holder")


def test_guarded_sql_commits_and_rolls_back(tmp_path: Path, clock: Clock) -> None:
    """Keep the caller's short SQL effect in the same commit or rollback."""
    statements = ("CREATE TABLE lease_effect (id TEXT PRIMARY KEY)",)
    namespace = "director_lease_test"
    definition = {"namespace": namespace, "version": 1, "statements": statements}
    checksum = hashlib.sha256(
        json.dumps(definition, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    schema = SchemaDefinition(namespace, 1, statements, "sha256:" + checksum)
    database, source = prepared_workplace(tmp_path, OWNER, schema)
    leases = DirectorLeases(database, source, clock=clock)
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    insert = "INSERT INTO lease_effect (id) VALUES (?)"

    with leases.authorized(granted, key=KEY, holder=HOLDER) as connection:
        connection.execute(insert, ("accepted",)).close()

    with (
        pytest.raises(RuntimeError, match="abort protected write"),
        leases.authorized(granted, key=KEY, holder=HOLDER) as connection,
    ):
        connection.execute(insert, ("aborted",)).close()
        raise RuntimeError("abort protected write")

    with workplace_state(database, source) as tx:
        cursor = tx.connection.execute("SELECT id FROM lease_effect")
        try:
            assert [row[0] for row in cursor] == ["accepted"]
        finally:
            cursor.close()


def test_real_writer_wait_crosses_the_deadline(
    store: tuple[Database, Source], leases: DirectorLeases, clock: Clock
) -> None:
    """Refuse the protected operation after a real SQLite writer releases its lock."""
    database, source = store
    granted = leases.grant(
        KEY, HOLDER, expected_revision=0, message_id="grant", expires_at=120
    )
    started = Event()

    class TracedDriver(SQLiteDriver):
        """Signal when SQLite starts the contender's write transaction."""

        def _connect(
            self,
            database: str | Path,
            *,
            timeout: float = 5.0,
            isolation_level: str | None = "",
            uri: bool = False,
        ) -> sqlite3.Connection:
            """Observe native BEGIN without changing the locking protocol."""
            connection = super()._connect(
                database, timeout=timeout, isolation_level=isolation_level, uri=uri
            )

            def observe(statement: str) -> None:
                """Tell the lock holder when the other connection requests entry."""
                if statement == "BEGIN IMMEDIATE":
                    started.set()

            connection.set_trace_callback(observe)
            return connection

    waiting = DirectorLeases(
        Database(TracedDriver(), database.target, timeout_ms=5000), source, clock=clock
    )

    def protected() -> None:
        """Attempt access using a grant that was live before the wait."""
        with waiting.authorized(granted, key=KEY, holder=HOLDER):
            pytest.fail("the lease expired while waiting for the writer")

    clock.now = 119
    with ThreadPoolExecutor(max_workers=1) as pool:
        with closing(sqlite3.connect(database.target.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            action = pool.submit(protected)
            assert started.wait(timeout=10)
            clock.now = 120
            blocker.rollback()
        with pytest.raises(LeaseDenied):
            action.result(timeout=10)
    assert leases.read(KEY) == granted
