"""Lossless archive of project Work documents and their ordered relationships."""

from ..database import SqlSession, SqlStatement
from .start_schema import _schema

HISTORY_SCHEMA = _schema(
    "work_journal_history",
    (
        """CREATE TABLE journal_history_state(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), project_id TEXT NOT NULL
        )""",
        """CREATE TABLE journal_runs(
            id TEXT PRIMARY KEY, objective TEXT NOT NULL, status TEXT NOT NULL,
            digest TEXT NOT NULL, source BLOB NOT NULL
        ) WITHOUT ROWID""",
        """CREATE TABLE journal_assignments(
            id TEXT PRIMARY KEY, run_id TEXT NOT NULL, objective TEXT NOT NULL, status TEXT NOT NULL,
            digest TEXT NOT NULL, source BLOB NOT NULL
        ) WITHOUT ROWID""",
        """CREATE TABLE journal_members(
            run_id TEXT NOT NULL REFERENCES journal_runs(id), ordinal INTEGER NOT NULL,
            assignment_id TEXT NOT NULL, PRIMARY KEY(run_id,ordinal)
        ) WITHOUT ROWID""",
        "CREATE INDEX journal_run_goal ON journal_runs(objective,id)",
        "CREATE INDEX journal_assignment_goal ON journal_assignments(objective,id)",
        "CREATE INDEX journal_assignment_status ON journal_assignments(status,id)",
        "CREATE INDEX journal_member_assignment ON journal_members(assignment_id,run_id,ordinal)",
    ),
)

HISTORY_FILES = _schema(
    "work_journal_file_tracking",
    (
        """CREATE TABLE journal_assignment_files(
            assignment_id TEXT PRIMARY KEY REFERENCES journal_assignments(id),
            signature TEXT NOT NULL
        ) WITHOUT ROWID""",
        "CREATE TABLE journal_file_tracking_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
    ),
)

HISTORY_RETIREMENTS = _schema(
    "work_journal_standalone_retirements",
    (
        "CREATE TABLE journal_retirement_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
        """CREATE TRIGGER journal_retired_allocation BEFORE INSERT ON execution_attempts
            WHEN NEW.phase='prepared' AND NEW.source_path IS NULL AND (
                NOT EXISTS(SELECT 1 FROM journal_retirement_state WHERE singleton=1)
                OR EXISTS(SELECT 1 FROM start_terminal_fences
                          WHERE run_id=NEW.run_id AND assignment_id=NEW.task_id))
            BEGIN SELECT RAISE(ABORT,'Work is not admitted for an attempt'); END""",
    ),
)


HISTORY_READMISSIONS = _schema(
    "work_journal_readmissions",
    (
        "CREATE TABLE journal_readmission_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
        """CREATE TABLE journal_readmission_projections(
            run_id TEXT NOT NULL, assignment_id TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(assignment_id,digest,run_id),
            FOREIGN KEY(run_id,assignment_id) REFERENCES start_terminal_fences(run_id,assignment_id)
                ON DELETE CASCADE
        ) WITHOUT ROWID""",
    ),
)

PREPUBLICATION_IDENTITY = _schema(
    "work_journal_prepublication_identity",
    (
        # Older rows mix staged files with identities inferred during import.
        # Only the writer can attest to the file before its atomic publication.
        "ALTER TABLE journal_provisional_files ADD COLUMN witnessed INTEGER NOT NULL DEFAULT 0 CHECK(witnessed IN (0,1))",
    ),
)

MISSING_MEMBERS = _schema(
    "work_journal_missing_terminal_members",
    (
        "CREATE TABLE journal_missing_member_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
        """CREATE TABLE journal_missing_terminal_members(
            run_id TEXT NOT NULL, assignment_id TEXT NOT NULL, PRIMARY KEY(run_id,assignment_id),
            FOREIGN KEY(run_id,assignment_id) REFERENCES start_terminal_fences(run_id,assignment_id)
                ON DELETE CASCADE
        ) WITHOUT ROWID""",
    ),
)

ARCHIVED_MEMBER_RETIREMENTS = _schema(
    "work_journal_archived_member_retirements",
    # Reconcile both sides of existing catalogs before the allocation trigger reopens.
    ("DELETE FROM journal_retirement_state",),
)

ASSIGNMENT_RETIREMENT_CHECKPOINT = _schema(
    "work_journal_assignment_retirement_checkpoint",
    (
        "CREATE TABLE journal_assignment_retirement_checkpoint(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
        # The following Run migrations temporarily close the allocation gate.
        # Remember whether Assignment retirements were already accounted for.
        """INSERT INTO journal_assignment_retirement_checkpoint
           SELECT singleton FROM journal_retirement_state WHERE NOT EXISTS(
               SELECT 1 FROM pf_schema_versions WHERE namespace='work_journal_verified_member_readmissions')""",
        """CREATE TRIGGER journal_consume_assignment_checkpoint AFTER INSERT ON journal_retirement_state
           BEGIN DELETE FROM journal_assignment_retirement_checkpoint; END""",
    ),
)

VERIFIED_MEMBER_READMISSIONS = _schema(
    "work_journal_verified_member_readmissions",
    # Older ready catalogs could clear a release while archiving a terminal Run.
    ("DELETE FROM journal_retirement_state",),
)

CLOSED_RUN_OWNERS = _schema(
    "work_journal_closed_run_owners",
    (
        "CREATE INDEX journal_assignment_run ON journal_assignments(run_id,id)",
        # Replay the archived Run before importing newer files. Previously confirmed
        # Assignment readmissions must survive this Run-only repair.
        """INSERT OR IGNORE INTO journal_assignment_retirement_checkpoint
           SELECT singleton FROM journal_retirement_state""",
        "DELETE FROM journal_retirement_state",
    ),
)

