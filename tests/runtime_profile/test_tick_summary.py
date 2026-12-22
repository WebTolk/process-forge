"""Exercise the prepared tick path against the real project journal and outbox."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import processforge as core
import pytest
from pf_runtime import host
from smoke_hook_outbox_delivery import configure, verify
from smoke_hook_sqlite_support import event_path
from smoke_runtime_inspector_history import make_fixture

from processforge_core.agents.hook_outbox import delivery_key
from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.database import DatabaseError, SchemaManager
from processforge_core.executions.model import ExecutionKey
from processforge_core.runtime import tick_projection
from processforge_core.runtime.inspector import InspectorObservations
from processforge_core.runtime.inspector_observations import AttemptVersion
from processforge_core.runtime.state_contracts import MessageConflict, StaleRevision
from processforge_core.runtime.tick_summary import TickPolicy, TickSummary
from processforge_core.sqlite_storage import JournalError, transaction

from .profile_ticks import EVENT, isolated_device, last_admission, tick_event

_POLICY = TickPolicy("supervisor-1", (), 10, next_pass_within_seconds=1)


@dataclass
class Project:
    """Borrow a real completed pass, its rendered bytes and enrolled project."""

    root: Path
    workplace: Path
    event: dict[str, Any]
    report: bytes

    def at(self, second: int, **changes: Any) -> dict[str, Any]:
        """Keep the original event shape while advancing the fixture clock."""
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=second)
        return {
            **self.event,
            "time": stamp.isoformat(),
            "event_id": f"pass-{second}",
            "correlation_id": f"corr-{second}",
            "data": {**self.event["data"], **changes},
        }

    def current(self) -> TickSummary:
        """Reopen through a new recorder each time, as after a restart."""
        result = ProcessEventRecorder().current_tick(self.root, self.workplace)
        assert result is not None
        return result

    def admit(
        self,
        event: dict[str, Any],
        expected: int,
        *,
        policy: TickPolicy = _POLICY,
        report: bytes | None = None,
    ) -> TickSummary | None:
        """Submit a pass through the production configuration and route readers."""
        return ProcessEventRecorder().admit_tick(
            self.root,
            event,
            report or self.report,
            policy,
            expected=expected,
            workplace_root=self.workplace,
        )

    def receipt(self, second: int, target: str) -> Path:
        """Locate the original per-route proof by its stable key."""
        key = delivery_key(f"pass-{second}", target)
        return self.root / ".pf/runtime/hooks/results" / f"{key}.json"


def prepare(root: Path) -> Project:
    """Capture the unmodified host result and provision only a disposable database."""
    fixture = make_fixture(root, 0)
    project = fixture.project
    database = event_path(project)
    cursor = last_admission(database)
    payload, status = host.tick_payload(
        fixture.workplace,
        [project],
        core,
        inspector=True,
        projection=False,
        presence=False,
        inspector_observations=InspectorObservations(),
    )
    assert status == 0
    event, _size = tick_event(database, cursor)
    data = payload["projects"][0]["inspector_result"]
    assert event["data"] == data
    report = (project / data["report"]).read_bytes()
    recorder = ProcessEventRecorder()
    with pytest.raises(JournalError, match="tick_projection_not_ready"):
        recorder.current_tick(project, fixture.workplace)
    journal = recorder.event_journal_for_project(project, fixture.workplace)
    logical = project / ".pf/runtime/events/events.sqlite3"
    with journal.connection(
        logical, writable=True, driver=journal.driver, storage_host=journal.storage_host
    ) as connection:
        with transaction(connection):
            SchemaManager._register(connection, (tick_projection.SCHEMA,))
    assert recorder.current_tick(project, fixture.workplace) is None
    return Project(project, fixture.workplace, event, report)


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Project]:
    """Isolate device configuration for the whole test."""
    with isolated_device(tmp_path):
        yield prepare(tmp_path)


@pytest.mark.parametrize("history", [True, False])
def test_partial_delivery_and_replay(project: Project, history: bool) -> None:
    """A later transition and subscription edit cannot retarget an earlier pass."""
    if not history:
        core.configuration_service(project.workplace / "configuration.yaml").update(
            {"logging.events": False}
        )
    blocked = project.root / ".pf/blocked"
    blocked.write_bytes(b"occupied")
    configure(
        project.root,
        "exact",
        "wildcard",
        overrides={
            "exact": {"event_types": [EVENT]},
            "wildcard": {"event_types": ["*"], "path": "blocked"},
        },
    )
    first = project.at(0)
    with pytest.raises(OSError):
        project.admit(first, 0)
    proof = project.receipt(0, "exact")
    written = proof.read_bytes()
    assert verify(project.root, proof, "exact")["event"] == first
    assert project.current().revision == 1
    assert not project.receipt(0, "wildcard").exists()
    with closing(sqlite3.connect(event_path(project.root))) as sql:
        assert sql.execute(
            "SELECT COUNT(*) FROM admissions WHERE event_id='pass-0'"
        ).fetchone() == (1,)
        assert sql.execute(
            "SELECT COUNT(*) FROM events WHERE event_id='pass-0'"
        ).fetchone() == (int(history),)
        assert sql.execute(
            "SELECT COUNT(*) FROM pending_dispatch WHERE event_id='pass-0'"
        ).fetchone() == (1,)

    configure(project.root, "other", overrides={"other": {"event_types": ["*"]}})
    later = project.at(1, runs=["new"])
    with pytest.raises(StaleRevision):
        project.admit(later, 0)
    current = project.admit(later, 1, report=b"next")
    assert current is not None and current.revision == 2
    blocked.unlink()
    with pytest.raises(MessageConflict):
        project.admit(project.at(0, runs=["other"]), 0)
    assert not project.receipt(0, "wildcard").exists()
    assert project.admit(first, 0) is None
    assert project.current() == current
    assert proof.read_bytes() == written and not project.receipt(0, "other").exists()
    assert (
        verify(project.root, project.receipt(0, "wildcard"), "wildcard")["event"]
        == first
    )
    assert project.admit(first, 0) is None
    with closing(sqlite3.connect(event_path(project.root))) as sql:
        assert sql.execute(
            "SELECT COUNT(*) FROM admissions WHERE event_id LIKE 'pass-%'"
        ).fetchone() == (2,)
        assert sql.execute(
            "SELECT COUNT(*) FROM events WHERE event_id LIKE 'pass-%'"
        ).fetchone() == (2 * int(history),)
        assert (
            sql.execute(
                "SELECT COUNT(*) FROM pending_dispatch WHERE event_id='pass-0'"
            ).fetchone()[0]
            == 0
        )


def test_recover_report_without_history_or_hooks(project: Project) -> None:
    """A stale but present report must be repairable without replaying an event."""
    configure(project.root)
    core.configuration_service(project.workplace / "configuration.yaml").update(
        {"logging.events": False}
    )
    path = project.root / project.event["data"]["report"]
    assert path.read_bytes() == project.report
    project.admit(project.at(0), 0)
    updated = b"operator view B"
    project.admit(project.at(1, runs=["one"]), 1, report=updated)
    # The writer stopped after the SQL commit. A still exists on disk.
    current = project.current()
    assert current.replacement_for(path) == updated
    path.write_bytes(updated)
    assert project.current().replacement_for(path) is None
    assert project.current().revision == 2
    path.write_bytes(project.report)
    project.admit(project.at(2, runs=["one"]), 2, report=updated)
    assert project.current().count == 2
    assert project.current().replacement_for(path) == updated
    path.unlink()
    assert project.current().replacement_for(path) == updated
    path.write_bytes(updated)
    project.admit(project.at(3, runs=["two"]), 3, report=updated)
    assert (
        project.current().count == 1 and project.current().replacement_for(path) is None
    )
    with closing(sqlite3.connect(event_path(project.root))) as sql:
        assert (
            sql.execute(
                "SELECT COUNT(*) FROM admissions WHERE event_id LIKE 'pass-%'"
            ).fetchone()[0]
            == 4
        )
        assert not sql.execute(
            "SELECT 1 FROM events WHERE event_id LIKE 'pass-%'"
        ).fetchone()
        assert not sql.execute(
            "SELECT 1 FROM pending_dispatch WHERE event_id LIKE 'pass-%'"
        ).fetchone()
        assert (
            sql.execute("SELECT COUNT(*) FROM inspector_tick_series").fetchone()[0] == 1
        )


def test_signals_and_rollback(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep unsolicited subscriptions live and apply the tightest agreed bound."""
    configure(
        project.root,
        "exact",
        "all",
        overrides={
            "exact": {"event_types": [EVENT]},
            "all": {"event_types": ["*"]},
        },
    )
    exact, wildcard = ProcessEventRecorder().delivery_targets(
        project.root, project.event
    )
    partial = replace(_POLICY, agreements=((wildcard, 8),))
    for step in (0, 1):
        project.admit(project.at(step), step, policy=partial)
        for target in ("exact", "all"):
            assert verify(project.root, project.receipt(step, target), target)[
                "event"
            ] == project.at(step)
    policy = replace(partial, agreements=((wildcard, 8), (exact, 3)))
    for step in (2, 3, 4, 5, 6):
        project.admit(
            project.at(step), step, policy=replace(policy, diagnostic=step == 6)
        )
        for target in ("exact", "all"):
            assert project.receipt(step, target).exists() == (step in (2, 5, 6))
    summary = project.current()
    assert (summary.first_id, summary.last_id, summary.count) == ("pass-2", "pass-6", 5)
    database = event_path(project.root)
    cursor = last_admission(database)
    save = tick_projection.save_tick
    failure = OSError("fixture after projection update")

    def interrupt(*args: Any, **kwargs: Any) -> None:
        save(*args, **kwargs)
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(tick_projection, "save_tick", interrupt)
        with pytest.raises(DatabaseError) as raised:
            project.admit(project.at(7, started=["task"]), 7, report=b"changed")
        assert raised.value.code == "database_io_failed"
        assert raised.value.__context__ is failure
    assert project.current() == summary and last_admission(database) == cursor
    assert not project.receipt(7, "exact").exists()
    with closing(sqlite3.connect(database)) as sql:
        rows = sql.execute(
            "SELECT record FROM events WHERE event_id LIKE 'pass-%' ORDER BY seq"
        )
        assert [json.loads(row[0]) for row in rows] == [
            project.at(i) for i in (0, 2, 5, 6)
        ]
        assert not sql.execute(
            "SELECT 1 FROM pending_dispatch WHERE event_id='pass-7'"
        ).fetchone()


