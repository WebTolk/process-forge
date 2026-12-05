"""Lossless Work journal import and indexed discovery in the bound project database."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from heapq import merge
from pathlib import Path
from typing import Any, Literal

from ..common.request_scope import safe_load
from ..common.yaml_io import yaml_file_bytes
from ..database import Database, SchemaManager, SqlSession, SqlStatement
from ..database.contracts import SqlRow
from ..runtime.execution_admission import registry_file_lock
from .history_changes import (
    _safe,
    assignment_stamp,
    changed_files,
    directory_entry,
    entries,
    history_root,
    publication_key,
    source_signature,
    stamp_matches,
    write_stamp,
)
from .history_schema import (
    HISTORY_SCHEMA,
    HISTORY_SCHEMAS,
    admission_history_ready,
    readmission_sources_ready,
    retirements_ready,
    stage_readmission,
)
from .projection import HISTORICAL_STATUSES
from .selection_contract import SelectionError, normalize_objective
from .start_intent import StartIntentError, owns_publication


def _source(raw: bytes) -> dict[str, Any]:
    try:
        value = safe_load(raw.decode("utf-8-sig"))
    except ModuleNotFoundError:
        raise
    except Exception as error:
        # Match the document reader's parser boundary, without exposing journal contents.
        raise StartIntentError("work_history_source_invalid") from error
    if not isinstance(value, dict) or not value or "__yaml_error__" in value:
        raise StartIntentError("work_history_source_invalid")
    return value


def _read_source(path: Path) -> tuple[bytes, str, dict[str, Any]]:
    signature = source_signature(path)
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise StartIntentError("work_history_source_unavailable") from error
    if source_signature(path) != signature:
        raise StartIntentError("work_history_source_changed")
    return raw, signature, _source(raw)


def flush_history(project: Path, flow: Path) -> None:
    catalog = WorkHistoryCatalog.published(project, flow)
    if catalog is not None:
        catalog.synchronize()


def archived_terminal(
    project: Path, flow: Path, kind: str, identifier: str
) -> dict[str, Any]:
    """Recover a missing historical projection without inventing a live owner."""
    catalog = WorkHistoryCatalog.published(project, flow)
    if catalog is None:
        return {}
    with catalog.snapshot() as snapshot:
        value = (
            snapshot.load_run(identifier)
            if kind == "run"
            else snapshot.load_assignment(identifier)
        )
    return (
        value
        if value.get("status") in {"done", "completed", "cancelled", "failed"}
        else {}
    )


def _document(row: SqlRow) -> dict[str, Any]:
    raw = row["source"]
    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != row["digest"]:
        raise StartIntentError("work_history_integrity_failed")
    return _source(raw)


def _legacy_write_time(marker_ns: int) -> str:
    return datetime.fromtimestamp(marker_ns // 1_000_000_000, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


@dataclass(frozen=True)
class HistorySnapshot:
    sql: SqlSession
    flow: Path
    objective: str | None
    changed: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    def runs(self) -> Iterator[tuple[Path, dict[str, Any]]]:
        query = "SELECT r.id,r.source,r.digest FROM journal_runs r"
        if self.objective is None:
            statement = SqlStatement(query + " ORDER BY r.id")
        else:
            goal = normalize_objective(self.objective)
            statement = SqlStatement(
                query
                + """ WHERE r.id IN (
                    SELECT m.run_id FROM journal_assignments a JOIN journal_members m
                    ON m.assignment_id=a.id WHERE a.objective=?
                    UNION SELECT id FROM journal_runs WHERE objective=?
                ) ORDER BY r.id""",
                (goal, goal),
            )
        extra = {identifier for kind, identifier in self.changed if kind == "run"}
        for kind, task in self.changed:
            if kind == "assignment":
                with self.sql.stream(
                    SqlStatement(
                        "SELECT run_id FROM journal_members WHERE assignment_id=?",
                        (task,),
                    )
                ) as members:
                    extra.update(str(member["run_id"]) for member in members)
        with self.sql.stream(statement) as rows:
            archived = ((str(row["id"]), row) for row in rows if row["id"] not in extra)
            modified = ((run_id, None) for run_id in sorted(extra))
            for run_id, row in merge(archived, modified, key=lambda pair: pair[0]):
                value = self.load_run(run_id) if row is None else _document(row)
                if value:
                    yield self.flow / "runs" / run_id / "run.yaml", value

    def members(self, run_id: str, run: dict[str, Any]) -> list[dict[str, Any]]:
        entries = run.get("tasks", [])
        if not isinstance(entries, list):
            return []
        if self.objective is None or ("run", run_id) in self.changed:
            return entries
        goal = normalize_objective(self.objective)
        run_goal = normalize_objective(str(run.get("objective") or ""))
        statement = SqlStatement(
            """SELECT m.ordinal FROM journal_assignments a JOIN journal_members m
               ON m.assignment_id=a.id WHERE a.objective=? AND m.run_id=?
               UNION SELECT m.ordinal FROM journal_members m LEFT JOIN journal_assignments a
               ON a.id=m.assignment_id WHERE ?=? AND m.run_id=? AND coalesce(a.objective,'')=''
               ORDER BY ordinal""",
            (goal, run_id, goal, run_goal, run_id),
        )
        with self.sql.stream(statement) as rows:
            ordinals = {
                int(row["ordinal"]) for row in rows if isinstance(row["ordinal"], int)
            }
        if self.changed:
            ordinals.update(
                i
                for i, entry in enumerate(entries)
                if isinstance(entry, dict)
                and ("assignment", entry.get("id")) in self.changed
            )
        if any(i < 0 or i >= len(entries) for i in ordinals):
            raise StartIntentError("work_history_integrity_failed")
        return [entries[i] for i in sorted(ordinals)]

    def assignment_exists(self, assignment_id: str) -> bool:
        return ("assignment", assignment_id) in self.changed or self.sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM journal_assignments WHERE id=?", (assignment_id,)
            )
        ) is not None

    def assignment(self, assignment_id: str) -> dict[str, Any]:
        return self.load_assignment(assignment_id)

    def load_assignment(self, assignment_id: str) -> dict[str, Any]:
        if ("assignment", assignment_id) in self.changed:
            return self.changed["assignment", assignment_id]
        row = self.sql.fetch_one(
            SqlStatement(
                "SELECT source,digest FROM journal_assignments WHERE id=?",
                (assignment_id,),
            )
        )
        return _document(row) if row is not None else {}

    def load_run(self, run_id: str) -> dict[str, Any]:
        if ("run", run_id) in self.changed:
            return self.changed["run", run_id]
        row = self.sql.fetch_one(
            SqlStatement("SELECT source,digest FROM journal_runs WHERE id=?", (run_id,))
        )
        return _document(row) if row is not None else {}


@dataclass(frozen=True)
class WorkHistoryCatalog:
    database: Database
    flow: Path

    @classmethod
    def published(cls, project: Path, flow: Path) -> WorkHistoryCatalog | None:
        if not (history_root(flow) / "ready").is_file():
            return None
        from .start_store import StartStore

        store = StartStore.open(project)
        if store.flow != flow or not store.ready():
            raise StartIntentError("work_history_store_mismatch")
        return cls(store.database, flow)

    @property
    def root(self) -> Path:
        return history_root(self.flow)

    def _pending(self) -> list[tuple[str, Path]]:
        return [
            (kind, path)
            for kind in ("run", "assignment")
            for path in entries(self.root / kind)
        ]

    def _ready(self, sql: SqlSession) -> bool:
        row = sql.fetch_one(
            SqlStatement(
                "SELECT project_id FROM journal_history_state WHERE singleton=1"
            )
        )
        if (
            row is not None
            and row["project_id"] != self.database.target.identity.owner_id
        ):
            raise StartIntentError("work_history_store_mismatch")
        return row is not None

    def _schema_state(self) -> str:
        manager = SchemaManager()
        state = manager.inspect(self.database, HISTORY_SCHEMAS).state
        if (
            state != "ready"
            and _safe(self.root / "ready").exists()
            and manager.inspect(self.database, (HISTORY_SCHEMA,)).state != "ready"
        ):
            raise StartIntentError("work_history_store_mismatch")
        return state

    def status(self) -> dict[str, Any]:
        state = self._schema_state()
        if state != "ready":
            return {"status": state}
        with self.database.read() as sql:
            if (
                not self._ready(sql)
                or not self._tracking_ready(sql)
                or not admission_history_ready(sql)
            ):
                return {"status": "migration_required"}
            counts = sql.fetch_one(
                SqlStatement(
                    """SELECT (SELECT count(*) FROM journal_runs) AS runs,
                (SELECT count(*) FROM journal_assignments) AS assignments,
                (SELECT count(*) FROM journal_members) AS members"""
                )
            )
            assert counts is not None
            pending = {(kind, path.name) for kind, path in self._pending()}
            discovery = (self.root / "discover").exists() or not stamp_matches(
                self.root, self.flow
            )
            pending.update(
                ("assignment", path.stem)
                for path in self._changed_assignments(sql, discover=discovery)
            )
            return {
                "status": "ready",
                "runs": counts["runs"],
                "assignments": counts["assignments"],
                "members": counts["members"],
                "pending_documents": len(pending),
            }

    def synchronize(
        self,
        *,
        rescan: bool = False,
        mode: Literal["changes", "admission", "publication"] = "changes",
    ) -> None:
        if self._schema_state() != "ready":
            SchemaManager().apply(self.database, HISTORY_SCHEMAS)
        _safe(self.root).mkdir(exist_ok=True)
        discover = self.root / "discover"
        with self.database.read() as sql:
            if (
                self._ready(sql)
                and self._tracking_ready(sql)
                and admission_history_ready(sql)
                and (self.root / "ready").is_file()
                and not rescan
                and not self._pending()
                and (
                    mode == "publication"
                    or (
                        not discover.exists()
                        and stamp_matches(self.root, self.flow)
                        and not self._changed_assignments(
                            sql, discover=mode == "admission"
                        )
                        and stamp_matches(self.root, self.flow)
                    )
                )
            ):
                return
        # Event publication takes the database writer before writing Work files.
        # Take locks in the same order. Keep the file lock until after SQL commit,
        # so a later invalidation cannot be cleared with the previous generation.
        with ExitStack() as locks:
            with self.database.transaction() as sql:
                locks.enter_context(
                    registry_file_lock(self.root / "publication", stale_after_seconds=0)
                )
                ready = self._ready(sql)
                if not ready:
                    populated = sql.fetch_one(
                        SqlStatement(
                            "SELECT 1 FROM journal_runs UNION ALL SELECT 1 FROM journal_assignments LIMIT 1"
                        )
                    )
                    if _safe(self.root / "ready").exists() or populated is not None:
                        raise StartIntentError("work_history_store_mismatch")
                pending = self._pending()
                observed = assignment_stamp(self.flow)
                seed_retirements = not retirements_ready(sql)
                seed_readmissions = not readmission_sources_ready(sql)
                if seed_retirements:
                    # Preserve the last archived status before newer YAML is read.
                    self._backfill_retirements(sql)
                if seed_readmissions:
                    self._recover_archived_readmissions(sql, pending)
                reimport = not ready or rescan or not self._tracking_ready(sql)
                reconciled = reimport or mode != "publication"
                if reimport:
                    self._import_all(sql)
                    sql.execute(
                        SqlStatement(
                            "INSERT OR IGNORE INTO journal_file_tracking_state VALUES(1)"
                        )
                    )
                else:
                    for kind, marker in pending:
                        _safe(marker)
                        path = self._path(kind, marker.name)
                        if source_signature(path, optional=True):
                            self._archive(sql, kind, path)
                    if reconciled:
                        discovery = (
                            mode == "admission"
                            or discover.exists()
                            or not stamp_matches(self.root, self.flow)
                        )
                        self._refresh_external(sql, discovery=discovery)
                if reconciled and observed != assignment_stamp(self.flow):
                    raise StartIntentError("work_history_source_changed")
                if seed_readmissions or seed_retirements:
                    self._backfill_terminal_members(sql)
                if seed_readmissions:
                    sql.execute(
                        SqlStatement(
                            "INSERT INTO journal_provisional_file_state VALUES(1)"
                        )
                    )
                    sql.execute(
                        SqlStatement(
                            "INSERT OR IGNORE INTO journal_readmission_source_state VALUES(1)"
                        )
                    )
                    sql.execute(
                        SqlStatement(
                            "INSERT OR IGNORE INTO journal_readmission_state VALUES(1)"
                        )
                    )
                if seed_retirements:
                    sql.execute(
                        SqlStatement("INSERT INTO journal_retirement_state VALUES(1)")
                    )
                if not ready:
                    sql.execute(
                        SqlStatement(
                            "INSERT INTO journal_history_state VALUES(1,?)",
                            (self.database.target.identity.owner_id,),
                        )
                    )
            for _, marker in pending:
                marker.unlink(missing_ok=True)
            if reconciled:
                _safe(discover).unlink(missing_ok=True)
                write_stamp(self.root, observed)
            _safe(self.root / "ready").touch()

    def _path(self, kind: str, identifier: str) -> Path:
        if kind == "run":
            return self.flow / "runs" / identifier / "run.yaml"
        return self.flow / "assignments" / (identifier + ".yaml")

    def _import_all(self, sql: SqlSession) -> None:
        for directory in entries(self.flow / "runs"):
            if directory_entry(directory):
                path = directory / "run.yaml"
                if path in entries(directory, optional=False):
                    self._archive(sql, "run", path)
        for path in entries(self.flow / "assignments"):
            if path.match("*.yaml"):
                self._archive(sql, "assignment", path)
        missing = sql.fetch_one(
            SqlStatement(
                """SELECT 1 FROM journal_runs r JOIN journal_members m ON m.run_id=r.id
               LEFT JOIN journal_assignments a ON a.id=m.assignment_id
               WHERE r.status IN ('completed','done','cancelled','failed')
               AND (a.id IS NULL OR (a.run_id<>'' AND a.run_id<>r.id)) LIMIT 1"""
            )
        )
        if missing is not None:
            raise StartIntentError("work_history_members_invalid")

    @staticmethod
    def _tracking_ready(sql: SqlSession) -> bool:
        return (
            sql.fetch_one(SqlStatement("SELECT 1 FROM journal_file_tracking_state"))
            is not None
        )

    def _backfill_retirements(self, sql: SqlSession) -> None:
        statuses = tuple(sorted(HISTORICAL_STATUSES))
        slots = ",".join("?" for _ in statuses)
        with sql.stream(
            SqlStatement(
                f"SELECT id,run_id,source,digest FROM journal_assignments WHERE status IN ({slots})",
                statuses,
            )
        ) as rows:
            for row in rows:
                self._record_retirement(
                    sql, str(row["id"]), str(row["run_id"]), _document(row)
                )

    def _recover_archived_readmissions(
        self, sql: SqlSession, pending: list[tuple[str, Path]]
    ) -> None:
        """Recover pending Core writes before their terminal preimages are overwritten."""
        # A legacy dirty marker has no digest. Only the original two-write
        # sequence can corroborate an unpublished start without trusting the
        # current Assignment to supply its own timestamp or serialization.
        run_markers = {path.name: path for kind, path in pending if kind == "run"}
        query = """SELECT a.id,a.source,a.digest,f.run_id FROM journal_assignments a
            JOIN start_terminal_fences f ON f.assignment_id=a.id AND a.run_id IN ('',f.run_id)
            WHERE a.id=? AND a.status IN ('done','completed') AND f.handoff=0
            AND NOT EXISTS(SELECT 1 FROM start_publications p WHERE p.assignment_id=a.id)"""
        for kind, marker in pending:
            if kind != "assignment":
                continue
            archived = sql.fetch_one(SqlStatement(query, (marker.name,)))
            path = self._path(kind, marker.name)
            if archived is None or not source_signature(path, optional=True):
                continue
            run_id = str(archived["run_id"])
            run_marker = run_markers.get(run_id)
            if run_marker is None:
                continue
            start = _safe(marker).stat().st_mtime_ns
            end = _safe(run_marker).stat().st_mtime_ns
            raw, signature, _ = _read_source(path)
            written = int(signature.rsplit(":", 2)[1])
            if (
                not start <= written <= end
                or _safe(path.parent).stat().st_mtime_ns > end
            ):
                continue
            newline = self._legacy_run_newline(sql, run_id, marker.name, end)
            if newline is None:
                continue
            previous = _document(archived)
            expected = {
                **previous,
                "status": "in_progress",
                "updated_at": _legacy_write_time(start),
            }
            if raw == yaml_file_bytes(expected, newline=newline):
                checksum = (previous.get("process_execution") or {}).get(
                    "assignment_capsule_checksum"
                ) or ""
                stage_readmission(
                    sql,
                    run_id,
                    marker.name,
                    checksum,
                    hashlib.sha256(raw).hexdigest(),
                    publication_key(signature),
                )

    def _legacy_run_newline(
        self, sql: SqlSession, run_id: str, task_id: str, marker_ns: int
    ) -> str | None:
        row = sql.fetch_one(
            SqlStatement("SELECT source,digest FROM journal_runs WHERE id=?", (run_id,))
        )
        path = self._path("run", run_id)
        if row is None or not source_signature(path, optional=True):
            return None
        run = _document(row)
        members = [item for item in run.get("tasks", []) if item.get("id") == task_id]
        if len(members) != 1 or members[0].get("status") not in {"done", "completed"}:
            return None
        members[0]["status"] = "in_progress"
        run["updated_at"] = _legacy_write_time(marker_ns)
        raw, _, _ = _read_source(path)
        return next(
            (
                ending
                for ending in ("\n", "\r\n")
                if raw == yaml_file_bytes(run, newline=ending)
            ),
            None,
        )

    def _backfill_terminal_members(self, sql: SqlSession) -> None:
        """Recover releases from the Run if an older writer only reopened its Assignment."""
        from ..process_execution import ACTIVE_ASSIGNMENT_STATUSES

        statuses = tuple(sorted(ACTIVE_ASSIGNMENT_STATUSES))
        slots = ",".join("?" for _ in statuses)
        statement = SqlStatement(
            f"""SELECT r.id,r.source,r.digest FROM journal_runs r WHERE EXISTS(
                SELECT 1 FROM journal_members m JOIN journal_assignments a ON a.id=m.assignment_id
                WHERE m.run_id=r.id AND a.run_id IN ('',r.id) AND a.status IN ({slots})
                AND NOT EXISTS(SELECT 1 FROM start_publications p WHERE p.assignment_id=a.id))""",
            statuses,
        )
        with sql.stream(statement) as runs:
            for row in runs:
                run = _document(row)
                for member in run.get("tasks", []):
                    if (
                        run.get("status") not in HISTORICAL_STATUSES
                        and member.get("status") not in HISTORICAL_STATUSES
                    ):
                        continue
                    task = sql.fetch_one(
                        SqlStatement(
                            f"SELECT id,run_id,source,digest FROM journal_assignments WHERE id=? AND run_id IN ('',?) AND status IN ({slots})",
                            (member["id"], row["id"], *statuses),
                        )
                    )
                    if task is not None:
                        self._record_retirement(
                            sql, str(task["id"]), str(task["run_id"]), _document(task)
                        )

    @staticmethod
    def _record_retirement(
        sql: SqlSession, identifier: str, run_id: str, task: dict[str, Any]
    ) -> None:
        if owns_publication(task):
            return
        if not run_id:
            owner = sql.fetch_one(
                SqlStatement(
                    """SELECT min(run_id) AS owner FROM journal_members WHERE assignment_id=?
                       GROUP BY assignment_id HAVING min(run_id)=max(run_id)""",
                    (identifier,),
                )
            )
            if owner is None:
                return
            run_id = str(owner["owner"])
        checksum = (task.get("process_execution") or {}).get(
            "assignment_capsule_checksum"
        ) or ""
        sql.execute(
            SqlStatement(
                """INSERT INTO start_terminal_fences(run_id,assignment_id,capsule_checksum,handoff)
            SELECT ?,?,?,0 WHERE NOT EXISTS(
                SELECT 1 FROM start_publications WHERE run_id=? AND assignment_id=?)
            ON CONFLICT(run_id,assignment_id) DO NOTHING""",
                (run_id, identifier, checksum, run_id, identifier),
            )
        )

    def _changed_assignments(self, sql: SqlSession, *, discover: bool) -> list[Path]:
        from ..process_execution import ACTIVE_ASSIGNMENT_STATUSES

        # An atomic external replacement changes the directory. In-place writes
        # only need polling for live standalone tasks. Managed writes are tracked.
        query = """SELECT a.id,f.signature FROM journal_assignments a
            JOIN journal_assignment_files f ON f.assignment_id=a.id
            WHERE NOT EXISTS(SELECT 1 FROM start_publications p WHERE p.assignment_id=a.id)"""
        if discover:
            with sql.stream(
                SqlStatement(
                    """SELECT a.id,f.signature,p.assignment_id AS managed FROM journal_assignments a
                LEFT JOIN journal_assignment_files f ON f.assignment_id=a.id
                LEFT JOIN start_publications p ON p.assignment_id=a.id"""
                )
            ) as rows:
                known = {
                    str(row["id"]): None
                    if row["managed"] is not None
                    else str(row["signature"] or "")
                    for row in rows
                }
            return changed_files(self.flow / "assignments", known)
        states = tuple(sorted(ACTIVE_ASSIGNMENT_STATUSES))
        query += " AND a.status IN (" + ",".join("?" for _ in states) + ")"
        changed = []
        with sql.stream(SqlStatement(query, states)) as rows:
            for row in rows:
                path = self._path("assignment", str(row["id"]))
                signature = source_signature(path, optional=True)
                if signature and signature != row["signature"]:
                    changed.append(path)
        return changed

    def _refresh_external(self, sql: SqlSession, *, discovery: bool) -> None:
        for path in self._changed_assignments(sql, discover=discovery):
            self._archive(sql, "assignment", path)
            self._discover_run(sql, path.stem)

    def owners_for_admission(
        self, sql: SqlSession, statuses: tuple[str, ...]
    ) -> list[tuple[Path, dict[str, Any]]]:
        """Read current external owners under the caller's claim transaction."""
        observed = assignment_stamp(self.flow)
        if (
            sql.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_file_tracking_state'"
                )
            )
            is not None
            and self._tracking_ready(sql)
            and self._ready(sql)
        ):
            if not admission_history_ready(sql):
                raise StartIntentError("work_history_migration_required")
            self._refresh_external(sql, discovery=True)
            result = self.standalone_assignments(sql, statuses)
        else:
            if (self.root / "ready").exists():
                raise StartIntentError("work_history_migration_required")
            # An execution can be started before this project has ever used Work.
            # These legacy sources have no archived fingerprints yet.
            managed: set[str] = set()
            if sql.fetch_one(
                SqlStatement(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='start_publications'"
                )
            ):
                with sql.stream(
                    SqlStatement("SELECT assignment_id FROM start_publications")
                ) as published:
                    managed.update(str(row["assignment_id"]) for row in published)
            result = []
            for path in entries(self.flow / "assignments"):
                if path.match("*.yaml") and path.stem not in managed:
                    _, _, value = _read_source(path)
                    if value.get("id", path.stem) != path.stem:
                        raise StartIntentError("work_history_identity_mismatch")
                    if value.get("status") in statuses:
                        result.append((path, value))
        if observed != assignment_stamp(self.flow):
            raise StartIntentError("work_history_source_changed")
        return result

    def _discover_run(self, sql: SqlSession, assignment_id: str) -> None:
        owner = sql.fetch_one(
            SqlStatement(
                """SELECT a.run_id FROM journal_assignments a WHERE a.id=? AND a.run_id<>''
            AND NOT EXISTS(SELECT 1 FROM journal_members m WHERE m.run_id=a.run_id AND m.assignment_id=a.id)""",
                (assignment_id,),
            )
        )
        if owner is not None:
            run_id = str(owner["run_id"])
            if Path(run_id).name != run_id or run_id in {".", ".."}:
                raise StartIntentError("work_history_identity_mismatch")
            path = self._path("run", run_id)
            if source_signature(path, optional=True):
                self._archive(sql, "run", path)

    def _archive(self, sql: SqlSession, kind: str, path: Path) -> None:
        raw, signature, value = _read_source(path)
        identifier = path.parent.name if kind == "run" else path.stem
        if value.get("id", identifier) != identifier:
            raise StartIntentError("work_history_identity_mismatch")
        try:
            goal = normalize_objective(str(value.get("objective") or ""))
        except SelectionError as error:
            raise StartIntentError("work_history_source_invalid") from error
        status = str(value.get("status") or "")
        digest = hashlib.sha256(raw).hexdigest()
        if kind == "assignment":
            stored = sql.execute(
                SqlStatement(
                    """INSERT INTO journal_assignments VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET run_id=coalesce(nullif(excluded.run_id,''),journal_assignments.run_id),
                objective=excluded.objective,status=excluded.status,digest=excluded.digest,source=excluded.source
                WHERE excluded.run_id='' OR (
                    journal_assignments.run_id IN ('',excluded.run_id) AND NOT EXISTS(
                        SELECT 1 FROM journal_members m WHERE m.assignment_id=excluded.id AND m.run_id<>excluded.run_id))""",
                    (
                        identifier,
                        str(value.get("run_id") or ""),
                        goal,
                        status,
                        digest,
                        raw,
                    ),
                )
            )
            if stored.affected_rows != 1:
                raise StartIntentError("work_history_identity_mismatch")
            if status in HISTORICAL_STATUSES:
                self._record_retirement(
                    sql, identifier, str(value.get("run_id") or ""), value
                )
            sql.execute(
                SqlStatement(
                    """INSERT INTO journal_assignment_files VALUES(?,?) ON CONFLICT(assignment_id)
                DO UPDATE SET signature=excluded.signature""",
                    (identifier, signature),
                )
            )
        else:
            sql.execute(
                SqlStatement(
                    """INSERT INTO journal_runs VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET objective=excluded.objective,status=excluded.status,
                digest=excluded.digest,source=excluded.source""",
                    (identifier, goal, status, digest, raw),
                )
            )
            sql.execute(
                SqlStatement(
                    "DELETE FROM journal_members WHERE run_id=?", (identifier,)
                )
            )
            members = value.get("tasks", [])
            if not isinstance(members, list):
                raise StartIntentError("work_history_members_invalid")
            for ordinal, entry in enumerate(members):
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    raise StartIntentError("work_history_members_invalid")
                sql.execute(
                    SqlStatement(
                        "INSERT INTO journal_members VALUES(?,?,?)",
                        (identifier, ordinal, entry["id"]),
                    )
                )

    @contextmanager
    def snapshot(self, objective: str | None = None) -> Iterator[HistorySnapshot]:
        # Sample changes before opening the SQL snapshot. A marker removed in
        # between is already covered by the subsequent committed SQL snapshot.
        # Core publishes each tracked source atomically, including standalone writes.
        changed = {}
        for kind, marker in self._pending():
            path = _safe(self._path(kind, _safe(marker).name))
            if path.exists():
                changed[kind, marker.name] = _source(path.read_bytes())
        with self.database.read() as sql:
            if not self._ready(sql):
                raise StartIntentError("work_history_migration_required")
            yield HistorySnapshot(sql, self.flow, objective, changed)

    def standalone_assignments(
        self, sql: SqlSession, statuses: tuple[str, ...]
    ) -> list[tuple[Path, dict[str, Any]]]:
        slots = ",".join("?" for _ in statuses)
        statement = SqlStatement(
            f"""SELECT a.id,a.source,a.digest FROM journal_assignments a WHERE a.status IN ({slots})
            AND NOT EXISTS(SELECT 1 FROM start_publications p WHERE p.assignment_id=a.id)
            AND NOT EXISTS(SELECT 1 FROM start_terminal_fences f WHERE f.run_id=a.run_id
                AND f.assignment_id=a.id AND f.handoff=1)
            AND NOT EXISTS(SELECT 1 FROM journal_provisional_files i JOIN journal_assignment_files af
                ON af.assignment_id=i.assignment_id WHERE i.assignment_id=a.id AND i.digest=a.digest
                AND substr(af.signature,1,length(i.file_key)+1)=i.file_key||':'
                AND (a.run_id='' OR i.run_id=a.run_id)) ORDER BY a.id""",
            statuses,
        )
        with sql.stream(statement) as rows:
            return [
                (self._path("assignment", str(row["id"])), _document(row))
                for row in rows
            ]
