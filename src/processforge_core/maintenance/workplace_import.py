"""Plan and reconcile one owner at a time. Rehearse in a separate registry."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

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
from ..agents.presence import AgentPresenceReader
from ..agents.presence_repository import (
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PRESENCE_TARGET,
    AmbiguousPresence,
    PresenceObservation,
    import_sessions,
    initial_presence,
)
from ..common.ids import safe_id
from ..database import Database, DatabaseError
from ..executions.model import ExecutionError
from ..runtime.execution_admission import ExecutionAdmission
from ..runtime.host_registry import HostRegistry
from ..runtime.state_contracts import (
    Change,
    Cursor,
    CursorExpired,
    ForeignSource,
    Source,
    State,
)
from ..runtime.workplace_read import verify_import_reads
from ..runtime.workplace_state import WorkplaceState, workplace_state
from .contracts import JsonObject, MaintenanceError, MigrationSafety
from .execution_migration import _digest, _hash
from .import_checks import independent_roots, mapping, proven_safety
from .journal_scan import _check_links, _decode, _signature
from .lease_archive import (
    ArchivedLease,
    ClosedLease,
    archive_present,
    publish_archive,
    reconcile_archive,
)
from .workplace_access import WorkplacePermit, admitted_generation
from .workplace_inventory import (
    CURRENT,
    Archive,
    Origin,
    cold_registry,
    isolated_registry_files,
    lease_admission,
    offline_admission,
    owner_inventory,
    published_origin,
    require_offline,
)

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
    archive: Archive = ()
    lease_history: tuple[ArchivedLease, ...] = ()

    def fingerprint(self) -> str:
        """Keep the original v1 message identity stable for exact replays."""
        identity: list[object] = [
            [asdict(r) for r in self.manifest],
            self.safety_generation,
            self.observed_at,
        ]
        if self.archive:
            identity.append(self.archive)
        if self.lease_history:
            identity.append([asdict(entry.proof) for entry in self.lease_history])
        return _hash(identity)

    def checkpoint(self) -> bytes:
        """Bind even an empty import to its owner, store and generation."""
        return _hash([asdict(self.source), self.fingerprint()]).encode("ascii")

    def changes(self) -> tuple[Change, ...]:
        """Address the approved records in source order after admission."""
        fingerprint = self.fingerprint()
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


def _lease_fields(row: JsonObject) -> None:
    """Check the v1 envelope before interpreting access or retaining history."""
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", _text(row["id"])):
        raise ValueError("invalid lease id")
    scope, access = row["scope"], row["access"]
    if not isinstance(scope, dict) or not isinstance(access, dict):
        raise ValueError("missing lease binding")
    for field in ("allowed_files", "allowed_read_files", "forbidden_files"):
        if not isinstance(access[field], list):
            raise ValueError("invalid scope")
        for item in access[field]:
            _text(item)


def _closed_lease(row: JsonObject, raw: bytes, now: int) -> ArchivedLease:
    """Retain a terminal v1 fact without inferring a holder, grant or Work."""
    scope, access = row["scope"], row["access"]
    _text(row["agent_id"])
    fields = {
        "schema_version",
        "id",
        "agent_id",
        "session_id",
        "status",
        "scope",
        "access",
        "issued_at",
        "expires_at",
        "updated_at",
    }
    if (
        row.keys() != fields
        or row["status"] not in ("released", "revoked", "stale")
        or row["id"] != safe_id(row["id"], "lease")
        or scope.keys() != {"project_id", "process_id", "run_id", "task_id"}
        or access.keys()
        != {"capsule", "allowed_files", "allowed_read_files", "forbidden_files"}
        or not all(
            isinstance(value, str)
            for value in (row["session_id"], access["capsule"], *scope.values())
        )
    ):
        raise ValueError("expected a closed v1 lease")
    issued = _second(row["issued_at"])
    expires = _second(row["expires_at"])
    updated = _second(row["updated_at"])
    # A v1 Director tick can mark a negative-TTL grant stale. Preserve the
    # observation literally, without turning that interval into an issuance.
    if not issued <= updated <= now or (
        updated < expires if row["status"] == "stale" else expires <= issued
    ):
        raise ValueError("invalid lease closure")
    proof = ClosedLease(row["id"], row["status"], _digest(raw))
    return ArchivedLease(proof, raw.decode("utf-8"))


def _lease(source: Source, row: JsonObject, now: int) -> State:
    scope, access = row["scope"], row["access"]
    key = lease_key(
        _text(scope["project_id"]),
        _text(scope["process_id"]),
        _text(scope["run_id"]),
        _text(scope["task_id"]),
        _text(row["id"]),
    )
    _text(access["capsule"])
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
    """Preserve v1 timestamps after checking the complete YAML mapping."""
    data = mapping(raw)
    for key in ("issued_at", "updated_at", "expires_at"):
        if isinstance(data.get(key), datetime):
            data[key] = data[key].isoformat()
    return data


def _presence_selection(
    root: Path,
    rows: dict[str, JsonObject],
    records: list[ImportRecord],
    references: dict[str, JsonObject],
) -> list[ImportRecord]:
    """Use the exact reader's order without dropping conflicting historical data."""
    reader = AgentPresenceReader(root)
    groups: dict[tuple[str, ...], list[tuple[int, ImportRecord]]] = {}
    for item in records:
        agent, session = item.state.key.parts
        row = rows[item.name]
        if row.get("project_id") == "" and _second(row["started_at"]) > _second(
            row["last_seen_at"]
        ):
            raise ValueError("session starts after the last observation")
        if safe_id(agent, "agent") != agent:
            raise ValueError("unselectable agent")
        locations = reader.locations(agent, session)
        names = [path.relative_to(root).as_posix() for path in locations]
        rank = names.index(item.name)
        groups.setdefault((agent, session), []).append((rank, item))

    selected = {}
    for key, candidates in groups.items():
        rank, chosen = min(candidates, key=lambda pair: pair[0])
        current = rows[chosen.name]
        for _, other in candidates:
            if other is chosen:
                continue
            prior = rows[other.name]
            if (
                (rank != 0 and prior != current)
                or _second(prior["last_seen_at"]) > _second(current["last_seen_at"])
                or (
                    prior["status"] == "checked_out"
                    and current["status"] != "checked_out"
                )
            ):
                raise ValueError("conflicting historical presence")
        selected[key] = chosen

    for name, reference in references.items():
        project = safe_id(_text(reference["project_id"]), "project")
        pair = (_text(reference["agent_id"]), _text(reference["session_id"]))
        row = rows[selected[pair].name]
        if name != (CURRENT / f"{project}.json").as_posix() or any(
            reference[field] != row.get(field)
            for field in (
                "project_id",
                "process_id",
                "run_id",
                "status",
                "started_at",
                "last_seen_at",
            )
        ):
            raise ValueError("current reference does not match the selected session")
    return sorted(selected.values(), key=lambda record: record.name)


