"""Private byte streams in the owning history database."""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import sys
import tempfile
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

from ..maintenance.contracts import MaintenanceError
from ..maintenance.storage_migration import _safe
from .store import History

CHUNK = 64 * 1024


def end_offset(con: sqlite3.Connection, stream: str) -> int:
    """Read the next byte offset for the selected output stream."""
    row = con.execute(
        "SELECT offset+length(data) FROM history_output WHERE stream=? ORDER BY offset DESC LIMIT 1",
        (stream,),
    ).fetchone()
    return row[0] if row else 0


def append_bytes(con: sqlite3.Connection, stream: str, offset: int, data: bytes) -> int:
    """Append output bytes in bounded chunks at the recorded offset."""
    for start in range(0, len(data), CHUNK):
        con.execute(
            "INSERT INTO history_output VALUES(?,?,?)",
            (stream, offset + start, data[start : start + CHUNK]),
        )
    return offset + len(data)


def tail(history: History, stream: str, limit: int) -> bytes:
    """Read the requested suffix of an archived output stream."""
    if limit <= 0:
        return b""
    with history.connection() as con:
        if con is None:
            return b""
        start = max(0, end_offset(con, stream) - limit)
        rows = con.execute(
            "SELECT offset,data FROM history_output WHERE stream=? AND offset>=? ORDER BY offset",
            (stream, max(0, start - CHUNK + 1)),
        )
        return b"".join(data[max(0, start - offset) :] for offset, data in rows)


def archive_file(
    con: sqlite3.Connection, history: History, path: Path, *, verify: bool = False
) -> bool:
    """Archive one closed attempt stream. Its path remains an immutable receipt attachment."""
    path = _safe(path)
    name = path.relative_to(history.directory).as_posix()
    existing = con.execute(
        "SELECT digest,bytes FROM history_output_files WHERE path=?", (name,)
    ).fetchone()
    if existing is not None:
        if path.stat().st_size != existing[1]:
            raise MaintenanceError("history_worker_output_changed")
        if verify:
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != existing[0]:
                    raise MaintenanceError("history_worker_output_changed")
        return False
    digest = hashlib.sha256()
    offset = 0
    with path.open("rb") as file:
        initial = os.fstat(file.fileno())
        for data in iter(lambda: file.read(CHUNK), b""):
            digest.update(data)
            offset = append_bytes(con, name, offset, data)
        final = path.stat()
        if (initial.st_dev, initial.st_ino, initial.st_mtime_ns, initial.st_size) != (
            final.st_dev,
            final.st_ino,
            final.st_mtime_ns,
            offset,
        ) or final.st_size != offset:
            raise MaintenanceError("history_worker_output_changed")
    con.execute(
        "INSERT INTO history_output_files VALUES(?,?,?)",
        (name, digest.hexdigest(), offset),
    )
    return True


def archive_attempt(history: History, run: str, task: str, attempt: int) -> None:
    """Archive captured output for an exact worker attempt."""
    from ..work.paths import WorkPaths

    directory = (
        WorkPaths().agent_run(history.root, run, task) / "attempts" / str(attempt)
    )
    files = [_safe(directory / name) for name in ("stdout.log", "stderr.log")]
    if any(path.is_file() for path in files):
        with history.write_connection() as con:
            for path in files:
                if path.is_file():
                    archive_file(con, history, path)


def import_worker_outputs(con: sqlite3.Connection, history: History) -> int:
    """Import existing worker output streams into their history owner."""
    root = _safe(history.directory / "runtime/agent-runs")
    count = 0
    for name in ("stdout.log", "stderr.log"):
        for layout in ("*/*/", "*/*/attempts/*/"):
            for path in root.glob(layout + name):
                count += archive_file(con, history, path, verify=True)
    return count


class _Output(io.RawIOBase):
    def __init__(self, history: History, stream: str):
        self.history = history
        self.stream = stream

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        value = bytes(data)
        if value:
            with self.history.write_connection() as con:
                append_bytes(con, self.stream, end_offset(con, self.stream), value)
        return len(value)


class _TextOutput(io.TextIOBase):
    def __init__(self, history: History, stream: str):
        self.buffer = _Output(history, stream)

    encoding = "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.buffer.write(text.encode(self.encoding, errors="backslashreplace"))
        return len(text)

    def close(self) -> None:
        self.buffer.close()
        super().close()


@contextmanager
def startup_output(history: History) -> Iterator[tuple[int, int]]:
    """Keep the tail of early child failures before detached logging is available."""
    from ..database import DatabaseError

    # A pipe could fill before the parent observes the early exit. These handles
    # are private, auto-deleted and never become permanent Runtime log files.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            yield out.fileno(), err.fileno()
        except SystemExit as failure:
            try:
                with history.write_connection(diagnostic=True) as con:
                    for stream, handle in (
                        ("runtime/stdout", out),
                        ("runtime/stderr", err),
                    ):
                        size = handle.seek(0, os.SEEK_END)
                        handle.seek(max(0, size - CHUNK))
                        data = handle.read(CHUNK)
                        if data:
                            append_bytes(con, stream, end_offset(con, stream), data)
            except (OSError, DatabaseError, MaintenanceError, sqlite3.Error) as error:
                failure.add_note(f"Startup output unavailable ({type(error).__name__})")
            raise


@contextmanager
def detached_output(history: History) -> Iterator[None]:
    """Capture detached Python Runtime output. Interactive serve retains its terminal."""
    with (
        _TextOutput(history, "runtime/stdout") as out,
        _TextOutput(history, "runtime/stderr") as err,
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        try:
            yield
        except SystemExit as exc:
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
            raise
        except Exception:
            traceback.print_exc(file=sys.stderr)
            raise
