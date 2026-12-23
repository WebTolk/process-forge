"""Rehearse one frozen v1 snapshot in a separate, prepared Host registry."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

import yaml

from ..agents.director_leases import (
    DELIVERY_TARGET,
    OWNER,
    Lease,
    LeaseDenied,
    LeaseHolder,
    LeaseStatus,
    initial_lease,
    lease_key,
)
from ..agents.presence_repository import (
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    PresenceObservation,
    import_sessions,
    initial_presence,
)
from ..database import Database, SchemaDefinition
from ..runtime.execution_admission import ExecutionAdmission
from ..runtime.host_registry import HostRegistry
from ..runtime.state_contracts import Change, Cursor, Source, State
from ..runtime.workplace_state import WorkplaceState, workplace_state
from .contracts import JsonObject, MaintenanceError, MigrationSafety
from .execution_migration import _digest, _hash
from .journal_scan import _check_links, _decode, _signature

MAX_RECORDS = 1000


@dataclass(frozen=True)
class ImportRecord:
    """Keep the original file digest and its exact first state together."""

    name: str
    sha256: str
    state: State


@dataclass(frozen=True)
class ImportPlan:
    """Bind the host's approval to exact roots, bytes and a destination stream."""

    workplace: Path
    source: Source
    documents: Path
    backup: Path
    observed_at: int
    manifest: tuple[ImportRecord, ...]
    safety_generation: str

    def changes(self) -> tuple[Change, ...]:
        """Address the approved records in source order after admission."""
        fingerprint = _hash(
            [
                [asdict(r) for r in self.manifest],
                self.safety_generation,
                self.observed_at,
            ]
        )
        target = (
            PRESENCE_TARGET if self.source.owner == PRESENCE_OWNER else DELIVERY_TARGET
        )
        return tuple(
            Change(
                self.source,
                item.state.key,
                0,
                f"import-v1/{fingerprint}/{position}",
                item.state.value,
                item.state.due_at,
                target,
            )
            for position, item in enumerate(self.manifest, 1)
        )


def _files(root: Path, suffix: str) -> dict[str, bytes]:
    """Inventory a dedicated export directory, refusing partial enumeration."""
    records: dict[str, bytes] = {}
    try:
        for path in root.iterdir():
            _check_links(path, "migration_source_symlink")
            if path.suffix != suffix or len(records) >= MAX_RECORDS:
                raise MaintenanceError("workplace_import_inventory_invalid")
            before = _signature(path)
            if path.stat().st_nlink != 1 or before[2] > 65536:
                raise MaintenanceError("workplace_import_file_invalid")
            records[path.name] = path.read_bytes()
            if _signature(path) != before:
                raise MaintenanceError("migration_source_changed")
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error
    if not records:
        raise MaintenanceError("workplace_import_empty")
    return records


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing text")
    return value


def _second(value: object) -> int:
    stamp = datetime.fromisoformat(_text(value))
    if stamp.tzinfo is None or stamp.microsecond:
        raise ValueError("expected exact seconds with a UTC offset")
    return int(stamp.timestamp())


def _presence(source: Source, row: JsonObject, now: int) -> State:
    for field in ("roles", "capabilities"):
        if not isinstance(row[field], list) or not all(
            isinstance(item, str) for item in row[field]
        ):
            raise ValueError("invalid presence metadata")
    if not all(
        isinstance(row.get(field, ""), str) for field in ("run_id", "process_id")
    ):
        raise ValueError("invalid presence scope")
    seen = _second(row["last_seen_at"])
    ttl = row["heartbeat_ttl_seconds"]
    status = row["status"]
    if "finished_at" in row and (
        status != "checked_out" or _second(row["finished_at"]) > now
    ):
        raise ValueError("inconsistent session completion")
    if (
        status not in ("online", "stale", "checked_out")
        or type(ttl) is not int
        or ttl <= 0
        or seen > now
        or seen + ttl >= 2**63
        or (status == "stale" and seen + ttl > now)
    ):
        raise ValueError("inconsistent observation")
    project, task = row.get("project_id", ""), row.get("task_id", "")
    return initial_presence(
        source,
        _text(row["agent_id"]),
        _text(row["session_id"]),
        PresenceObservation(
            1,
            None if project == "" else _text(project),
            "v1_snapshot",
            seen,
            None if task == "" else _text(task),
        ),
        None if status == "checked_out" else seen + ttl,
    )