def _manifest(
    source: Source,
    observed_at: int,
    files: dict[str, bytes],
    workplace: Path | None,
    archive_ids: frozenset[str],
) -> tuple[tuple[ImportRecord, ...], dict[str, JsonObject], tuple[ArchivedLease, ...]]:
    result = []
    history = []
    presence = source.owner == PRESENCE_OWNER
    if not isinstance(archive_ids, frozenset) or (
        archive_ids and (workplace is None or source.owner != OWNER)
    ):
        raise MaintenanceError("workplace_import_archive_mismatch")
    convert = _presence if presence else _lease
    rows = {}
    references = {}
    try:
        for name in sorted(files):
            row = _decode(files[name]) if presence else _lease_document(files[name])
            if type(row["schema_version"]) is not int or row["schema_version"] != 1:
                raise ValueError("unsupported document version")
            if not presence:
                _lease_fields(row)
            if workplace is not None:
                if presence:
                    rows[name] = row
                    if Path(name).parent == CURRENT:
                        references[name] = row
                        continue
                elif Path(name).name != f"{safe_id(_text(row['id']), 'lease')}.yaml":
                    raise ValueError("lease filename mismatch")
                elif row["id"] in archive_ids:
                    history.append(_closed_lease(row, files[name], observed_at))
                    continue
                else:
                    rows[name] = row
            state = convert(source, row, observed_at)
            result.append(ImportRecord(name, _digest(files[name]), state))
        if presence and workplace is not None:
            result = _presence_selection(workplace, rows, result, references)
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
    if (
        len(history) != len(archive_ids)
        or {entry.proof.lease_id for entry in history} != archive_ids
    ):
        raise MaintenanceError("workplace_import_archive_mismatch")
    return tuple(result), rows, tuple(history)


