"""Bind the one-time Workplace history cutover to its actual Host database."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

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


def _initial_token(con: sqlite3.Connection) -> str:
    """Identify the exact logical database before its first checkpoint commit."""
    digest = hashlib.sha256(b"processforge/workplace-history-checkpoint/v1\0")
    for statement in con.iterdump():
        digest.update(statement.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:32]


def _read_proof(path: Path) -> bytes | None:
    try:
        with path.open("rb") as stream:
            proof = stream.read(33)
    except FileNotFoundError:
        return None
    if not re.fullmatch(rb"[0-9a-f]{32}", proof):
        raise MaintenanceError("history_backup_invalid")
    return proof


def verify(
    registry: HostRegistry,
    receipt: Path,
    sources: dict[str, str],
    *,
    backups_started: bool,
    resume: bool,
) -> tuple[bool, dict[str, str]]:
    """Read both sides of the checkpoint before any Host or archive mutation."""
    expected = _read_proof(receipt)
    preparation = _read_proof(registry._safe(receipt.with_name("registry-preparation")))
    if expected is not None and preparation is not None and expected != preparation:
        raise MaintenanceError("history_backup_invalid")
    proof = expected or preparation
    if not registry._safe(registry.path).is_file():
        if proof is not None or sources or backups_started or resume:
            raise MaintenanceError("history_workplace_registry_missing")
        return False, {}
    with registry._open(registry._marker()) as con:
        token = _token(con)
        registered = {}
        if con.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='history_sources'"
        ).fetchone():
            registered = dict(con.execute("SELECT path,digest FROM history_sources"))
        if any(registered.get(path) != digest for path, digest in sources.items()):
            raise MaintenanceError("history_backup_invalid")
        if proof is not None:
            if (token or _initial_token(con)).encode("ascii") != proof:
                raise MaintenanceError("history_backup_invalid")
        elif token is None and not sources and (resume or backups_started):
            # A legacy, half-published Host may finish its initial publication.
            # A fully published earlier copy cannot establish an interrupted import.
            published = con.execute(
                "SELECT published FROM host_control WHERE singleton=1"
            ).fetchone()
            if published not in ((0,), (1,)):
                raise MaintenanceError("history_workplace_registry_incomplete")
            if backups_started or published != (0,):
                raise MaintenanceError("history_backup_invalid")
    return expected is not None and token is not None, registered


def bind(registry: HostRegistry, receipt: Path) -> None:
    """Pin the pre-commit Host, commit its SQL token, then publish the final receipt."""
    receipt.parent.mkdir(parents=True, exist_ok=True)
    _sync_parent(receipt.parent)
    with registry._open(registry._marker(), write=True) as con:
        token = _token(con)
        if token is None:
            token = _initial_token(con)
            preparation = registry._safe(receipt.with_name("registry-preparation"))
            publish_immutable_bytes(preparation, token.encode("ascii"))
            SchemaManager._register(con, (_SCHEMA,))
            con.execute(
                "INSERT INTO workplace_history_checkpoint VALUES(1,?)", (token,)
            )
    publish_immutable_bytes(receipt, token.encode("ascii"))
