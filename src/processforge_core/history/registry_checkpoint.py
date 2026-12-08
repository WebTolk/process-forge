"""Bind the one-time Workplace history cutover to its actual Host database."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from uuid import uuid4

from ..database import SchemaDefinition, SchemaManager
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..maintenance.project_event_publication import (
    _sync_parent,
    publish_immutable_bytes,
)
from ..runtime.host_registry import HostRegistry

_NAMESPACE = "workplace_history_checkpoint"
_DDL = (
    "CREATE TABLE workplace_history_checkpoint("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), token TEXT NOT NULL)",
)
_SCHEMA = SchemaDefinition(
    _NAMESPACE,
    1,
    _DDL,
    _hash({"namespace": _NAMESPACE, "version": 1, "statements": _DDL}),
)


def _token(con: sqlite3.Connection) -> str | None:
    version = con.execute(
        "SELECT version,checksum FROM pf_schema_versions WHERE namespace=?",
        (_NAMESPACE,),
    ).fetchone()
    if version is None:
        return None
    if version != (_SCHEMA.version, _SCHEMA.checksum):
        raise MaintenanceError("history_backup_invalid")
    row = con.execute(
        "SELECT token FROM workplace_history_checkpoint WHERE singleton=1"
    ).fetchone()
    if (
        row is None
        or not isinstance(row[0], str)
        or not re.fullmatch("[0-9a-f]{32}", row[0])
    ):
        raise MaintenanceError("history_backup_invalid")
    return str(row[0])


def verify(registry: HostRegistry, receipt: Path, sources: dict[str, str]) -> bool:
    """Check committed evidence before repairing publication or retiring any file."""
    try:
        with receipt.open("rb") as stream:
            expected = stream.read(33)
    except FileNotFoundError:
        expected = None
    if expected is None and not sources:
        return False
    if not registry._safe(registry.path).is_file():
        raise MaintenanceError("history_workplace_registry_missing")
    with registry._open(registry._marker()) as con:
        if expected is not None:
            token = _token(con)
            if token is None or token.encode("ascii") != expected:
                raise MaintenanceError("history_backup_invalid")
        if sources:
            registered = {}
            if con.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='history_sources'"
            ).fetchone():
                registered = dict(
                    con.execute("SELECT path,digest FROM history_sources")
                )
            if any(registered.get(path) != digest for path, digest in sources.items()):
                raise MaintenanceError("history_backup_invalid")
    return expected is not None


def bind(registry: HostRegistry, receipt: Path) -> None:
    """Commit a fresh identity before publishing its immutable proof and backing up input."""
    with registry._open(registry._marker(), write=True) as con:
        token = _token(con)
        if token is None:
            SchemaManager._register(con, (_SCHEMA,))
            token = uuid4().hex
            con.execute(
                "INSERT INTO workplace_history_checkpoint VALUES(1,?)", (token,)
            )
    receipt.parent.mkdir(parents=True, exist_ok=True)
    _sync_parent(receipt.parent)
    publish_immutable_bytes(receipt, token.encode("ascii"))