def import_root(
    database: Database, source: Source, observed_at: int, *inputs: Path
) -> Path:
    """Check the target and independence of every supplied input."""
    root = Path(database.target.identity.owner_id)
    if (
        source.owner not in (PRESENCE_OWNER, OWNER)
        or type(observed_at) is not int
        or database.target.path != HostRegistry(root).path
        or database.target.identity.scope != "workplace"
    ):
        raise MaintenanceError("workplace_import_target_invalid")
    independent_roots(root, *inputs)
    return root


def approved_plan(
    workplace: Path,
    source: Source,
    documents: Path,
    backup: Path,
    observed_at: int,
    *,
    files: dict[str, bytes],
    archive: Archive,
    origin: Origin | None,
    verify: Callable[[ImportPlan], MigrationSafety | WorkplacePermit],
    archive_ids: frozenset[str] = frozenset(),
) -> ImportPlan:
    """Normalize once and require current independent authority for all rows."""
    manifest, rows, history = _manifest(
        source,
        observed_at,
        files,
        documents if origin is not None else None,
        archive_ids,
    )
    if not manifest and not history and workplace != documents:
        raise MaintenanceError("workplace_import_empty")
    candidate = ImportPlan(
        workplace,
        source,
        documents,
        backup,
        observed_at,
        manifest,
        "",
        archive,
        history,
    )
    approval = verify(candidate)
    proof = approval.safety if isinstance(approval, WorkplacePermit) else approval
    if not isinstance(proof, MigrationSafety) or not proven_safety(proof):
        raise MaintenanceError("workplace_import_not_admitted")
    generation = proof.generation
    if origin is not None:
        if not isinstance(approval, WorkplacePermit):
            raise MaintenanceError("workplace_import_not_admitted")
        # The verifier ran outside Core. Check both cold paths again before
        # reading any Ledger evidence through SQLite.
        require_offline(documents)
        require_offline(backup)
        isolated_registry_files(documents, rollback=True)
        isolated_registry_files(backup, rollback=True)
        if workplace != documents:
            if (
                type(approval.source) is not Source
                or type(approval.source.generation) is not int
            ):
                raise MaintenanceError("workplace_import_not_admitted")
            isolated_registry_files(workplace, rollback=True)
        generation = admitted_generation(approval, candidate, origin, rows)
    elif isinstance(approval, WorkplacePermit):
        raise MaintenanceError("workplace_import_not_admitted")
    return replace(candidate, safety_generation=generation)


def _reconcile_rows(tx: WorkplaceState, changes: tuple[Change, ...]) -> None:
    """Require the exact complete snapshot, ordered facts and projections."""
    size = len(changes)
    snapshot = tx.snapshot()
    facts = tx.changes(Cursor(tx.source, 0), size + 1)
    if (
        snapshot.cursor.position != size
        or tuple(f.change for f in facts) != changes
        or set(snapshot.states) != {f.state for f in facts}
        or (changes and tx.pending(changes[0].target, size + 1) != facts)
        or not tx.matches_initial_rows(size)
    ):
        raise MaintenanceError("workplace_import_conflict")
    if tx.source.owner == PRESENCE_OWNER:
        if not import_sessions(tx, facts, create=False):
            raise MaintenanceError("workplace_import_session_conflict")


def _publish_rows(tx: WorkplaceState, changes: tuple[Change, ...]) -> None:
    """Publish the live projection only into a fresh binding."""
    if not tx.matches_initial_rows(0) or tx.snapshot().cursor.position != 0:
        raise MaintenanceError("workplace_import_conflict")
    written = tuple(tx.apply(change) for change in changes)
    if tx.source.owner == PRESENCE_OWNER and not import_sessions(
        tx, written, create=True
    ):
        raise MaintenanceError("workplace_import_session_conflict")


def reconcile_import(
    tx: WorkplaceState, plan: ImportPlan, *, publish: bool = False
) -> Cursor:
    """Verify both parts in one transaction on initial publication and replay."""
    changes = plan.changes()
    if publish:
        _publish_rows(tx, changes)
    if tx.source.owner == OWNER:
        checkpoint = plan.checkpoint() if plan.lease_history else b""
        if publish:
            publish_archive(tx.connection, plan.lease_history, checkpoint)
        reconcile_archive(tx.connection, plan.lease_history, checkpoint)
    _reconcile_rows(tx, changes)
    return Cursor(tx.source, len(changes))


