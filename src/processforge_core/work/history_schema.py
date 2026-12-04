"""Lossless archive of project Work documents and their ordered relationships."""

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