def test_agreement_change_and_next_signal(project: Project) -> None:
    """Keep per-route changes even when the tightest deadline is unchanged."""
    configure(
        project.root,
        "exact",
        "all",
        overrides={
            "exact": {"event_types": [EVENT]},
            "all": {"event_types": ["*"]},
        },
    )
    exact, wildcard = ProcessEventRecorder().delivery_targets(
        project.root, project.event
    )
    original = replace(_POLICY, agreements=((exact, 3), (wildcard, 8)))
    changed = replace(original, agreements=((exact, 3), (wildcard, 6)))
    slow = replace(
        _POLICY, agreements=((exact, 8), (wildcard, 8)), next_pass_within_seconds=5
    )
    unknown = replace(slow, next_pass_within_seconds=None)
    samples = (
        (0, original, 1, True),
        (1, changed, 1, True),
        (2, changed, 2, False),
        (5, slow, 1, True),
        (10, slow, 2, True),
        (15, slow, 3, True),
        (20, unknown, 1, True),
        (21, unknown, 2, True),
    )
    for revision, (second, policy, count, deliver) in enumerate(samples):
        event = project.at(second)
        summary = project.admit(event, revision, policy=policy)
        assert summary is not None and summary.count == count
        for target in ("exact", "all"):
            proof = project.receipt(second, target)
            if deliver:
                assert verify(project.root, proof, target)["event"] == event
            else:
                assert not proof.exists()
    with closing(sqlite3.connect(event_path(project.root))) as sql:
        rows = sql.execute(
            "SELECT event_id FROM events WHERE event_id LIKE 'pass-%' ORDER BY seq"
        )
        assert [row[0] for row in rows] == [f"pass-{i}" for i in (0, 1, 5, 10, 15, 20)]


