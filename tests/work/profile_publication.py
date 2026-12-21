"""Opt-in F04 profile of Work start publication and recovery.

PublicationCase uses test file, state and projection callbacks and a separate
real SQLite event journal. Opening a bound project_main is outside this profile.
Recovery includes find_pending. The interrupted call includes visibility probes.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from threading import Event
from time import perf_counter_ns, sleep
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from test_start_reliability import PublicationCase

from processforge_core.agents.hook_dispatch import RuntimeHookDispatcher
from processforge_core.agents.hook_policy import HookDispatchPolicy
from processforge_core.work.start_intent import (
    applied,
    applied_path,
    find_pending,
    intent_path,
    pending_reason,
    read_record,
)

_TYPES = ("run.created", "task.created", "assignment.created", "process.stage.started")


def _journal_path(case: PublicationCase) -> Path:
    return case.recorder.inputs.event_runtime_paths(case.root)[0]


@pytest.fixture
def publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PublicationCase:
    """Prepare a fresh journal and prohibit external dispatch before timing."""
    monkeypatch.setattr(HookDispatchPolicy, "selected_hooks", lambda *_: [])
    monkeypatch.setattr(
        RuntimeHookDispatcher,
        "dispatch_hooks",
        lambda *args, **kwargs: pytest.fail("unexpected hook dispatch"),
    )
    case = PublicationCase(tmp_path / "project")
    journal = case.recorder.journal
    assert journal.storage_host is None
    path = _journal_path(case)
    with journal.connection(path, writable=True) as db:
        assert path.samefile(db.execute("PRAGMA database_list").fetchone()[2])
        assert _events(db) == []
    return case


class _Sample:
    """Observe the writer yielded by the fixture journal after its open checks."""

    def __init__(self, case: PublicationCase, *, contended: bool) -> None:
        self.case = case
        self.path = _journal_path(case)
        self.connect = case.recorder.journal.connection
        self.contended = contended
        self.requested = Event()
        self.acquired = Event()
        self.db: sqlite3.Connection
        self.start = self.end = 0
        self.begin = self.trace = self.release = self.entered = 0
        self.finish = self.finished = 0
        self.completion = ""
        self.file_start = self.file_end = 0

    @contextmanager
    def _observe(
        self, path: Path, **options: Any
    ) -> Iterator[sqlite3.Connection | _Sample]:
        with self.connect(path, **options) as db:
            if path != self.path or not options.get("writable") or self.finished:
                yield db
                return
            assert not self.begin and not db.in_transaction
            self.db = db
            yield self

    @property
    def in_transaction(self) -> bool:
        """Expose the actual SQLite state to the publication owner."""
        return self.db.in_transaction

    def _trace(self, statement: str) -> None:
        if statement == "BEGIN IMMEDIATE":
            self.trace = perf_counter_ns()
            self.requested.set()

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        """Forward real SQL and timestamp successful returns on both boundaries."""
        if sql == "BEGIN IMMEDIATE":
            assert not self.begin
            self.db.set_trace_callback(self._trace)
            try:
                self.begin = perf_counter_ns()
                cursor = self.db.execute(sql, *args)
                self.entered = perf_counter_ns()
                self.acquired.set()
            finally:
                self.db.set_trace_callback(None)
            assert self.in_transaction
            return cursor
        if sql in ("COMMIT", "ROLLBACK"):
            assert self.in_transaction and not self.finish
            self.finish = perf_counter_ns()
            cursor = self.db.execute(sql, *args)
            self.finished = perf_counter_ns()
            self.completion = sql
            assert not self.in_transaction
            return cursor
        return self.db.execute(sql, *args)

    @contextmanager
    def _competition(self) -> Iterator[None]:
        ready = Event()

        def reserve() -> None:
            with closing(sqlite3.connect(self.path, isolation_level=None)) as other:
                other.execute("BEGIN IMMEDIATE")
                ready.set()
                if self.requested.wait(5):
                    # Hold the reservation briefly after SQLite reaches BEGIN.
                    assert not self.acquired.wait(0.02)
                    self.release = perf_counter_ns()
                other.rollback()

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(reserve)
            try:
                assert ready.wait(5), "competing writer did not reserve the journal"
                yield
            finally:
                writer.result(timeout=10)

    def measure(self, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Exclude setup and cleanup even when publication raises."""
        competition = self._competition() if self.contended else nullcontext()
        journal = self.case.recorder.journal
        with patch.object(journal, "connection", self._observe), competition:
            self.start = perf_counter_ns()
            try:
                return operation()
            finally:
                self.end = perf_counter_ns()

    def report(self, scenario: str, completion: str = "COMMIT") -> None:
        """Check phase ordering before emitting one row of nanosecond timings."""
        assert self.completion == completion
        assert self.start <= self.begin <= self.trace <= self.entered
        assert self.entered <= self.finish <= self.finished <= self.end
        overlap = write = None
        if self.contended:
            assert self.trace <= self.release <= self.entered
            overlap = self.release - self.trace
        if self.file_start:
            assert self.entered <= self.file_start <= self.file_end <= self.finish
            write = self.file_end - self.file_start
        row = {
            "profile": "F04",
            "scenario": scenario,
            "contended": self.contended,
            "completion": self.completion,
            "prepare_ns": self.begin - self.start,
            "begin_ns": self.entered - self.begin,
            "work_ns": self.finish - self.entered,
            "finish_ns": self.finished - self.finish,
            "tail_ns": self.end - self.finished,
            "total_ns": self.end - self.start,
            "run_write_ns": write,
            "trace_to_release_ns": overlap,
        }
        print("\n" + json.dumps(row, separators=(",", ":")))


