"""Build disposable Workplace registries and representative v1 sessions."""

from pathlib import Path
from uuid import UUID

from processforge_core.database import Database, SchemaDefinition, SchemaManager
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MigrationSafety
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.state_contracts import Source
from processforge_core.runtime.workplace_state import SCHEMA

APPROVAL = MigrationSafety("proven", "freeze-1", ("isolated-test",))
SESSION = {
    "schema_version": 1,
    "agent_id": "a",
    "session_id": "s",
    "project_id": "p",
    "task_id": "task",
    "last_seen_at": "1970-01-01T00:00:10Z",
    "heartbeat_ttl_seconds": 20,
    "roles": ["author"],
    "capabilities": [],
    "status": "online",
}
STANDALONE = dict(
    SESSION,
    project_id="",
    project_root="",
    project_root_ref="",
    process_id="",
    run_id="",
    task_id="",
    started_at=SESSION["last_seen_at"],
)


def prepared_workplace(
    tmp_path: Path, owner: str, *schemas: SchemaDefinition
) -> tuple[Database, Source]:
    """Prepare a fresh registry, history, and one explicitly bound owner."""
    HostRegistry(tmp_path).initialize_new_workplace()
    history = History(tmp_path, "workplace")
    with history.write_connection() as con:
        SchemaManager._register(con, (SCHEMA, *schemas))
        con.execute(
            "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,1)", (owner,)
        )
    database = history.database()
    assert database is not None
    store_id = database.target.identity.store_id
    assert store_id is not None
    return database, Source(owner, str(UUID(store_id)), 1)
