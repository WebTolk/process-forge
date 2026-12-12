"""Immutable source names and hashes for recovery of an offline Workplace import."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..database import SchemaDefinition, SchemaManager
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..maintenance.project_event_publication import (
    _sync_parent,
    publish_immutable_bytes,
)
from ..maintenance.storage_migration import _safe
from ..runtime.host_registry import HostRegistry

_NAME = "workplace_history_inputs"
_DDL = (
    "CREATE TABLE workplace_history_inputs(singleton INTEGER PRIMARY KEY CHECK(singleton=1), inventory TEXT NOT NULL)",
)
_SCHEMA = SchemaDefinition(
    _NAME, 1, _DDL, _hash({"namespace": _NAME, "version": 1, "statements": _DDL})
)


def _encoded(records: dict[str, str]) -> str:
    return json.dumps(records, sort_keys=True, separators=(",", ":"))


def _decoded(text: str) -> dict[str, str]:
    try:
        records = json.loads(text)
    except (ValueError, TypeError) as error:
        raise MaintenanceError("history_backup_invalid") from error
    if (
        not isinstance(records, dict)
        or any(
            not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            for digest in records.values()
        )
        or _encoded(records) != text
    ):
        raise MaintenanceError("history_backup_invalid")
    return records


@dataclass(frozen=True)
class InitialSources:
    """Hold the original history sources and their optional Host binding."""

    records: dict[str, str]
    host_token: str | None
    databases: dict[str, str] | None = None


def initial(bundle: Path) -> InitialSources | None:
    """Read the initial source set and, when available, its pre-import Host binding."""
    try:
        raw = _safe(bundle / "initial-source-set").read_bytes()
    except FileNotFoundError:
        return None
    checksum, _, payload = raw.partition(b"\n")
    if hashlib.sha256(payload).hexdigest().encode("ascii") != checksum:
        raise MaintenanceError("history_backup_invalid")
    try:
        content = payload.decode("utf-8")
        if content.startswith(("v2\n", "v3\n")):
            token, _, encoded = content[3:].partition("\n")
            if not re.fullmatch(r"[a-f0-9]{32}", token):
                raise MaintenanceError("history_backup_invalid")
            databases = None
            if content.startswith("v3\n"):
                encoded, _, native = encoded.partition("\n")
                databases = _decoded(native)
                if not databases:
                    raise MaintenanceError("history_backup_invalid")
            return InitialSources(_decoded(encoded), token, databases)
        return InitialSources(_decoded(content), None)
    except UnicodeError as error:
        raise MaintenanceError("history_backup_invalid") from error


def publish_initial(
    bundle: Path,
    records: dict[str, str],
    host_token: str,
    databases: dict[str, str] | None = None,
) -> None:
    """Publish the complete source set and exact Host state in one immutable receipt."""
    bundle.mkdir(parents=True, exist_ok=True)
    _sync_parent(bundle)
    payload = f"{host_token}\n{_encoded(records)}"
    raw = (
        f"v3\n{payload}\n{_encoded(databases)}" if databases else f"v2\n{payload}"
    ).encode("utf-8")
    publish_immutable_bytes(
        _safe(bundle / "initial-source-set"),
        hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n" + raw,
    )


def database_inventory(con: sqlite3.Connection) -> dict[str, str] | None:
    """Read the complete input set pinned before any source in this batch was copied."""
    version = con.execute(
        "SELECT version,checksum FROM pf_schema_versions WHERE namespace=?", (_NAME,)
    ).fetchone()
    if version is None:
        return None
    if version != (_SCHEMA.version, _SCHEMA.checksum):
        raise MaintenanceError("history_backup_invalid")
    row = con.execute(
        "SELECT inventory FROM workplace_history_inputs WHERE singleton=1"
    ).fetchone()
    if row is None:
        raise MaintenanceError("history_backup_invalid")
    return _decoded(row[0])


def pin(
    registry: HostRegistry, records: dict[str, str], previous: dict[str, str] | None
) -> None:
    """Commit this batch's complete path-to-digest mapping through the selected Host driver."""
    if previous == records:
        return
    with registry._open(registry._marker(), write=True) as con:
        if database_inventory(con) != previous:
            raise MaintenanceError("history_backup_invalid")
        if previous is None:
            SchemaManager._register(con, (_SCHEMA,))
        con.execute(
            "INSERT INTO workplace_history_inputs VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET inventory=excluded.inventory",
            (_encoded(records),),
        )


def verify(bundle: Path, available: dict[str, str]) -> set[str]:
    """Verify every previously observed source before another database or file write."""
    directory = _safe(bundle / "source-inventory")
    known: set[str] = set()
    if not directory.exists():
        return known
    if not directory.is_dir():
        raise MaintenanceError("history_backup_invalid")
    for path in directory.glob("*.json"):
        if not _safe(path).is_file():
            raise MaintenanceError("history_backup_invalid")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != path.stem:
            raise MaintenanceError("history_backup_invalid")
        try:
            records = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise MaintenanceError("history_backup_invalid") from error
        if not isinstance(records, dict) or not records:
            raise MaintenanceError("history_backup_invalid")
        for name, digest in records.items():
            if not isinstance(digest, str) or available.get(name) != digest:
                raise MaintenanceError("history_backup_invalid")
        known.update(records)
    return known