def _lease(source: Source, row: JsonObject, now: int) -> State:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", _text(row["id"])):
        raise ValueError("invalid lease id")
    scope, access = row["scope"], row["access"]
    if not isinstance(scope, dict) or not isinstance(access, dict):
        raise ValueError("missing lease binding")
    key = lease_key(
        _text(scope["project_id"]),
        _text(scope["process_id"]),
        _text(scope["run_id"]),
        _text(scope["task_id"]),
        _text(row["id"]),
    )
    _text(access["capsule"])
    for field in ("allowed_files", "allowed_read_files", "forbidden_files"):
        if not isinstance(access[field], list):
            raise ValueError("invalid scope")
        for item in access[field]:
            _text(item)
    holder = LeaseHolder(
        _text(row["agent_id"]), _text(row["session_id"]), _hash(access)
    )
    status = (
        LeaseStatus.EXPIRED if row["status"] == "stale" else LeaseStatus(row["status"])
    )
    issued = _second(row["issued_at"])
    updated = _second(
        row.get("updated_at", row["issued_at"])
        if status is LeaseStatus.ACTIVE
        else row["updated_at"]
    )
    if updated > now:
        raise ValueError("future lease")
    return initial_lease(
        Lease(
            source,
            key,
            holder,
            1,
            1,
            status,
            issued,
            _second(row["expires_at"]),
            updated,
        )
    )


def _lease_document(raw: bytes) -> JsonObject:
    """Reject duplicate fields and aliases before interpreting a v1 ACL."""
    text = raw.decode("utf8")
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.AliasEvent):
            raise ValueError("unexpected alias")
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("expected a lease mapping")
    for mapping in (
        node,
        *(v for _, v in node.value if isinstance(v, yaml.MappingNode)),
    ):
        names = [k.value for k, _ in mapping.value]
        if len(set(names)) != len(names) or "<<" in names:
            raise ValueError("ambiguous lease")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("invalid lease")
    for key in ("issued_at", "updated_at", "expires_at"):
        if isinstance(data.get(key), datetime):
            data[key] = data[key].isoformat()
    return data


def _manifest(
    source: Source, observed_at: int, files: dict[str, bytes]
) -> tuple[ImportRecord, ...]:
    result = []
    presence = source.owner == PRESENCE_OWNER
    convert = _presence if presence else _lease
    for name in sorted(files):
        try:
            row = _decode(files[name]) if presence else _lease_document(files[name])
            if type(row["schema_version"]) is not int or row["schema_version"] != 1:
                raise ValueError("unsupported document version")
            state = convert(source, row, observed_at)
            result.append(ImportRecord(name, _digest(files[name]), state))
        except (
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            RecursionError,
            yaml.YAMLError,
            LeaseDenied,
        ) as error:
            raise MaintenanceError("workplace_import_record_invalid") from error
    if len({item.state.key for item in result}) != len(result):
        raise MaintenanceError("workplace_import_duplicate_key")
    return tuple(result)


def _reconcile(tx: WorkplaceState, changes: tuple[Change, ...]) -> None:
    size = len(changes)
    snapshot = tx.snapshot()
    facts = tx.changes(Cursor(tx.source, 0), size + 1)
    if (
        snapshot.cursor.position != size
        or tuple(f.change for f in facts) != changes
        or set(snapshot.states) != {f.state for f in facts}
        or tx.pending(changes[0].target, size + 1) != facts
        or not tx.matches_initial_rows(size)
    ):
        raise MaintenanceError("workplace_import_conflict")
    if tx.source.owner == PRESENCE_OWNER:
        if not import_sessions(tx, facts, create=False):
            raise MaintenanceError("workplace_import_session_conflict")


