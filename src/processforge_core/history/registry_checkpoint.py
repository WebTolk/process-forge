"""Bind the one-time Workplace history cutover to its actual Host database."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..database import (
    Database,
    DatabaseError,
    DatabaseTarget,
    SchemaDefinition,
    SchemaManager,
)
from ..maintenance.contracts import MaintenanceError
from ..maintenance.execution_migration import _hash
from ..maintenance.project_event_publication import (
    _sync_parent,
    publish_immutable_bytes,
)
from ..maintenance.remediation import HistoryRecoveryError
from ..maintenance.storage_migration import _safe
from ..runtime.host_registry import HostRegistry
from .source_checkpoint import InitialSources, database_inventory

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


def binding_token(registry: HostRegistry) -> str:
    """Identify the Host state selected for the first durable source receipt."""
    with registry._open(registry._marker()) as con:
        return _token(con) or _initial_token(con)


def verify_journal_owner(registry: HostRegistry, root: Path) -> None:
    """Validate all Host identity witnesses in a separately located Workplace copy."""
    copy = HostRegistry(root)
    path = _safe(copy.path)
    try:
        marker = copy._marker()
        witness = _read_proof(_safe(copy.witness))
        if marker is None and _safe(copy.selector).exists():
            state = json.loads(copy.selector.read_bytes())
            if not isinstance(state, dict):
                raise MaintenanceError("history_backup_invalid")
            owner = state.get("workplace_root")
            if owner is not None and (
                not isinstance(owner, str) or Path(owner) != registry.workplace
            ):
                raise MaintenanceError("history_backup_invalid")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = _safe(Path(str(path) + suffix))
            if sidecar.exists() and not path.is_file():
                raise MaintenanceError("history_backup_invalid")
        if not path.exists():
            if marker or witness:
                raise MaintenanceError("history_backup_invalid")
            return
        if not path.is_file() or path.samefile(registry.path):
            raise MaintenanceError("history_backup_invalid")
        manager = SchemaManager()
        live = registry._database(registry.path, registry._marker())
        identity = manager.inspect(live, ()).identity
        if identity is None or not identity.store_id:
            raise MaintenanceError("history_backup_invalid")
        copied = Database(live.driver, DatabaseTarget(path, identity))
        if (
            manager.inspect(copied, ()).identity != identity
            or (marker is not None and marker != identity.store_id)
            or (witness is not None and witness != identity.store_id.encode("ascii"))
        ):
            raise MaintenanceError("history_backup_invalid")
    except (DatabaseError, OSError, ValueError) as error:
        raise MaintenanceError("history_backup_invalid") from error


def _confirm_backup(
    registry: HostRegistry, current: sqlite3.Connection, backup: Path | None
) -> None:
    """Compare the restored Host with a separate, operator-selected offline backup."""
    if backup is None:
        raise MaintenanceError("history_backup_invalid")
    try:
        path = _safe(backup)
        if not path.is_file() or path.samefile(registry.path):
            raise MaintenanceError("history_backup_invalid")
        for suffix in ("-wal", "-shm", "-journal"):
            _safe(Path(str(path) + suffix))
        db = registry._database(registry.path, registry._marker())
        target = DatabaseTarget(path, db.target.identity)
        with SchemaManager._driver(db)._admin(
            target, mode="ro", timeout_ms=5000
        ) as ref:
            ref.execute("BEGIN")
            if _initial_token(ref) != _initial_token(current):
                raise MaintenanceError("history_backup_invalid")
    except (DatabaseError, OSError) as exc:
        raise MaintenanceError("history_backup_invalid") from exc


@dataclass(frozen=True)
class RegistryEvidence:
    """Summarize verification of a Runtime Host registry checkpoint."""

    bound: bool
    registered: dict[str, str]
    inventory: dict[str, str] | None
    started: bool
    ready: bool
    host_backup: str | None


def verify(
    registry: HostRegistry,
    receipt: Path,
    sources: dict[str, str],
    *,
    active_backups: dict[str, str],
    initial: InitialSources | None,
    backups_started: bool,
    resume: bool,
    verified_host_backup: Path | None,
    journal_backup_supplied: bool,
) -> RegistryEvidence:
    """Read both sides of the checkpoint before any Host or archive mutation."""
    expected = _read_proof(receipt)
    preparation = _read_proof(registry._safe(receipt.with_name("registry-preparation")))
    proofs = {
        value
        for value in (
            expected,
            preparation,
            initial.host_token.encode("ascii")
            if initial and initial.host_token
            else None,
        )
        if value is not None
    }
    if len(proofs) > 1:
        raise MaintenanceError("history_backup_invalid")
    proof = next(iter(proofs), None)
    if not registry._safe(registry.path).is_file():
        if proof is not None or sources or backups_started or resume:
            raise MaintenanceError("history_workplace_registry_missing")
        return RegistryEvidence(False, {}, None, False, False, None)
    with registry._open(registry._marker()) as con:
        token = _token(con)
        inventory = database_inventory(con)
        registered = {}
        ready = False
        host_backup = None
        if con.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='history_sources'"
        ).fetchone():
            registered = dict(con.execute("SELECT path,digest FROM history_sources"))
            ready = con.execute(
                "SELECT state FROM history_control WHERE singleton=1"
            ).fetchone() == ("ready",)
        if proof is not None:
            if (token or _initial_token(con)).encode("ascii") != proof:
                inputs = {"host_checkpoint": "mismatch"}
                if initial is None:
                    inputs["verified_journal_backup"] = (
                        "pending" if journal_backup_supplied else "required"
                    )
                raise HistoryRecoveryError(inputs)
        elif token is None and (resume or backups_started):
            published = con.execute(
                "SELECT published FROM host_control WHERE singleton=1"
            ).fetchone()
            if published not in ((0,), (1,)):
                raise MaintenanceError("history_workplace_registry_incomplete")
            # Old importers wrote original bytes before committing history_sources.
            # Neither those bytes nor published=0 identifies the exact restored Host.
            if not (sources or active_backups) or any(
                registered.get(path) != digest
                for path, digest in active_backups.items()
            ):
                if verified_host_backup is None:
                    host_backup = "required"
                else:
                    try:
                        _confirm_backup(registry, con, verified_host_backup)
                        host_backup = "verified"
                    except MaintenanceError:
                        host_backup = "invalid"
        if any(registered.get(path) != digest for path, digest in sources.items()):
            raise MaintenanceError("history_backup_invalid")
    return RegistryEvidence(
        expected is not None and token is not None,
        registered,
        inventory,
        bool(token or proof or registered),
        ready,
        host_backup,
    )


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
