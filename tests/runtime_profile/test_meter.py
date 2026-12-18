"""Verify the runtime profile meter using real SQLite and file calls."""

from __future__ import annotations

import builtins
import io
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import NoReturn

import pytest

from .meter import measure


def _operation_functions() -> tuple[object, ...]:
    """Return the operation entry points that instrumentation temporarily wraps."""
    return sqlite3.connect, builtins.open, io.open, Path.write_text


def test_measure_counts_successful_operations(tmp_path: Path) -> None:
    """Count statements, Python opens and only the targeted report write."""
    expected = object()
    report = tmp_path / "last-tick-report.md"
    missing = tmp_path / "missing"

    def action() -> object:
        """Exercise successful and failed operations within one sample."""
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("SELECT 1").fetchone()
            connection.execute("SELECT 2").fetchone()
        with pytest.raises(sqlite3.OperationalError):
            sqlite3.connect(str(missing / "profile.sqlite"))
        report.write_text("test report", encoding="utf-8")
        with report.open(encoding="utf-8") as file:
            assert file.read() == "test report"
        with open(tmp_path / "other.md", "w", encoding="utf-8") as file:
            file.write("other")
        (tmp_path / "another.md").write_text("another", encoding="utf-8")
        with pytest.raises(FileNotFoundError):
            (missing / report.name).write_text("test report", encoding="utf-8")
        return expected

    result, metrics = measure(action, instrumented=True)

    assert result is expected
    assert metrics == {
        "wall_ns": metrics["wall_ns"],
        "thread_ns": metrics["thread_ns"],
        "sqlite_connections": 1,
        "sql_statements": 2,
        "file_opens": 4,
        "report_writes": 1,
    }
    assert metrics["wall_ns"] >= 0
    assert metrics["thread_ns"] >= 0


def test_measure_without_instrumentation() -> None:
    """Keep the original functions in place and return only the clock readings."""
    original = _operation_functions()
    expected = object()
    calls = 0

    def action() -> object:
        """Check the entry points during the call and count invocations."""
        nonlocal calls
        calls += 1
        assert _operation_functions() == original
        return expected

    result, metrics = measure(action, instrumented=False)

    assert result is expected
    assert calls == 1
    assert set(metrics) == {"wall_ns", "thread_ns"}
    assert metrics["wall_ns"] >= 0
    assert metrics["thread_ns"] >= 0


def test_measure_keeps_samples_independent() -> None:
    """Keep each sample independent when connections and wrappers escape."""

    def open_sample() -> tuple[sqlite3.Connection, Callable[..., sqlite3.Connection]]:
        """Return a live connection and a temporary wrapper saved by the action."""
        return sqlite3.connect(":memory:"), sqlite3.connect

    (connection, saved_connect), first = measure(open_sample, instrumented=True)
    with closing(connection):
        assert first["sqlite_connections"] == 1
        assert first["sql_statements"] == 0
        connection.execute("SELECT 1").fetchone()

        def action() -> None:
            """Use a reused connection, a saved wrapper and the live entry point."""
            connection.execute("SELECT 2").fetchone()
            with closing(saved_connect(":memory:")) as bypassed:
                bypassed.execute("SELECT 3").fetchone()
            with closing(sqlite3.connect(":memory:")) as fresh:
                fresh.execute("SELECT 4").fetchone()

        result, second = measure(action, instrumented=True)

        assert result is None
        assert second["sqlite_connections"] == 1
        assert second["sql_statements"] == 1
        assert first["sqlite_connections"] == 1
        assert first["sql_statements"] == 0


def test_measure_restores_entry_points_on_failure() -> None:
    """Preserve the raised exception and restore the original entry points."""
    original = _operation_functions()
    failure = RuntimeError("action failed")

    with ExitStack() as held:

        def action() -> NoReturn:
            """Leave one connection open and close another before failing."""
            held.enter_context(closing(sqlite3.connect(":memory:")))
            with closing(sqlite3.connect(":memory:")) as closed:
                closed.execute("SELECT 1").fetchone()
            raise failure

        with pytest.raises(RuntimeError) as raised:
            measure(action, instrumented=True)

    assert raised.value is failure
    assert _operation_functions() == original
