"""Explicit offline switch of one v1 owner inside its original Workplace."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from ..agents.director_leases import OWNER as LEASE_OWNER
from ..agents.presence_repository import PRESENCE_OWNER, PRESENCE_SCHEMA
from ..database import Database, SchemaDefinition, SchemaManager
from ..database.schema import _status
from ..history.store import History, encode
from ..runtime.state_contracts import Cursor, Source
from ..runtime.workplace_state import SCHEMA, WorkplaceState, workplace_connection
from .contracts import JsonObject, MaintenanceError
from .import_checks import isolated_bytes, optional_stat
from .journal_scan import _check_links, _decode
from .lease_archive import archive_present
from .project_event_publication import (
    _publish_staged,
    _sync_parent,
    publish_immutable_bytes,
)
from .workplace_access import WorkplacePermit
from .workplace_import import (
    ImportPlan,
    approved_plan,
    import_root,
    reconcile_import,
)
from .workplace_inventory import (
    Archive,
    cold_registry,
    lease_admission,
    offline_admission,
    owner_directory,
    owner_inventory,
    published_origin,
    require_offline,
)

_KIND = "workplace_cutover"


def stored_receipt(con: sqlite3.Connection, owner: str) -> str | None:
    """Require one unambiguous receipt per switched owner."""
    rows = con.execute(
        "SELECT item_id,position,record FROM history_records "
        "WHERE kind=? AND stream=? LIMIT 2",
        (_KIND, owner),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][:2] != ("v1", 1) or not isinstance(rows[0][2], str):
        raise MaintenanceError("workplace_cutover_conflict")
    return rows[0][2]


def bind_owner(
    con: sqlite3.Connection,
    source: Source,
    missing: tuple[SchemaDefinition, ...],
) -> WorkplaceState:
    """Install missing namespaces and one new owner in the caller's transaction."""
    SchemaManager._register(con, missing)
    con.execute(
        "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,?)",
        (source.owner, source.generation),
    )
    return WorkplaceState.bind(con, source)


def write_receipt(con: sqlite3.Connection, owner: str, receipt: JsonObject) -> None:
    """Record the first binding at its fixed position in this owner's history."""
    History.insert(con, _KIND, owner, receipt, item_id="v1", position=1)


@dataclass(frozen=True)
class _OwnerFiles:
    """Distinguish a live directory, an interrupted rename and a closed path."""

    active: Path
    retired: Path | None
    proof: bytes | None
    closed: bool

    @staticmethod
    def evidence(active: Path) -> tuple[Path, Path]:
        """Locate the plan digest and saved directory for this v1 path."""
        return (
            active.with_name(f".{active.name}.cutover"),
            active.with_name(f".{active.name}.v1"),
        )

    @classmethod
    def inspect(cls, active: Path) -> _OwnerFiles:
        intent, retired = cls.evidence(active)
        _check_links(active, "migration_source_symlink")
        _check_links(retired, "migration_source_symlink")
        proof = isolated_bytes(intent, 128)
        saved = optional_stat(retired)
        if saved is None:
            current = optional_stat(active)
            if current is None or not stat.S_ISDIR(current.st_mode):
                raise MaintenanceError("workplace_import_inventory_invalid")
            return cls(active, None, proof, False)
        if not stat.S_ISDIR(saved.st_mode) or proof is None:
            raise MaintenanceError("workplace_cutover_conflict")
        # A re-created directory, link or nonempty marker is never a retry.
        marker = isolated_bytes(active, 0)
        return cls(active, retired, proof, marker is not None)

    def exclude_writer(self, checkpoint: bytes) -> _OwnerFiles:
        """Pin the approved plan before moving anything. Never reopen a v1 path."""
        active = self.active
        intent, retired = self.evidence(active)
        publish_immutable_bytes(intent, checkpoint)
        if self.retired is None:
            if optional_stat(retired) is not None:
                raise MaintenanceError("workplace_cutover_conflict")
            if os.name == "nt":
                _publish_staged(active, retired)
            else:
                active.rename(retired)
                _sync_parent(retired)
        publish_immutable_bytes(active, b"")
        result = self.inspect(active)
        if not result.closed or result.proof != checkpoint:
            raise MaintenanceError("workplace_cutover_conflict")
        return result


