"""Indexed workplace-owned Host routing, session registrations and pending captures."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..database import (
    Database,
    DatabaseError,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaDefinition,
    SchemaManager,
    SQLiteDriver,
)
from ..database.schema import _status
from ..maintenance.project_event_publication import (
    _publish_staged,
    _sync_parent,
    publish_immutable_bytes,
)
from ..runtime_service_state import RuntimeServiceStateWriter
from ..sqlite_storage import transaction
from .metrics import Budget, contained, inspect_registration

_MARKER = "processforge-host-sqlite-v1"
_FILES = (
    "pending-conversation-captures.json",
    "pending-conversation-captures-next.json",
)
_INLINE = "pending_conversation_captures"
_SLOT = "pending_conversation_captures_slot"
_ProjectRow = tuple[str, str, str]  # SQL identity, root and serialized record.
_DDL = (
    "CREATE TABLE host_control(singleton INTEGER PRIMARY KEY CHECK(singleton=1), source TEXT NOT NULL, sessions INTEGER NOT NULL DEFAULT 0, published INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE host_properties(key TEXT PRIMARY KEY, record TEXT NOT NULL)",
    "CREATE TABLE host_projects(project_id TEXT PRIMARY KEY, root TEXT NOT NULL UNIQUE, bytes INTEGER NOT NULL, record TEXT NOT NULL)",
    "CREATE TABLE host_sessions(session_id TEXT PRIMARY KEY, record TEXT NOT NULL)",
    "CREATE TRIGGER host_session_insert AFTER INSERT ON host_sessions BEGIN UPDATE host_control SET sessions=sessions+1 WHERE singleton=1; END",
    "CREATE TABLE host_capture_groups(group_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)",
    "CREATE TABLE host_captures(group_id TEXT NOT NULL REFERENCES host_capture_groups(group_id),raw_id TEXT NOT NULL,record TEXT NOT NULL,PRIMARY KEY(group_id,raw_id))",
)
_DEFINITION = {"namespace": "host_registry", "version": 1, "statements": _DDL}
_SCHEMA = SchemaDefinition(
    "host_registry",
    1,
    _DDL,
    "sha256:"
    + hashlib.sha256(
        json.dumps(_DEFINITION, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest(),
)


def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate host registry key")
        result[key] = value
    return result


def _object(raw: bytes | str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique)
    except RecursionError as error:
        raise ValueError("invalid host registry") from error
    if not isinstance(value, dict):
        raise ValueError("invalid host registry")
    return value


class _StoredRoute(dict[str, Any]):
    """Carry the SQL key of a legacy record outside its serialized fields."""

    def __init__(self, record: dict[str, Any], project_id: str):
        super().__init__(record)
        self.registered_id = project_id


def route_identity(item: dict) -> tuple[Path, str | None]:
    """Check a recorded identity without touching the registered filesystem."""
    if not isinstance(item, dict) or not isinstance(item.get("project_root"), str):
        raise ValueError("invalid host project route")
    root = Path(item["project_root"])
    if not root.is_absolute() or ".." in root.parts or "\0" in str(root):
        raise ValueError("invalid host project root")
    if isinstance(item, _StoredRoute):
        key = item.registered_id
        if item.get("project_id", key) != key:
            raise ValueError("conflicting host project route")
    elif "project_id" in item:
        key = item["project_id"]
    else:
        return root, None
    if not isinstance(key, str) or not key.strip() or "\0" in key:
        raise ValueError("invalid host project identity")
    return root, key


def verify_routes(
    state: dict, route: dict | None = None, *, budget: Budget
) -> dict[Path, str]:
    """Require full coverage of the supplied routes and any proposed addition."""
    routes = state["projects"]
    if not isinstance(routes, list) or len(routes) > 128:
        raise ValueError("invalid host registration coverage")
    candidate = route_identity(route) if route is not None else None
    if candidate and all(route_identity(item)[0] != candidate[0] for item in routes):
        routes = [*routes, route]
    result = inspect_registration({**state, "projects": routes}, budget=budget)
    if not result.complete or (
        candidate and result.project_ids.get(candidate[0]) != candidate[1]
    ):
        raise ValueError("incomplete host project coverage")
    return result.project_ids


class HostRegistry:
    """Resolve the SQLite registry and identity for a Workplace Runtime Host."""

    def __init__(self, workplace: Path):
        """Bind the Runtime host registry to an absolute workplace root."""
        self.workplace = workplace.absolute()
        self.directory = self.workplace / "runtime/pf-runtime-host"
        self.path = self.directory / "registry.sqlite3"
        self.selector = self.directory / "state.json"
        self.witness = self.directory / "registry-identity"

    def _safe(self, path: Path) -> Path:
        contained(path, self.workplace)
        return path

    def _database(self, path: Path, identity: str | None) -> Database:
        return Database(
            SQLiteDriver(),
            DatabaseTarget(
                self._safe(path),
                DatabaseIdentity(
                    identity, "workplace", os.path.normcase(str(self.workplace))
                ),
            ),
            # History shares this rollback journal. Even a reader can delay COMMIT.
            timeout_ms=5000,
        )

    def _marker(self) -> str | None:
        try:
            with self._safe(self.selector).open("rb") as stream:
                raw = stream.read(129)
        except FileNotFoundError:
            return None
        if not raw.startswith(b'["processforge-host-sqlite-'):
            return None
        data = json.loads(raw)
        if (
            len(raw) > 128
            or len(data) != 2
            or data[0] != _MARKER
            or not isinstance(data[1], str)
        ):
            raise ValueError("invalid host registry selector")
        try:
            DatabaseIdentity(data[1], "workplace", str(self.workplace))
        except DatabaseError as error:
            raise ValueError("invalid host registry selector") from error
        try:
            with self._safe(self.witness).open("rb") as file:
                if file.read(33) != data[1].encode("ascii"):
                    raise ValueError("foreign host registry selector")
        except FileNotFoundError as error:
            raise ValueError("missing host registry identity") from error
        return data[1]

    @contextmanager
    def _open(
        self, identity: str | None, *, write=False, path=None, deadline=None
    ) -> Iterator[sqlite3.Connection]:
        db = self._database(self.path if path is None else path, identity)
        # Native SQLite opens adjacent sidecars internally.
        for suffix in ("-wal", "-shm", "-journal"):
            self._safe(Path(str(db.target.path) + suffix))
        try:
            with SchemaManager._driver(db)._admin(
                db.target,
                mode="rw" if write else "ro",
                timeout_ms=db.timeout_ms,
                deadline=deadline,
            ) as con:
                if _status(con, db.target.identity, (_SCHEMA,)).state != "ready":
                    raise ValueError("unsupported host registry")
                with transaction(con) if write else _read_transaction(con):
                    yield con
        except DatabaseError as error:
            raise ValueError(error.code) from error

    def _check_owner(self, state: dict) -> None:
        owner = state.get("workplace_root")
        if "workplace_root" in state and (
            not isinstance(owner, str) or Path(owner) != self.workplace
        ):
            raise ValueError("foreign host registry")

    def _sources(self, *, legacy_ledger_migration: bool):
        sources = {}

        def read(path):
            raw = self._safe(path).read_bytes()
            sources[path.name] = (hashlib.sha256(raw).hexdigest(), raw)
            return _object(raw)

        try:
            state = read(self.selector)
        except FileNotFoundError:
            if not self._safe(self.path).exists():
                if legacy_ledger_migration:
                    self._require_no_host_evidence()
                else:
                    self.require_fresh()
            state = {"projects": [], "sessions": {}}
        if not isinstance(state.get("projects"), list) or not isinstance(
            state.get("sessions"), dict
        ):
            raise ValueError("invalid host registration coverage")
        self._check_owner(state)
        slot = state.get(_SLOT, 0)
        if type(slot) is not int or slot not in (0, 1):
            raise ValueError("invalid pending capture selector")
        file = self._safe(self.directory / _FILES[slot])
        split = {}
        if (
            file.exists()
            or _SLOT in state
            or self._safe(self.directory / _FILES[1]).exists()
        ):
            try:
                split = read(file)
            except FileNotFoundError as error:
                raise ValueError("missing pending capture file") from error
        inline = state.get(_INLINE, {})
        if not isinstance(inline, dict):
            raise ValueError("invalid pending captures")
        return state, (split, inline), sources

    def initialize_new_workplace(self) -> None:
        """Establish empty routing before independent Ledger use on a new workplace."""
        from .execution_admission import ExecutionAdmission

        manifest = self._safe(self.workplace / "workplace.yaml")
        if manifest.exists() or self._safe(self.directory).exists():
            return
        # Setup can be repeated or used to repair an existing installation.
        # Its existing Runtime or Ledger state never grants fresh Host authority.
        if any(
            self._safe(self.workplace / "runtime/pf-runtime" / name).exists()
            for name in ("service.json", "runtime.lock")
        ):
            return
        try:
            self.require_fresh()
        except ValueError:
            return
        with ExecutionAdmission().workplace(self.workplace):
            if not manifest.exists() and not self.directory.exists():
                self.ensure()

    def _require_no_host_evidence(self) -> None:
        for name in (
            *_FILES,
            "registration-established.json",
            self.witness.name,
            *(self.path.name + suffix for suffix in ("-wal", "-shm", "-journal")),
        ):
            if self._safe(self.directory / name).exists():
                raise ValueError("missing host registry")
        try:
            has_backup = any(
                path.name.startswith("legacy-")
                for path in self._safe(self.directory).iterdir()
            )
        except FileNotFoundError:
            has_backup = False
        if has_backup:
            raise ValueError("missing host registry")

    def require_fresh(self):
        """Require the stored host registry to match its current workplace inputs."""
        from ..agents.registry import AgentWorkplaceRegistry

        self._require_no_host_evidence()
        registry = AgentWorkplaceRegistry()
        ledger = self._safe(registry.workplace_agent_ledger_path(self.workplace))
        if ledger.exists() and ledger.stat().st_size:
            raise ValueError("missing host registry")
        presence = registry.workplace_agent_presence_dir(self.workplace)
        budget = Budget()
        for parts in (("*.json",), ("*", "*.json")):
            if (
                next(budget.walk(presence, parts, self.workplace), None)
                or budget.issues
            ):
                raise ValueError("missing host registry")

    @staticmethod
    def _project(con, project_id: str, root: str, record: str):
        size = len(record.encode())
        con.execute(
            "INSERT INTO host_projects VALUES(?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET bytes=excluded.bytes,record=excluded.record WHERE host_projects.root=excluded.root AND host_projects.record!=excluded.record",
            (project_id, root, size, record),
        )
        if con.execute(
            "SELECT root FROM host_projects WHERE project_id=?", (project_id,)
        ).fetchone() != (root,):
            raise ValueError("conflicting host project route")

    @staticmethod
    def _sessions(con, items):
        con.executemany(
            "INSERT INTO host_sessions VALUES(?,?) ON CONFLICT(session_id) DO UPDATE SET record=excluded.record WHERE host_sessions.record!=excluded.record",
            ((key, _json(row)) for key, row in items.items()),
        )

    @staticmethod
    def _capture(con, key, group, items):
        metadata = _json(group)
        con.execute(
            "INSERT INTO host_capture_groups VALUES(?,?) ON CONFLICT DO NOTHING",
            (key, metadata),
        )
        if con.execute(
            "SELECT metadata FROM host_capture_groups WHERE group_id=?", (key,)
        ).fetchone() != (metadata,):
            raise ValueError("conflicting pending capture group")
        for raw_id, item in items.items():
            value = _json(item)
            con.execute(
                "INSERT INTO host_captures VALUES(?,?,?) ON CONFLICT DO NOTHING",
                (key, raw_id, value),
            )
            if con.execute(
                "SELECT record FROM host_captures WHERE group_id=? AND raw_id=?",
                (key, raw_id),
            ).fetchone() != (value,):
                raise ValueError("conflicting pending conversation captures")

    @staticmethod
    def _properties(con, state):
        fields = (
            (k, _json(v))
            for k, v in state.items()
            if k not in ("projects", "sessions", "session_count", _INLINE, _SLOT)
        )
        con.executemany(
            "INSERT INTO host_properties VALUES(?,?) ON CONFLICT(key) DO UPDATE SET record=excluded.record WHERE host_properties.record!=excluded.record",
            fields,
        )

    def ensure(
        self, route: dict | None = None, *, legacy_ledger_migration: bool = False
    ) -> str:
        """Publish a complete copy under the workplace gate; retry a prepared copy."""
        from ..maintenance.contracts import MaintenanceError
        from .execution_admission import ExecutionAdmission

        if not ExecutionAdmission.held(None, self.workplace):
            raise ValueError("host registration admission required")
        found = self._marker()
        if found is not None:
            with self._open(found) as con:
                published = con.execute(
                    "SELECT published FROM host_control WHERE singleton=1"
                ).fetchone()
                if published == (0,):
                    state, rows = self._snapshot(con, sessions=False, budget=Budget())
            if published == (0,):
                # A crash can leave a selected but uncommitted registry. Never
                # turn a failed coverage check into authority for the next start.
                verify_routes(state, route, budget=Budget())
                self._publish(found, rows)
            elif published != (1,):
                raise MaintenanceError("history_workplace_registry_incomplete")
            return found
        if self._safe(self.witness).exists() and not self._safe(self.path).is_file():
            raise ValueError("established host registry missing")
        if self._safe(self.path).is_file():
            with self._open(None) as con:
                if con.execute(
                    "SELECT published FROM host_control WHERE singleton=1"
                ).fetchone() != (0,):
                    raise ValueError("established host registry selector missing")
        else:
            from ..history.migration import has_workplace_history_backup

            if has_workplace_history_backup(self.workplace):
                raise MaintenanceError("history_workplace_registry_missing")
        state, queues, sources = self._sources(
            legacy_ledger_migration=legacy_ledger_migration
        )
        project_ids = verify_routes(state, route, budget=Budget())
        signature = _json({name: value[0] for name, value in sources.items()})
        self._safe(self.directory).mkdir(parents=True, exist_ok=True)
        for name, (digest, raw) in sources.items():
            publish_immutable_bytes(
                self._safe(self.directory / ("legacy-" + digest + "-" + name)), raw
            )
        if not self._safe(self.path).exists():
            store_id = uuid4().hex
            with tempfile.TemporaryDirectory(
                prefix="registry-", dir=self.directory
            ) as staging:
                path = Path(staging) / self.path.name
                db = self._database(path, store_id)
                SchemaManager().initialize(db, (_SCHEMA,))
                with self._open(store_id, write=True, path=path) as con:
                    con.execute(
                        "INSERT INTO host_control(singleton,source) VALUES(1,?)",
                        (signature,),
                    )
                    self._properties(con, state)
                    for item in state["projects"]:
                        root = Path(item["project_root"])
                        self._project(con, project_ids[root], str(root), _json(item))
                    if con.execute("SELECT COUNT(*) FROM host_projects").fetchone() != (
                        len(state["projects"]),
                    ):
                        raise ValueError("duplicate host project route")
                    self._sessions(con, state["sessions"])
                    for queue in queues:
                        for key, group in queue.items():
                            if not isinstance(group, dict) or not isinstance(
                                group.get("items"), dict
                            ):
                                raise ValueError("invalid pending capture group")
                            self._capture(
                                con,
                                key,
                                {k: v for k, v in group.items() if k != "items"},
                                group["items"],
                            )
                    if con.execute("SELECT sessions FROM host_control").fetchone() != (
                        len(state["sessions"]),
                    ) or con.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                        raise ValueError("host registry import failed")
                # Host writers already serialize on workplace admission. Rollback mode
                # also lets a read-only monitor open a stopped Host without creating WAL sidecars.
                with SchemaManager._driver(db)._admin(
                    db.target, mode="rw", timeout_ms=db.timeout_ms
                ) as con:
                    if con.execute("PRAGMA journal_mode=DELETE").fetchone() != (
                        "delete",
                    ):
                        raise ValueError(
                            "host registry read-only observation unavailable"
                        )
                os.chmod(path, 0o600)
                _publish_staged(path, self.path)
                _sync_parent(self.path)
        with self._open(None) as con:
            row = con.execute(
                "SELECT source,published FROM host_control WHERE singleton=1"
            ).fetchone()
            if row != (signature, 0):
                raise ValueError("host registry source changed or selector missing")
            prepared, rows = self._snapshot(con, sessions=False, budget=Budget())
            stored = prepared["projects"]
            expected = {Path(item["project_root"]): item for item in state["projects"]}
            if len(stored) != len(expected) or prepared["session_count"] != len(
                state["sessions"]
            ):
                raise ValueError("host registry source changed")
            for item in stored:
                root, key = route_identity(item)
                if expected.get(root) != item or project_ids.get(root) != key:
                    raise ValueError("host registry source changed")
            store_id = con.execute("SELECT store_id FROM pf_store_meta").fetchone()[0]
        for name, (digest, _) in sources.items():
            with self._safe(self.directory / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("host registry source changed")
        publish_immutable_bytes(self._safe(self.witness), store_id.encode("ascii"))
        RuntimeServiceStateWriter().write_text(
            self.selector, _json([_MARKER, store_id]) + "\n"
        )
        self._publish(store_id, rows)
        return store_id

    def _publish(self, identity: str, rows: list[_ProjectRow]) -> None:
        """Complete an import or recovery only for the verified registry."""
        from ..maintenance.contracts import MaintenanceError

        with self._checked_write(identity, rows) as con:
            updated = con.execute(
                "UPDATE host_control SET published=1 WHERE singleton=1 AND published=0"
            )
            if updated.rowcount != 1:
                raise MaintenanceError("history_workplace_registry_incomplete")

    @staticmethod
    def _project_rows(
        con: sqlite3.Connection, budget: Budget | None
    ) -> list[_ProjectRow]:
        count, size, minimum = con.execute(
            "SELECT COUNT(*),coalesce(sum(bytes),0),coalesce(min(bytes),0) "
            "FROM host_projects"
        ).fetchone()
        if count > 128:
            raise ValueError("too many host routes")
        if type(size) is not int or minimum < 0:
            raise ValueError("invalid host project size")
        if budget is not None:
            budget.bytes -= size
            budget.check()
        rows = con.execute(
            "SELECT project_id,root,record FROM host_projects "
            "WHERE typeof(bytes)='integer' AND bytes=length(CAST(record AS BLOB)) "
            "AND length(CAST(root AS BLOB))<=bytes "
            "AND length(CAST(project_id AS BLOB))<=131072 "
            "ORDER BY project_id LIMIT 129"
        ).fetchall()
        if len(rows) != count:
            raise ValueError("invalid host project size")
        return rows

    @staticmethod
    def _projects(rows: list[_ProjectRow]) -> list[dict]:
        projects: list[dict] = []
        roots: set[Path] = set()
        keys: set[str] = set()
        for key, path, raw in rows:
            if not isinstance(raw, str):
                raise ValueError("invalid host project record")
            item = _object(raw)
            if "project_id" not in item:
                item = _StoredRoute(item, key)
            root, declared = route_identity(item)
            if declared != key or str(root) != path or root in roots or key in keys:
                raise ValueError("conflicting host project route")
            roots.add(root)
            keys.add(key)
            projects.append(item)
        return projects

    def published_snapshot(
        self, *, budget: Budget, sessions: bool = False
    ) -> dict[str, Any] | None:
        """Read only a previously published registry, without running recovery."""
        identity = self._marker()
        if identity is None:
            return None
        with self._open(
            identity, deadline=None if sessions else budget.deadline
        ) as con:
            published = con.execute(
                "SELECT published FROM host_control WHERE singleton=1"
            ).fetchone()
            if published == (0,):
                return None
            if published != (1,):
                raise ValueError("invalid host registry publication")
            state, _rows = self._snapshot(con, sessions=sessions, budget=budget)
            return state

    def snapshot(
        self, *, sessions: bool = False, budget: Budget | None = None
    ) -> dict[str, Any]:
        """Read a bounded snapshot of the host registry."""
        budget = budget or Budget()
        state = self.published_snapshot(budget=budget, sessions=sessions)
        if state is not None:
            return state
        if self._safe(self.path).exists() or self._safe(self.witness).exists():
            raise ValueError("host registry publication incomplete")
        value = budget.read(self.selector, self.workplace, maximum=4 * 1024**2)
        if not isinstance(value.get("sessions"), dict) or not isinstance(
            value.get("projects"), list
        ):
            raise ValueError("invalid host registry")
        self._check_owner(value)
        value["session_count"] = len(value["sessions"])
        if not sessions:
            value["sessions"] = {}
        return value

    def _metadata(self, con: sqlite3.Connection, *, sessions: bool) -> dict[str, Any]:
        control = con.execute(
            "SELECT sessions FROM host_control WHERE singleton=1"
        ).fetchone()
        if control is None or type(control[0]) is not int or control[0] < 0:
            raise ValueError("invalid host registration count")
        count = control[0]
        # Hot observers do not deserialize arbitrary historical metadata.
        if sessions:
            fields = con.execute("SELECT key,record FROM host_properties")
        else:
            fields = con.execute(
                "SELECT key,substr(record,1,131073) FROM host_properties "
                "WHERE key IN (?,?,?,?,?,?,?)",
                (
                    "updated_at",
                    "status",
                    "schema_version",
                    "runtime_protocol_version",
                    "processforge_core_version",
                    "workplace_root",
                    "core_identity",
                ),
            )
        state = {key: json.loads(value) for key, value in fields}
        self._check_owner(state)
        state["session_count"] = count
        return state

    def _snapshot(
        self, con: sqlite3.Connection, *, sessions: bool, budget: Budget
    ) -> tuple[dict[str, Any], list[_ProjectRow]]:
        state = self._metadata(con, sessions=sessions)
        rows = self._project_rows(con, None if sessions else budget)
        state["projects"] = self._projects(rows)
        state["sessions"] = (
            {
                key: json.loads(row)
                for key, row in con.execute(
                    "SELECT session_id,record FROM host_sessions"
                )
            }
            if sessions
            else {}
        )
        return state, rows

    @contextmanager
    def _checked_write(
        self, identity: str, rows: list[_ProjectRow]
    ) -> Iterator[sqlite3.Connection]:
        """Pin the selected store and the exact SQL keys and bodies across file I/O."""
        if self._marker() != identity:
            raise ValueError("host registry selection changed")
        with self._open(identity, write=True) as con:
            self._metadata(con, sessions=False)
            if self._project_rows(con, Budget()) != rows:
                raise ValueError("host registry source changed")
            yield con

    @staticmethod
    def _project_changes(
        current: list[dict], rows: list[_ProjectRow], items: list[dict], budget: Budget
    ) -> list[_ProjectRow]:
        """Check the actual union and retain only the records to publish."""
        routes = {route_identity(item)[0]: item for item in current}
        stored = {Path(row[1]): row for row in rows}
        seen: set[Path] = set()
        changes: list[_ProjectRow] = []
        for item in items:
            root, key = route_identity(item)
            prior = stored.get(root)
            if root in seen or (
                prior is not None
                and (key not in (None, prior[0]) or str(root) != prior[1])
            ):
                raise ValueError("conflicting host project route")
            seen.add(root)
            if "project_id" not in item:
                # An unchanged legacy body retains its SQL key, even after a
                # JSON round trip. It cannot replace or recreate a route.
                if routes.get(root) != item:
                    raise ValueError("conflicting host project route")
                continue
            if key is None or len(key.encode()) > 131072:
                raise ValueError("invalid host project identity")
            record = _json(item)
            previous = prior[2] if prior is not None else ""
            if previous == record:
                continue
            # The source snapshot has already charged the previous record.
            budget.bytes += len(previous.encode()) - len(record.encode())
            budget.check()
            candidate = _object(record)
            if route_identity(candidate) != (root, key):
                raise ValueError("conflicting host project route")
            routes[root] = candidate
            changes.append((key, str(root), record))
        budget.check()
        if len(routes) != len(current):
            verify_routes(
                {"projects": list(routes.values()), "sessions": {}}, budget=budget
            )
        return changes

    def merge(self, state: dict[str, Any], *, budget: Budget | None = None) -> None:
        """Merge under workplace admission without holding SQL across manifest I/O."""
        state = dict(state)
        self._check_owner(state)
        items = state.get("projects", [])
        if not isinstance(items, list) or len(items) > 128:
            raise ValueError("invalid host registration coverage")
        identity = self.ensure()
        budget = budget or Budget()
        with self._open(identity, deadline=budget.deadline) as con:
            source, rows = self._snapshot(con, sessions=False, budget=budget)
        changes = self._project_changes(source["projects"], rows, items, budget)
        with self._checked_write(identity, rows) as con:
            if con.execute(
                "SELECT published FROM host_control WHERE singleton=1"
            ).fetchone() != (1,):
                raise ValueError("invalid host registry publication")
            budget.check()
            for row in changes:
                self._project(con, *row)
            self._sessions(con, state.get("sessions", {}))
            self._properties(con, state)

    def put_capture(self, key: str, group: dict, raw_id: str, item: dict) -> None:
        """Persist a capture that is ready for deferred host processing."""
        with self._open(self.ensure(), write=True) as con:
            self._capture(con, key, group, {raw_id: item})

    def pending(self, key: str) -> dict:
        """Read the pending capture records available for delivery."""
        with self._open(self.ensure()) as con:
            group = con.execute(
                "SELECT metadata FROM host_capture_groups WHERE group_id=?", (key,)
            ).fetchone()
            if group is None:
                return {}
            return {
                **_object(group[0]),
                "items": {
                    r: json.loads(v)
                    for r, v in con.execute(
                        "SELECT raw_id,record FROM host_captures WHERE group_id=? ORDER BY rowid",
                        (key,),
                    )
                },
            }

    def acknowledge(self, key: str, items: dict) -> None:
        """Acknowledge the recorded capture after processing."""
        with self._open(self.ensure(), write=True) as con:
            for raw_id, item in items.items():
                current = con.execute(
                    "SELECT record FROM host_captures WHERE group_id=? AND raw_id=?",
                    (key, raw_id),
                ).fetchone()
                if current is None:
                    continue
                if current != (_json(item),):
                    raise ValueError("conflicting delivered conversation capture")
                con.execute(
                    "DELETE FROM host_captures WHERE group_id=? AND raw_id=?",
                    (key, raw_id),
                )
            con.execute(
                "DELETE FROM host_capture_groups WHERE group_id=? AND NOT EXISTS (SELECT 1 FROM host_captures WHERE group_id=?)",
                (key, key),
            )


@contextmanager
def _read_transaction(con):
    con.execute("BEGIN")
    try:
        yield
    finally:
        con.rollback()
