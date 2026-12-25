"""Preserve explicitly approved, closed Director documents outside live state."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field

from ..agents.director_leases import OWNER
from ..history.store import History, encode
from .contracts import JsonObject, MaintenanceError

_ARCHIVE = "director_lease_archive"
_RECEIPT = "director_lease_receipt"


@dataclass(frozen=True)
class ClosedLease:
    """Host attestation of one already closed v1 document, never a work grant."""

    lease_id: str
    status: str
    sha256: str


@dataclass(frozen=True)
class ArchivedLease:
    """Keep the original UTF-8 text including BOM, line endings and empty fields."""

    proof: ClosedLease
    document: str = field(repr=False)


def archive_present(con: sqlite3.Connection) -> bool:
    """Detect even a partial archive when the live stream still has position zero."""
    return (
        con.execute(
            "SELECT 1 FROM history_records WHERE kind IN (?,?) AND stream=? LIMIT 1",
            (_ARCHIVE, _RECEIPT, OWNER),
        ).fetchone()
        is not None
    )


def _records(
    entries: tuple[ArchivedLease, ...], checkpoint: bytes
) -> Iterator[tuple[str, int, str, JsonObject]]:
    for position, entry in enumerate(entries, 1):
        yield (
            _ARCHIVE,
            position,
            entry.proof.lease_id,
            {
                **asdict(entry.proof),
                "document": entry.document,
            },
        )
    if entries:
        yield (
            _RECEIPT,
            1,
            "v1",
            {
                "checkpoint": checkpoint.decode("ascii"),
                "count": len(entries),
            },
        )


def publish_archive(
    con: sqlite3.Connection, entries: tuple[ArchivedLease, ...], checkpoint: bytes
) -> None:
    """Write history and a separate receipt in the caller's initial transaction."""
    if archive_present(con):
        raise MaintenanceError("workplace_import_archive_conflict")
    for kind, position, item_id, record in _records(entries, checkpoint):
        History.insert(con, kind, OWNER, record, item_id=item_id, position=position)


def reconcile_archive(
    con: sqlite3.Connection, entries: tuple[ArchivedLease, ...], checkpoint: bytes
) -> None:
    """Require the complete original archive and receipt, including on replay."""
    rows = con.execute(
        "SELECT kind,position,item_id,record FROM history_records "
        "WHERE kind IN (?,?) AND stream=? ORDER BY kind,position",
        (_ARCHIVE, _RECEIPT, OWNER),
    )
    for kind, position, item_id, record in _records(entries, checkpoint):
        if rows.fetchone() != (kind, position, item_id, encode(record)):
            raise MaintenanceError("workplace_import_archive_conflict")
    if rows.fetchone() is not None:
        raise MaintenanceError("workplace_import_archive_conflict")