@dataclass(frozen=True)
class WorkplaceImport:
    """Import one bounded export under a trusted, external maintenance freeze.

    The verifier must cover the exact isolated target, export and backup,
    exclusive writer fence and authorization of every document in the manifest.
    The host must keep that fence until return, including across SQL commit.
    """

    database: Database
    source: Source
    documents: Path
    backup: Path
    observed_at: int
    verify: Callable[[ImportPlan], MigrationSafety]

    def _root(self) -> Path:
        root = Path(self.database.target.identity.owner_id)
        if (
            self.source.owner not in (PRESENCE_OWNER, OWNER)
            or type(self.observed_at) is not int
            or self.database.target.path != HostRegistry(root).path
            or self.database.target.identity.scope != "workplace"
        ):
            raise MaintenanceError("workplace_import_target_invalid")
        roots = (root, self.documents, self.backup)
        for directory in roots:
            if not directory.is_absolute() or ".." in directory.parts:
                raise MaintenanceError("workplace_import_path_invalid")
            _check_links(directory, "migration_source_symlink")
        try:
            if any(not directory.stat().st_ino for directory in roots):
                raise MaintenanceError("workplace_import_identity_unknown")
            overlap = any(
                left.samefile(parent)
                for i, left in enumerate(roots)
                for j, right in enumerate(roots)
                if i != j
                for parent in (right, *right.parents)
            )
        except OSError as error:
            raise MaintenanceError("migration_source_unavailable") from error
        if overlap:
            raise MaintenanceError("workplace_import_overlap")
        return root

    def _prepare(self, root: Path) -> ImportPlan:
        suffix = ".json" if self.source.owner == PRESENCE_OWNER else ".yaml"
        files = _files(self.documents, suffix)
        if files != _files(self.backup, suffix):
            raise MaintenanceError("workplace_import_backup_mismatch")
        manifest = _manifest(self.source, self.observed_at, files)
        candidate = ImportPlan(
            root,
            self.source,
            self.documents,
            self.backup,
            self.observed_at,
            manifest,
            "",
        )
        proof = self.verify(candidate)
        if (
            not isinstance(proof, MigrationSafety)
            or proof.state != "proven"
            or not isinstance(proof.generation, str)
            or not proof.generation.strip()
            or type(proof.evidence) is not tuple
            or not proof.evidence
            or not all(isinstance(s, str) and s.strip() for s in proof.evidence)
        ):
            raise MaintenanceError("workplace_import_not_admitted")
        plan = replace(candidate, safety_generation=proof.generation)
        if files != _files(self.documents, suffix) or files != _files(
            self.backup, suffix
        ):
            raise MaintenanceError("migration_source_changed")
        return plan

    @property
    def _schemas(self) -> tuple[SchemaDefinition, ...]:
        return (PRESENCE_SCHEMA,) if self.source.owner == PRESENCE_OWNER else ()

    def plan(self) -> ImportPlan:
        """Validate both copies and the selected store without writing SQL."""
        root = self._root()
        with ExecutionAdmission().workplace(root):
            with workplace_state(self.database, self.source, schemas=self._schemas):
                pass
            return self._prepare(root)

    def apply(self, plan: ImportPlan) -> Cursor:
        """Require a fresh destination or an exact, intact committed replay."""
        root = self._root()
        with ExecutionAdmission().workplace(root):
            current = self._prepare(root)
            if plan != current:
                raise MaintenanceError("workplace_import_plan_changed")
            changes = current.changes()
            with workplace_state(
                self.database, self.source, write=True, schemas=self._schemas
            ) as tx:
                if tx.matches_initial_rows(0):
                    if tx.snapshot().cursor.position != 0:
                        raise MaintenanceError("workplace_import_conflict")
                    written = tuple(tx.apply(change) for change in changes)
                    if self.source.owner == PRESENCE_OWNER and not import_sessions(
                        tx, written, create=True
                    ):
                        raise MaintenanceError("workplace_import_session_conflict")
                elif not tx.matches_initial_rows(len(changes)):
                    raise MaintenanceError("workplace_import_conflict")
                _reconcile(tx, changes)
                return Cursor(self.source, len(changes))
