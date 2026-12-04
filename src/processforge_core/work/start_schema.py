"""Indexed publication history and live path ownership in project_main."""

import hashlib
import json

from ..database.schema import SchemaDefinition

_STATEMENTS = (
    """CREATE TABLE start_publications(
        run_id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL UNIQUE,
        objective TEXT NOT NULL, capsule_checksum TEXT NOT NULL,
        checksum TEXT NOT NULL UNIQUE, intent TEXT NOT NULL,
        applied INTEGER NOT NULL CHECK(applied IN (0,1)),
        released INTEGER NOT NULL CHECK(released IN (0,1) AND released<=applied)
    ) WITHOUT ROWID""",
    """CREATE TRIGGER start_immutable BEFORE UPDATE OF run_id,assignment_id,
        objective,capsule_checksum,checksum,intent ON start_publications
        BEGIN SELECT RAISE(ABORT,'immutable Work start'); END""",
    """CREATE TRIGGER start_monotonic BEFORE UPDATE OF applied,released ON start_publications
        WHEN NEW.applied<OLD.applied OR NEW.released<OLD.released OR NEW.released>NEW.applied
        BEGIN SELECT RAISE(ABORT,'invalid Work start transition'); END""",
    """CREATE TRIGGER start_execution_fence BEFORE INSERT ON execution_current
        WHEN EXISTS(SELECT 1 FROM start_publications WHERE run_id=NEW.run_id
            AND assignment_id=NEW.task_id AND (applied=0 OR released=1))
        BEGIN SELECT RAISE(ABORT,'Work is not admitted for execution'); END""",
    """CREATE INDEX start_pending ON start_publications(objective,run_id)
        WHERE applied=0""",
    """CREATE TABLE start_failures(
        run_id TEXT PRIMARY KEY REFERENCES start_publications(run_id),
        phase TEXT NOT NULL, code TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE start_declared_paths(
        run_id TEXT NOT NULL REFERENCES start_publications(run_id),
        path_key TEXT NOT NULL, path TEXT NOT NULL,
        PRIMARY KEY(run_id,path_key)
    ) WITHOUT ROWID""",
    """CREATE INDEX start_declared_by_name ON start_declared_paths(path_key,run_id)""",
    """CREATE TABLE start_active_paths(
        run_id TEXT NOT NULL REFERENCES start_publications(run_id),
        path_key TEXT NOT NULL, path TEXT NOT NULL, pattern INTEGER NOT NULL CHECK(pattern IN (0,1)),
        PRIMARY KEY(run_id,path_key),
        FOREIGN KEY(run_id,path_key) REFERENCES start_declared_paths(run_id,path_key)
    ) WITHOUT ROWID""",
    """CREATE INDEX start_paths_by_name ON start_active_paths(pattern,path_key,run_id)""",
    """CREATE TABLE start_storage_state(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), project_id TEXT NOT NULL
    )""",
)


def _schema(namespace: str, statements: tuple[str, ...]) -> SchemaDefinition:
    body = {"namespace": namespace, "version": 1, "statements": statements}
    checksum = hashlib.sha256(
        json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    return SchemaDefinition(namespace, 1, statements, "sha256:" + checksum)


START_SCHEMA = _schema("work_start", _STATEMENTS)
# Most projects have no legacy dotted paths. Keep the compatibility lookup
# indexed without rewriting immutable intents, path history or active owners.
_DOT_POSITION = "instr('/' || path_key || '/', '/./')"
DOTTED_PATH_FILTER = f"{_DOT_POSITION}>0"
LEGACY_PATH_INDEX = _schema(
    "work_start_legacy_paths",
    (
        f"CREATE INDEX start_paths_with_dots ON start_active_paths({_DOT_POSITION}) WHERE {DOTTED_PATH_FILTER}",
    ),
)

SPECIAL_DECLARATION = (
    "instr(path_key, '*') OR instr(path_key, '?') OR instr(path_key, '[') OR "
    + DOTTED_PATH_FILTER
)

# Scan only current owners and their declarations, even when the derived cache is incomplete.
ACTIVE_OWNER_INDEX = _schema(
    "work_start_active_owners",
    (
        "CREATE INDEX start_live_owners ON start_publications(run_id,assignment_id) WHERE released=0",
        f"CREATE INDEX start_declared_special ON start_declared_paths(run_id,path_key) WHERE {SPECIAL_DECLARATION}",
    ),
)

TERMINAL_SCHEMA = _schema(
    "work_start_terminal",
    (
        """CREATE TABLE start_terminal_fences(
            run_id TEXT NOT NULL, assignment_id TEXT NOT NULL, capsule_checksum TEXT NOT NULL,
            handoff INTEGER NOT NULL CHECK(handoff IN (0,1)),
            PRIMARY KEY(run_id,assignment_id)
        ) WITHOUT ROWID""",
        """CREATE TRIGGER start_retired_execution BEFORE INSERT ON execution_current
        WHEN EXISTS(SELECT 1 FROM start_terminal_fences WHERE run_id=NEW.run_id AND assignment_id=NEW.task_id)
        BEGIN SELECT RAISE(ABORT,'Work has begun terminal publication'); END""",
    ),
)

# Register the one-time rebuild of derived Windows pattern keys from signed intents.
PATTERN_KEYS = _schema("work_start_reservation_encoding_v2", ())