def require_prior_commit(
    con: sqlite3.Connection,
    root: Path,
    backup: Path,
    database_uuid: str,
    *,
    presence: bool,
) -> None:
    """Do not invalidate a pending owner's cold copy by committing another."""
    owner = PRESENCE_OWNER if presence else LEASE_OWNER
    active = owner_directory(root, presence=presence)
    stored = stored_receipt(con, owner)
    if stored is None:
        evidence = _OwnerFiles.evidence(active)
        if any(optional_stat(path) is not None for path in evidence):
            raise MaintenanceError("workplace_cutover_pending")
        return

    # Inspect only shared cutover evidence. Admission and reconciliation
    # of the other owner's documents belong to its own operation.
    prior = _OwnerFiles.inspect(active)
    copied = _OwnerFiles.inspect(owner_directory(backup, presence=presence))
    try:
        receipt = _decode(stored.encode("utf-8"))
    except ValueError as error:
        raise MaintenanceError("workplace_cutover_conflict") from error
    binding = con.execute(
        "SELECT generation,position FROM runtime_state_sources WHERE owner=?",
        (owner,),
    ).fetchone()
    digest = receipt.get("checkpoint")
    if (
        not prior.closed
        or not copied.closed
        or prior.proof != copied.proof
        or receipt.get("owner") != owner
        or receipt.get("database_uuid") != database_uuid
        or type(receipt.get("generation")) is not int
        or type(receipt.get("position")) is not int
        or binding != (receipt["generation"], receipt["position"])
        or not isinstance(digest, str)
        or digest.encode("utf-8") != prior.proof
    ):
        raise MaintenanceError("workplace_cutover_conflict")