def test_attempts_reasons_and_transitions(project: Project) -> None:
    """Distinguish a stable hold from changing evidence, action and owner."""
    key = ExecutionKey(project.event["project"]["project_id"], "r", "a", 1)
    first = AttemptVersion(key, 1, 3, None, None, "refused")
    second = replace(first, key=replace(key, run_id="s", task_id="b"))
    versions = replace(_POLICY, attempts=(first, second))
    held = {"task_id": "a", "attempt": "1", "reason": "required_source_changed"}
    inputs = dict(
        runs=["r", "s"],
        observed=["a", "b"],
        running=["b"],
        failed=["a"],
        recovery_required=[held],
    )
    number = 0

    def observe(count: int, policy: TickPolicy = versions, /, **changes: Any) -> None:
        nonlocal number
        event = project.at(number, **{**inputs, **changes})
        summary = project.admit(event, number, policy=policy)
        assert summary is not None and summary.count == count
        number += 1

    observe(1, observed=["b"])
    observe(1)
    observe(2)
    observe(1, recovery_required=[{**held, "reason": "another"}])
    observe(1)
    observe(
        1,
        replace(
            versions, attempts=(replace(first, dependencies="new-receipt"), second)
        ),
    )
    observe(1, replace(versions, inspector="restarted"))
    observe(1, replace(versions, attempts=None))
    observe(1, replace(versions, attempts=None))
    observe(
        1,
        replace(
            versions, attempts=(replace(first, key=replace(key, attempt=2)), second)
        ),
    )
    for action in ("started", "collected"):
        for _ in range(2):
            observe(1, failed=[], recovery_required=[], **{action: ["a"]})
    observe(1, failed=[], recovery_required=[], historical_observed=["a"])
    observe(2, failed=[], recovery_required=[], historical_observed=["a"])
    summary = project.current()
    assert not summary.recovery and summary.revision == number
    with closing(sqlite3.connect(event_path(project.root))) as sql:
        rows = sql.execute(
            "SELECT summary FROM inspector_tick_series ORDER BY revision"
        )
        saved = [json.loads(row[0]) for row in rows]
    assert saved[1]["count"] == 2 and saved[1]["recovery"] == [
        ["a", "1", held["reason"]]
    ]
