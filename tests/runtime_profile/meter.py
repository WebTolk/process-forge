"""Count selected Python operations in an isolated runtime profile."""

from __future__ import annotations

import builtins
import io
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path
from time import perf_counter_ns, thread_time_ns
from typing import IO, Any, TypeVar
from unittest.mock import patch

OpenFile = Callable[..., IO[Any]]
T = TypeVar("T")


def measure(action: Callable[[], T], *, instrumented: bool) -> tuple[T, dict[str, int]]:
    """Run one action and return its result and aggregate measurements.

    Use instrumentation in a single-threaded process without nested measurements.
    Open counts cover successful calls through builtins.open and io.open, including
    Path.open. Report counts cover successful Path.write_text calls with the
    basename last-tick-report.md. These counters track Python calls. Physical I/O can differ.

    SQL counts are SQLite trace notifications on connections created through
    sqlite3.connect during the action, including implicit statements and triggers.
    Cached or directly imported functions can bypass the patches. Wrappers saved
    by the action stop counting once it exits. Pre-existing connections are
    untouched. Use fresh SQLite connections with the trace slot reserved for the
    measurement. They are retained until cleanup, so close explicitly if the
    action must release them before it returns.
    """
    metrics: dict[str, int] = {}
    with _count_operations(metrics) if instrumented else nullcontext():
        wall_start = perf_counter_ns()
        thread_start = thread_time_ns()
        result = action()
        thread_end = thread_time_ns()
        wall_end = perf_counter_ns()

    metrics["wall_ns"] = wall_end - wall_start
    metrics["thread_ns"] = thread_end - thread_start
    return result, metrics


def _clear_trace(connection: sqlite3.Connection) -> None:
    """Detach the trace from a connection that may already be closed."""
    with suppress(sqlite3.ProgrammingError):
        connection.set_trace_callback(None)


@contextmanager
def _count_operations(metrics: dict[str, int]) -> Iterator[None]:
    """Install temporary counters and remove them when the action exits."""
    metrics.update(
        sqlite_connections=0,
        sql_statements=0,
        file_opens=0,
        report_writes=0,
    )
    counters: dict[str, int] | None = None
    traces = ExitStack()
    original_connect = sqlite3.connect
    original_write_text = Path.write_text

    def trace(_statement: str) -> None:
        """Count a trace notification without keeping its SQL."""
        if counters is not None:
            counters["sql_statements"] += 1

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        """Open an SQLite connection and observe its statements until cleanup."""
        connection = original_connect(*args, **kwargs)
        if counters is not None:
            counters["sqlite_connections"] += 1
            traces.callback(_clear_trace, connection)
            connection.set_trace_callback(trace)
        return connection

    def count_opens(open_file: OpenFile) -> OpenFile:
        """Wrap a Python open function without wrapping its file objects."""

        def counted_open(*args: Any, **kwargs: Any) -> IO[Any]:
            """Count only opens that returned successfully."""
            file = open_file(*args, **kwargs)
            if counters is not None:
                counters["file_opens"] += 1
            return file

        return counted_open

    def write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        """Count successful writes to the supervisor report basename."""
        written = original_write_text(self, *args, **kwargs)
        if counters is not None and self.name == "last-tick-report.md":
            counters["report_writes"] += 1
        return written

    with (
        patch.object(sqlite3, "connect", connect),
        patch.object(builtins, "open", count_opens(builtins.open)),
        patch.object(io, "open", count_opens(io.open)),
        patch.object(Path, "write_text", write_text),
        traces,
    ):
        counters = metrics
        try:
            yield
        finally:
            counters = None
