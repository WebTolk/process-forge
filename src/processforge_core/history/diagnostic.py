"""Bounded diagnostic segments in the project database, including read-only export."""

from __future__ import annotations

import contextvars
import io
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .store import History

_ACTIVE = contextvars.ContextVar("pf_diagnostic_sink_active", default=False)


def segment(con, created: float, updated: float) -> int:
    """Resolve the retained diagnostic segment for the selected record."""
    result = con.execute(
        "INSERT INTO history_diagnostic_segments(created,updated,bytes) VALUES(?,?,0)",
        (created, updated),
    )
    segment_id = result.lastrowid
    if segment_id is None:
        raise AssertionError("The diagnostic insert did not return its segment ID")
    return segment_id


def add(
    con, owner: History, group: int, record: dict[str, Any], size: int, stamp: float
) -> int:
    """Append a structured diagnostic record to history."""
    seq = owner.insert(con, "diagnostics", str(group), record)
    con.execute(
        "UPDATE history_diagnostic_segments SET bytes=bytes+?,updated=? WHERE id=?",
        (size, stamp, group),
    )
    return seq


def _remove(con, group: int) -> None:
    con.execute(
        "DELETE FROM history_records WHERE kind='diagnostics' AND stream=?",
        (str(group),),
    )
    con.execute("DELETE FROM history_diagnostic_segments WHERE id=?", (group,))


class DiagnosticSink:
    """Persist bounded diagnostic records in a project's history store."""

    def __init__(self, project: Path, limits: dict[str, Any]):
        """Bind the diagnostic sink to its project history owner."""
        self.owner = History(project, "project")
        self.limits = limits

    def __call__(self, record: dict[str, Any]) -> None:
        """Store an encoded diagnostic record within its configured limits."""
        from ..diagnostics import _epoch, encode

        if _ACTIVE.get():
            return
        size = len(encode(record))
        if size > self.limits["record_bytes"]:
            raise ValueError("diagnostic record exceeds byte limit")
        token = _ACTIVE.set(True)
        try:
            with self.owner.write_connection(diagnostic=True) as con:
                now = time.time()
                cutoff = now - self.limits["retention_seconds"]
                groups = []
                for group, created, updated, count in con.execute(
                    "SELECT id,created,updated,bytes FROM history_diagnostic_segments ORDER BY id DESC"
                ).fetchall():
                    if min(created, updated) < cutoff:
                        _remove(con, group)
                    else:
                        groups.append((group, count))
                if not groups or groups[0][1] + size > self.limits["file_bytes"]:
                    groups.insert(
                        0, (segment(con, _epoch(record["timestamp"]), now), 0)
                    )
                total = sum(item[1] for item in groups) + size
                while len(groups) > 1 and (
                    len(groups) > self.limits["files"]
                    or total > self.limits["quota_bytes"]
                ):
                    old, used = groups.pop()
                    _remove(con, old)
                    total -= used
                if total > self.limits["quota_bytes"]:
                    raise ValueError("diagnostic quota exceeded")
                add(con, self.owner, groups[0][0], record, size, now)
        finally:
            _ACTIVE.reset(token)


def segments(owner: History, root: Path) -> Iterator[tuple[str, float, Any]]:
    """Expose the same bounded logical segments during an export."""
    from ..diagnostics import encode, log_files

    with owner.connection() as con:
        if con is not None:
            rows = con.execute(
                "SELECT id,updated FROM history_diagnostic_segments ORDER BY id DESC LIMIT 8"
            ).fetchall()
            for path, (group, modified) in zip(log_files(root), rows):
                records = con.execute(
                    "SELECT record FROM history_records WHERE kind='diagnostics' AND stream=? ORDER BY position",
                    (str(group),),
                )
                yield (
                    path.name,
                    modified,
                    _RecordStream(encode(json.loads(row[0])) for row in records),
                )
            return
    for path in log_files(root):
        if not path.exists():
            continue
        if any(
            p.is_symlink() for p in (path, root, root.parent, root.parent.parent)
        ) or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("diagnostic export refuses linked inputs")
        with path.open("rb") as stream:
            yield path.name, path.stat().st_mtime, stream


class _RecordStream:
    """Bound each read even when the last record crosses the export budget."""

    def __init__(self, rows: Iterator[bytes]):
        self.rows = rows
        self.current = io.BytesIO()

    def readline(self, limit: int) -> bytes:
        data = self.current.readline(limit)
        if data:
            return data
        self.current = io.BytesIO(next(self.rows, b""))
        return self.current.readline(limit)

    def read(self, limit: int) -> bytes:
        return self.readline(limit)