HISTORY_SCHEMAS = (
    HISTORY_SCHEMA,
    HISTORY_FILES,
    HISTORY_RETIREMENTS,
    HISTORY_READMISSIONS,
    _schema(
        "work_journal_readmission_sources",
        (
            "CREATE TABLE journal_readmission_source_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
        ),
    ),
    _schema(
        "work_journal_provisional_files",
        (
            "CREATE TABLE journal_provisional_file_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1))",
            """CREATE TABLE journal_provisional_files(
                run_id TEXT NOT NULL, assignment_id TEXT NOT NULL, digest TEXT NOT NULL, file_key TEXT NOT NULL,
                PRIMARY KEY(assignment_id,digest,file_key,run_id),
                FOREIGN KEY(run_id,assignment_id) REFERENCES start_terminal_fences(run_id,assignment_id)
                    ON DELETE CASCADE
            ) WITHOUT ROWID""",
        ),
    ),
    PREPUBLICATION_IDENTITY,
    MISSING_MEMBERS,
    ASSIGNMENT_RETIREMENT_CHECKPOINT,
    ARCHIVED_MEMBER_RETIREMENTS,
    VERIFIED_MEMBER_READMISSIONS,
    CLOSED_RUN_OWNERS,
)


def retirements_ready(sql: SqlSession) -> bool:
    return (
        sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_retirement_state'"
            )
        )
        is not None
        and sql.fetch_one(
            SqlStatement("SELECT 1 FROM journal_retirement_state WHERE singleton=1")
        )
        is not None
    )


def readmission_sources_ready(sql: SqlSession) -> bool:
    return (
        sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM pf_schema_versions WHERE namespace=? AND version=? AND checksum=?",
                (
                    PREPUBLICATION_IDENTITY.namespace,
                    PREPUBLICATION_IDENTITY.version,
                    PREPUBLICATION_IDENTITY.checksum,
                ),
            )
        )
        is not None
        and sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM journal_provisional_file_state WHERE singleton=1"
            )
        )
        is not None
    )


def missing_members_ready(sql: SqlSession) -> bool:
    return (
        sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM pf_schema_versions WHERE namespace=? AND version=? AND checksum=?",
                (
                    CLOSED_RUN_OWNERS.namespace,
                    CLOSED_RUN_OWNERS.version,
                    CLOSED_RUN_OWNERS.checksum,
                ),
            )
        )
        is not None
        and sql.fetch_one(
            SqlStatement("SELECT 1 FROM journal_missing_member_state WHERE singleton=1")
        )
        is not None
    )


def admission_history_ready(sql: SqlSession) -> bool:
    return (
        retirements_ready(sql)
        and readmission_sources_ready(sql)
        and missing_members_ready(sql)
    )


def remember_missing_member(sql: SqlSession, run_id: str, assignment_id: str) -> None:
    """Keep the ordinary execution fence even before its Assignment can supply a capsule."""
    created = sql.execute(
        SqlStatement(
            """INSERT INTO start_terminal_fences(run_id,assignment_id,capsule_checksum,handoff)
           SELECT ?,?,'',0 WHERE NOT EXISTS(SELECT 1 FROM journal_assignments WHERE id=?)
           AND NOT EXISTS(SELECT 1 FROM start_publications WHERE assignment_id=?)
           ON CONFLICT(run_id,assignment_id) DO NOTHING""",
            (run_id, assignment_id, assignment_id, assignment_id),
        )
    )
    if created.affected_rows == 1:
        sql.execute(
            SqlStatement(
                "INSERT INTO journal_missing_terminal_members VALUES(?,?)",
                (run_id, assignment_id),
            )
        )


def missing_member_fence(sql: SqlSession, run_id: str, assignment_id: str) -> bool:
    # Terminal publication is supported on projects that have never imported a journal.
    return (
        sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_missing_terminal_members'"
            )
        )
        is not None
        and sql.fetch_one(
            SqlStatement(
                "SELECT 1 FROM journal_missing_terminal_members WHERE run_id=? AND assignment_id=?",
                (run_id, assignment_id),
            )
        )
        is not None
    )


def bind_missing_member(
    sql: SqlSession, run_id: str, assignment_id: str, checksum: str
) -> None:
    if missing_member_fence(sql, run_id, assignment_id):
        sql.execute(
            SqlStatement(
                "UPDATE start_terminal_fences SET capsule_checksum=? WHERE run_id=? AND assignment_id=? AND handoff=0",
                (checksum, run_id, assignment_id),
            )
        )
        sql.execute(
            SqlStatement(
                "DELETE FROM journal_missing_terminal_members WHERE run_id=? AND assignment_id=?",
                (run_id, assignment_id),
            )
        )


def stage_readmission(
    sql: SqlSession,
    run_id: str,
    assignment_id: str,
    checksum: str,
    digest: str,
    file_key: str,
) -> None:
    sql.execute(
        SqlStatement(
            """INSERT INTO journal_provisional_files(run_id,assignment_id,digest,file_key,witnessed)
           SELECT run_id,assignment_id,?,?,1 FROM start_terminal_fences
           WHERE run_id=? AND assignment_id=? AND capsule_checksum=? AND handoff=0
            ON CONFLICT(assignment_id,digest,file_key,run_id) DO UPDATE SET witnessed=1""",
            (digest, file_key, run_id, assignment_id, checksum),
        )
    )