@dataclass(frozen=True)
class WorkplaceCutover:
    """Switch one owner while the host keeps all clients externally stopped.

    The host authorizes both roots before access and supplies independent,
    current evidence at plan, apply and retry. Each owner needs its own cold
    copy of the complete Workplace taken immediately before its switch.
    """

    database: Database
    source: Source
    backup: Path
    observed_at: int
    verify: Callable[[ImportPlan], WorkplacePermit]
    archive_ids: frozenset[str] = frozenset()

    @property
    def _presence(self) -> bool:
        return self.source.owner == PRESENCE_OWNER

    def _root(self) -> Path:
        root = import_root(self.database, self.source, self.observed_at, self.backup)
        if (
            self.database.target.identity.store_id
            != UUID(self.source.database_uuid).hex
        ):
            raise MaintenanceError("workplace_import_target_invalid")
        return root

    def _inventory(
        self,
        root: Path,
        paths: _OwnerFiles,
        *,
        locked: bool = False,
        documents: dict[str, bytes] | None = None,
    ) -> tuple[Archive, Archive]:
        """Read both cold registries before opening SQLite, including on retry."""
        require_offline(root)
        require_offline(self.backup)
        current = cold_registry(root, rollback=True)
        backup = cold_registry(self.backup, rollback=True)
        records = owner_inventory(
            root,
            presence=self._presence,
            locked=locked,
            retired=paths.retired,
            documents=documents,
        )
        # The selector and witness must still match. Only the last entry
        # (the database itself) can change after a confirmed commit.
        if (
            current[:-1] != backup[:-1]
            or (not paths.closed and current != backup)
            or records != owner_inventory(self.backup, presence=self._presence)
        ):
            raise MaintenanceError("workplace_import_backup_mismatch")
        return current + records, backup + records

    def _receipt(self, plan: ImportPlan) -> JsonObject:
        return {
            **asdict(self.source),
            "checkpoint": plan.checkpoint().decode("ascii"),
            "position": len(plan.manifest),
        }

    def _inspect(
        self, con: sqlite3.Connection, plan: ImportPlan, paths: _OwnerFiles
    ) -> tuple[SchemaDefinition, ...] | None:
        """Return missing namespaces, or None for a verified committed replay."""
        if con.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise MaintenanceError("workplace_import_source_invalid")
        schemas = (SCHEMA, PRESENCE_SCHEMA) if self._presence else (SCHEMA,)
        status = _status(con, self.database.target.identity, schemas)
        missing = status.missing(schemas)
        stored = stored_receipt(con, self.source.owner)
        if stored is not None:
            if missing or not paths.closed or stored != encode(self._receipt(plan)):
                raise MaintenanceError("workplace_cutover_conflict")
            reconcile_import(WorkplaceState.bind(con, self.source), plan)
            return None
        if not self._presence and archive_present(con):
            raise MaintenanceError("workplace_import_archive_conflict")
        if (
            SCHEMA not in missing
            and con.execute(
                "SELECT 1 FROM runtime_state_sources WHERE owner=?",
                (self.source.owner,),
            ).fetchone()
        ):
            raise MaintenanceError("workplace_cutover_conflict")
        require_prior_commit(
            con,
            plan.workplace,
            self.backup,
            self.source.database_uuid,
            presence=not self._presence,
        )
        return missing

    def _prepare(self, root: Path) -> tuple[ImportPlan, _OwnerFiles, bool]:
        active = owner_directory(root, presence=self._presence)
        paths = _OwnerFiles.inspect(active)
        lock = not self._presence and paths.retired is None
        files: dict[str, bytes] = {}
        with lease_admission(root) if lock else nullcontext():
            current, archive = self._inventory(
                root, paths, locked=lock, documents=files
            )
            origin = published_origin(root)
            if origin.store_id != self.database.target.identity.store_id:
                raise MaintenanceError("workplace_import_target_invalid")
            plan = approved_plan(
                root,
                self.source,
                root,
                self.backup,
                self.observed_at,
                files=files,
                archive=archive,
                origin=origin,
                verify=self.verify,
                archive_ids=self.archive_ids,
            )
        # The v1 lease marker must have been released in the original directory.
        if paths.proof is not None and paths.proof != plan.checkpoint():
            raise MaintenanceError("workplace_import_plan_changed")
        if (
            self._root() != root
            or paths != _OwnerFiles.inspect(active)
            or self._inventory(root, paths) != (current, archive)
        ):
            raise MaintenanceError("migration_source_changed")
        with workplace_connection(self.database, self.source) as con:
            committed = self._inspect(con, plan, paths) is None
        if not committed and current != archive:
            raise MaintenanceError("workplace_import_backup_mismatch")
        return plan, paths, committed

    def plan(self) -> ImportPlan:
        """Validate without moving the directory or opening a SQL writer."""
        root = self._root()
        with offline_admission(root):
            plan, _, _ = self._prepare(root)
            return plan

    def apply(self, plan: ImportPlan) -> Cursor:
        """Exclude v1 before binding, importing and recording one SQL receipt."""
        root = self._root()
        with offline_admission(root):
            current, paths, committed = self._prepare(root)
            if plan != current:
                raise MaintenanceError("workplace_import_plan_changed")
            if committed:
                return Cursor(self.source, len(current.manifest))
            try:
                closed = paths.exclude_writer(current.checkpoint())
            except OSError as error:
                raise MaintenanceError("workplace_cutover_unavailable") from error
            original, archive = self._inventory(root, closed)
            if archive != current.archive or original != archive:
                raise MaintenanceError("migration_source_changed")
            with workplace_connection(self.database, self.source, write=True) as con:
                missing = self._inspect(con, current, closed)
                if missing is None:
                    raise MaintenanceError("workplace_cutover_conflict")
                tx = bind_owner(con, self.source, missing)
                cursor = reconcile_import(tx, current, publish=True)
                write_receipt(con, self.source.owner, self._receipt(current))
                if closed != _OwnerFiles.inspect(paths.active) or stored_receipt(
                    con, self.source.owner
                ) != encode(self._receipt(current)):
                    raise MaintenanceError("workplace_cutover_conflict")
                return cursor
