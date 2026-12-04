"""Lossless Work journal import and indexed discovery in the bound project database."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from heapq import merge
from pathlib import Path
from typing import Any

from ..common.request_scope import safe_load
from ..database import Database, SchemaManager, SqlSession, SqlStatement
from ..database.contracts import SqlRow
from ..runtime.execution_admission import registry_file_lock
from .history_changes import _safe, history_root, stamp_matches, write_stamp
from .history_schema import HISTORY_SCHEMA
from .selection_contract import SelectionError, normalize_objective
from .start_intent import StartIntentError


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
            for path in (self.root / kind).glob("*")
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

    def status(self) -> dict[str, Any]:
        state = SchemaManager().inspect(self.database, (HISTORY_SCHEMA,)).state
        if state != "ready":
            if _safe(self.root / "ready").exists():
                raise StartIntentError("work_history_store_mismatch")
            return {"status": state}
        with self.database.read() as sql:
            if not self._ready(sql):
                return {"status": "migration_required"}
            counts = sql.fetch_one(
                SqlStatement(
                    """SELECT (SELECT count(*) FROM journal_runs) AS runs,
                (SELECT count(*) FROM journal_assignments) AS assignments,
                (SELECT count(*) FROM journal_members) AS members"""
                )
            )
            assert counts is not None
            return {
                "status": "ready",
                "runs": counts["runs"],
                "assignments": counts["assignments"],
                "members": counts["members"],
                "pending_documents": len(self._pending()),
            }

    def synchronize(self, *, rescan: bool = False) -> None:
        manager = SchemaManager()
        expected = (HISTORY_SCHEMA,)
        status = manager.inspect(self.database, expected)
        if status.state != "ready":
            if _safe(self.root / "ready").exists():
                raise StartIntentError("work_history_store_mismatch")
            manager.apply(self.database, expected)
        _safe(self.root).mkdir(exist_ok=True)
        discover = self.root / "discover"
        with self.database.read() as sql:
            if (
                self._ready(sql)
                and (self.root / "ready").is_file()
                and not rescan
                and not discover.exists()
                and not self._pending()
                and stamp_matches(self.root, self.flow)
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
                if not ready or rescan:
                    self._import_all(sql)
                else:
                    for kind, marker in pending:
                        _safe(marker)
                        path = self._path(kind, marker.name)
                        if _safe(path).exists():
                            self._archive(sql, kind, path)
                    if discover.exists() or not stamp_matches(self.root, self.flow):
                        self._discover_assignments(sql)
                if not ready:
                    sql.execute(
                        SqlStatement(
                            "INSERT INTO journal_history_state VALUES(1,?)",
                            (self.database.target.identity.owner_id,),
                        )
                    )
            for _, marker in pending:
                marker.unlink(missing_ok=True)
            _safe(discover).unlink(missing_ok=True)
            write_stamp(self.root, self.flow)
            _safe(self.root / "ready").touch()

    def _path(self, kind: str, identifier: str) -> Path:
        if kind == "run":
            return self.flow / "runs" / identifier / "run.yaml"
        return self.flow / "assignments" / (identifier + ".yaml")

    def _import_all(self, sql: SqlSession) -> None:
        for directory in sorted(_safe(self.flow / "runs").glob("*")):
            _safe(directory)
            path = directory / "run.yaml"
            if path.exists():
                self._archive(sql, "run", path)
        for path in sorted(_safe(self.flow / "assignments").glob("*.yaml")):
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

    def _discover_assignments(self, sql: SqlSession) -> None:
        # Legacy integrations may still create a standalone Assignment directly.
        # A normal Core write accounts for its directory change at publication.
        for path in sorted(_safe(self.flow / "assignments").glob("*.yaml")):
            if (
                sql.fetch_one(
                    SqlStatement(
                        "SELECT 1 FROM journal_assignments WHERE id=?", (path.stem,)
                    )
                )
                is None
            ):
                self._archive(sql, "assignment", path)
                owner = sql.fetch_one(
                    SqlStatement(
                        "SELECT run_id FROM journal_assignments WHERE id=?",
                        (path.stem,),
                    )
                )
                if owner is not None and owner["run_id"]:
                    run_id = str(owner["run_id"])
                    if Path(run_id).name != run_id or run_id in {".", ".."}:
                        raise StartIntentError("work_history_identity_mismatch")
                    run = self._path("run", run_id)
                    if (
                        run.is_file()
                        and sql.fetch_one(
                            SqlStatement(
                                "SELECT 1 FROM journal_runs WHERE id=?", (run_id,)
                            )
                        )
                        is None
                    ):
                        self._archive(sql, "run", run)

    def _archive(self, sql: SqlSession, kind: str, path: Path) -> None:
        path = _safe(path)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise StartIntentError("work_history_source_unavailable") from error
        value = _source(raw)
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
            sql.execute(
                SqlStatement(
                    """INSERT INTO journal_assignments VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET run_id=excluded.run_id,objective=excluded.objective,
                status=excluded.status,digest=excluded.digest,source=excluded.source""",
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
                AND f.assignment_id=a.id AND f.handoff=1) ORDER BY a.id""",
            statuses,
        )
        with sql.stream(statement) as rows:
            return [
                (self._path("assignment", str(row["id"])), _document(row))
                for row in rows
            ]