def _events(db: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = db.execute(
        "SELECT event_id, event_type, run_id, assignment_id FROM events ORDER BY seq"
    ).fetchall()
    ids = db.execute("SELECT event_id FROM admissions ORDER BY seq")
    assert [row[0] for row in rows] == [row[0] for row in ids]
    assert all((row[2], row[3]) == ("run", "task") for row in rows)
    assert db.execute("SELECT count(*) FROM pending_dispatch").fetchone()[0] == 0
    return [(row[0], row[1]) for row in rows]


def _visible(case: PublicationCase) -> list[tuple[str, str]]:
    with case.recorder.journal.connection(_journal_path(case)) as reader:
        return _events(reader)


def _documents(case: PublicationCase) -> dict[str, Any]:
    intent = read_record(intent_path(case.run_path))
    assert yaml.safe_load(case.run_path.read_bytes()) == intent["run"] == case.run
    assert yaml.safe_load(case.assignment_path.read_bytes()) == case.assignment
    assert intent["assignment"] == case.assignment
    assert case.capsule.read_bytes() == case.capsule_text.encode()
    assert case.run_path.with_name("plan.md").is_file()
    assert case.run_path.with_name("task-index.md").is_file()
    return intent


def _published(case: PublicationCase, result: dict[str, Any]) -> list[tuple[str, str]]:
    intent = _documents(case)
    assert result["action"] == "created_new"
    assert (result["run_id"], result["assignment_id"]) == ("run", "task")
    assert result["work_state"]["blockers"] == []
    assert case.state_admission == [False]
    assert applied(intent, case.run_path)
    assert pending_reason(case.run_path, "fixture") == ""
    events = _visible(case)
    assert [kind for _, kind in events] == list(_TYPES)
    for event_id, kind in events:
        digest = hashlib.sha256((intent["checksum"] + kind).encode()).hexdigest()
        assert event_id == "evt_" + digest[:32]
    assert len({key for key, _ in events}) == 4
    return events


@pytest.mark.parametrize("scenario", ["baseline", "contended", "slow_run"])
def test_publication(publication: PublicationCase, scenario: str) -> None:
    """Compare ordinary publication, writer contention and a delayed Run write."""
    case = publication
    sample = _Sample(case, contended=scenario == "contended")
    write = case.atomic_text

    def timed_write(path: Path, content: str) -> None:
        if path != case.run_path:
            write(path, content)
            return
        assert sample.in_transaction and not sample.file_start
        sample.file_start = perf_counter_ns()
        if scenario == "slow_run":
            sleep(0.02)
        write(path, content)
        sample.file_end = perf_counter_ns()

    with patch.object(case, "atomic_text", timed_write):
        result = sample.measure(case.start)
    assert sample.file_start and sample.file_end > sample.file_start
    _published(case, result)
    sample.report(scenario)


def test_contended_recovery(publication: PublicationCase) -> None:
    """Observe two uncommitted events, roll back and replay the same intent."""
    case = publication
    failed = _Sample(case, contended=True)
    emit = case.emit
    partial: list[tuple[str, str]] = []
    original = b""
    path = intent_path(case.run_path)

    def interrupt(event_type: str, *args: Any, **kwargs: Any) -> None:
        nonlocal original
        emit(event_type, *args, **kwargs)
        if event_type == _TYPES[1]:
            assert failed.in_transaction
            partial.extend(_events(failed.db))
            assert len(partial) == 2
            assert _visible(case) == []
            original = path.read_bytes()
            raise OSError("interrupted after two events")

    with patch.object(case, "emit", interrupt):
        with pytest.raises(OSError, match="interrupted after two events"):
            failed.measure(case.start)
    assert _visible(case) == []
    assert path.read_bytes() == original
    intent = _documents(case)
    assert not case.state_admission
    assert not applied_path(case.run_path).exists()
    assert pending_reason(case.run_path, "fixture") == "work_start_publication_pending"
    assert find_pending(case.flow, intent["objective"], "fixture") == intent
    failed.report("interrupted", "ROLLBACK")

    recovery = _Sample(case, contended=True)
    result = recovery.measure(case.recover)
    assert path.read_bytes() == original
    recovered = _published(case, result)
    assert recovered[:2] == partial
    assert find_pending(case.flow, intent["objective"], "fixture") is None
    recovery.report("recovery")