@dataclass(frozen=True)
class WorkplaceImport:
    """Import one bounded export under a trusted, external maintenance freeze.

    A native import requires a fresh WorkplacePermit independent of the input.
    A flat laboratory export takes MigrationSafety from its trusted verifier.
    The host must prevent all writers (including old clients) from starting
    through return. It owns the attempt history outside the restore. After
    an uncertain outcome only inspect the original plan under fresh admission.
    """

    database: Database
    source: Source
    documents: Path
    backup: Path
    observed_at: int
    verify: Callable[[ImportPlan], MigrationSafety | WorkplacePermit]
    layout: Literal["flat", "workplace"] = "flat"
    archive_ids: frozenset[str] = frozenset()

    def _root(self) -> Path:
        if self.layout not in ("flat", "workplace"):
            raise MaintenanceError("workplace_import_target_invalid")
        if self.layout == "workplace" and (
            type(self.source) is not Source
            or type(self.source.generation) is not int
            or not 1 <= self.source.generation < 2**63
            or type(self.observed_at) is not int
            or (self.source.owner == OWNER and not -(2**63) <= self.observed_at < 2**63)
        ):
            raise MaintenanceError("workplace_import_target_invalid")
        return import_root(
            self.database, self.source, self.observed_at, self.documents, self.backup
        )

    @contextmanager
    def _admission(self, root: Path) -> Iterator[None]:
        if self.layout == "flat":
            with ExecutionAdmission().workplace(root):
                yield
            return

        guard = (
            lease_admission(self.documents)
            if self.source.owner == OWNER
            else nullcontext()
        )
        entered = False
        primary: BaseException | None = None
        try:
            with offline_admission(self.documents, root), guard:
                entered = True
                try:
                    yield
                except BaseException as error:
                    primary = error
                    raise
        except Exception as error:
            if error is primary:
                raise
            if not entered:
                if isinstance(error, (ExecutionError, OSError)):
                    raise MaintenanceError("workplace_import_not_admitted") from error
                raise
            if primary is not None:
                primary.add_note(
                    f"workplace_import_release_failed:{type(error).__name__}"
                )
                raise primary
            raise MaintenanceError("workplace_import_release_failed") from error

    def _archive(self, files: dict[str, bytes] | None = None) -> tuple[Archive, Origin]:
        require_offline(self.backup)
        presence = self.source.owner == PRESENCE_OWNER
        registry = cold_registry(self.documents, rollback=True)
        backup = cold_registry(self.backup, rollback=True)
        origin = published_origin(self.documents, self.source.database_uuid)
        records = owner_inventory(
            self.documents, presence=presence, locked=not presence, documents=files
        )
        copied = owner_inventory(self.backup, presence=presence)
        if not records or not copied:
            raise MaintenanceError("workplace_import_empty")
        if registry != backup or records != copied:
            raise MaintenanceError("workplace_import_backup_mismatch")
        return registry + records, origin

    def _prepare(self, root: Path) -> ImportPlan:
        suffix = ".json" if self.source.owner == PRESENCE_OWNER else ".yaml"
        archive: Archive = ()
        origin = None
        files: dict[str, bytes] = {}
        if self.layout == "workplace":
            archive, origin = self._archive(files)
        else:
            files = _files(self.documents, suffix)
            if files != _files(self.backup, suffix):
                raise MaintenanceError("workplace_import_backup_mismatch")
        plan = approved_plan(
            root,
            self.source,
            self.documents,
            self.backup,
            self.observed_at,
            files=files,
            archive=archive,
            origin=origin,
            verify=self.verify,
            archive_ids=self.archive_ids,
        )
        if origin is not None:
            require_offline(self.documents)
            require_offline(root)
            if self._root() != root or (archive, origin) != self._archive():
                raise MaintenanceError("migration_source_changed")
        elif files != _files(self.documents, suffix) or files != _files(
            self.backup, suffix
        ):
            raise MaintenanceError("migration_source_changed")
        return plan

    def _destination(
        self, root: Path, *, write: bool = False
    ) -> AbstractContextManager[WorkplaceState]:
        """Check the target under admission, including after external approval."""
        if self.layout == "workplace":
            isolated_registry_files(root, rollback=True)
        schemas = (PRESENCE_SCHEMA,) if self.source.owner == PRESENCE_OWNER else ()
        return workplace_state(self.database, self.source, write=write, schemas=schemas)

    def plan(self) -> ImportPlan:
        """Validate both copies and the selected store without writing SQL."""
        root = self._root()
        with self._admission(root):
            with self._destination(root):
                pass
            return self._prepare(root)

    def _checked_plan(self, root: Path, plan: ImportPlan) -> ImportPlan:
        current = self._prepare(root)
        if plan != current:
            raise MaintenanceError("workplace_import_plan_changed")
        # State is a transport value. Its normal equality admits True == 1
        # and 1.0 == 1. Check the original numeric inputs and sealed identity.
        if self.layout == "workplace" and (
            type(plan) is not ImportPlan
            or type(plan.source) is not Source
            or type(plan.source.generation) is not int
            or type(plan.observed_at) is not int
            or any(
                type(item) is not ImportRecord
                or type(item.state) is not State
                or type(item.state.revision) is not int
                or (
                    item.state.due_at is not None and type(item.state.due_at) is not int
                )
                for item in plan.manifest
            )
            or plan.checkpoint() != current.checkpoint()
        ):
            raise MaintenanceError("workplace_import_plan_changed")
        return current

    def _reconcile_destination(
        self, tx: WorkplaceState, current: ImportPlan, *, publish: bool
    ) -> Cursor:
        # The input limits do not bound an existing destination. Check live
        # rows before snapshot(), even for an archive-only plan at position zero.
        if (
            self.layout == "workplace"
            and not publish
            and not tx.matches_initial_rows(len(current.manifest))
        ):
            raise MaintenanceError("workplace_import_conflict")
        return reconcile_import(tx, current, publish=publish)

    def _commit(self, root: Path, current: ImportPlan) -> Cursor:
        leaving = False
        try:
            with self._destination(root, write=True) as tx:
                fresh = tx.matches_initial_rows(0) and not (
                    self.source.owner == OWNER and archive_present(tx.connection)
                )
                written = self._reconcile_destination(tx, current, publish=fresh)
                leaving = True
        except Exception as error:
            if not leaving or self.layout == "flat":
                raise
            # COMMIT and closing its connection share a context boundary.
            raise MaintenanceError("workplace_import_commit_unconfirmed") from error
        return written

    def _readback(self, root: Path, current: ImportPlan, reference: Cursor) -> Cursor:
        """Check the committed cursor or the original recovery plan read-only."""
        expected = Cursor(current.source, len(current.manifest))
        try:
            for workplace in (self.documents, root):
                require_offline(workplace)
                if not ExecutionAdmission.held(None, workplace):
                    raise MaintenanceError("workplace_import_not_admitted")
            with self._destination(root, write=False) as tx:
                observed = self._reconcile_destination(tx, current, publish=False)
                if reference != expected or observed != expected:
                    raise MaintenanceError("workplace_import_conflict")
                verify_import_reads(
                    self.database,
                    current.source,
                    tx=tx,
                    states=tuple(item.state for item in current.manifest),
                    now=current.observed_at,
                )
        except Exception as error:
            if isinstance(error, MaintenanceError):
                conflict = error.code.endswith("_conflict")
            elif isinstance(error, DatabaseError):
                conflict = error.code in ("database_corrupt", "database_foreign")
            else:
                conflict = isinstance(
                    error,
                    (AmbiguousPresence, CursorExpired, ForeignSource, LeaseDenied),
                )
            if conflict:
                raise MaintenanceError("workplace_import_readback_conflict") from error
            raise MaintenanceError("workplace_import_readback_unconfirmed") from error
        return observed

    def inspect(self, plan: ImportPlan) -> Cursor:
        """Recover a lost reply. Even an entirely empty restore cannot publish."""
        if self.layout != "workplace":
            raise MaintenanceError("workplace_import_target_invalid")
        root = self._root()
        with self._admission(root):
            current = self._checked_plan(root, plan)
            requested = Cursor(plan.source, len(plan.manifest))
            observed = self._readback(root, current, requested)
        return observed

    def apply(self, plan: ImportPlan) -> Cursor:
        """Publish or check a known replay. Use inspect after an unknown outcome."""
        root = self._root()
        with self._admission(root):
            current = self._checked_plan(root, plan)
            written = self._commit(root, current)
            if self.layout == "workplace":
                self._readback(root, current, written)
        return written
