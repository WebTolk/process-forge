"""Operator audit, import and derived-path repair for project Work start storage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..database import SqlStatement
from ..runtime.execution_admission import registry_file_lock
from .context_documents import ContextContractInputs
from .history_catalog import WorkHistoryCatalog
from .reservation_paths import declared_paths, path_key
from .start_import import legacy_publications
from .start_intent import StartIntentError
from .start_store import ScopeOverlap, StartStore


def upgrade_project_history(project: Path, workplace: Path | None) -> None:
    """Apply project-owned migrations when an upgraded Core refreshes this project."""
    from ..project.metadata import ProjectMetadataReader

    flow = ProjectMetadataReader(project).flow_root()
    if not (flow / "data/execution-storage.json").is_file():
        return
    from ..database import DatabaseError
    from ..executions.model import ExecutionError
    from ..maintenance.contracts import MaintenanceError

    try:
        store = StartStore.open(project, workplace)
        with registry_file_lock(
            flow / "runs/.process-execution-start.yaml", stale_after_seconds=0
        ):
            store.initialize()
            WorkHistoryCatalog(store.database, flow).synchronize()
    except (DatabaseError, ExecutionError, StartIntentError) as error:
        raise MaintenanceError(error.code) from error
    except OSError as error:
        raise MaintenanceError("work_history_source_unavailable") from error


def inspect_storage(
    project: Path,
    workplace: Path | None,
    *,
    apply: bool = False,
    rebuild_paths: bool = False,
) -> dict[str, Any]:
    store = StartStore.open(project, workplace)
    with registry_file_lock(
        store.flow / "runs/.process-execution-start.yaml", stale_after_seconds=0
    ):
        if apply:
            store.initialize(repair_marker=True)
            WorkHistoryCatalog(store.database, store.flow).synchronize(
                rescan=rebuild_paths
            )
        if not store.ready():
            if store.ready_stamp.exists():
                raise StartIntentError("work_start_storage_unavailable")
            counts = {"publications": 0, "pending": 0}
            for _, applied, _ in legacy_publications(store.flow, store.project_id):
                counts["publications"] += 1
                counts["pending"] += int(not applied)
            return {"status": "migration_required", **counts}
        return {
            **_audit(store, rebuild_paths and apply),
            "history": WorkHistoryCatalog(store.database, store.flow).status(),
        }


def _audit(store: StartStore, repair: bool) -> dict[str, Any]:
    counts = {"publications": 0, "pending": 0, "active_paths": 0}
    inputs = ContextContractInputs()
    with store.database.transaction() if repair else store.database.read() as session:
        with session.stream(SqlStatement("SELECT * FROM start_publications")) as rows:
            for row in rows:
                intent = store._decode(row)
                run_id = intent["run"]["id"]
                counts["publications"] += 1
                counts["pending"] += int(not row["applied"])
                if row["released"] and not row["applied"]:
                    raise StartIntentError()
                declared = {
                    (path_key(p), p)
                    for p in declared_paths(store.project, intent["assignment"])
                }
                active = {
                    (k, p, int(inputs.assignment_has_glob(p)))
                    for k, p in declared
                    if not row["released"]
                }
                if repair:
                    session.execute(
                        SqlStatement(
                            "DELETE FROM start_active_paths WHERE run_id=?", (run_id,)
                        )
                    )
                    session.execute(
                        SqlStatement(
                            "DELETE FROM start_declared_paths WHERE run_id=?", (run_id,)
                        )
                    )
                    for key, path in declared:
                        session.execute(
                            SqlStatement(
                                "INSERT INTO start_declared_paths VALUES(?,?,?)",
                                (run_id, key, path),
                            )
                        )
                    for key, path, pattern in active:
                        session.execute(
                            SqlStatement(
                                "INSERT INTO start_active_paths VALUES(?,?,?,?)",
                                (run_id, key, path, pattern),
                            )
                        )
                with session.stream(
                    SqlStatement(
                        "SELECT path_key,path FROM start_declared_paths WHERE run_id=?",
                        (run_id,),
                    )
                ) as paths:
                    if {p.values for p in paths} != declared:
                        raise StartIntentError("work_start_paths_invalid")
                with session.stream(
                    SqlStatement(
                        "SELECT path_key,path,pattern FROM start_active_paths WHERE run_id=?",
                        (run_id,),
                    )
                ) as paths:
                    if {p.values for p in paths} != active:
                        raise StartIntentError("work_start_paths_invalid")
                counts["active_paths"] += len(active)
        with session.stream(
            SqlStatement("SELECT * FROM start_publications WHERE released=0")
        ) as owners:
            for owner in owners:
                conflicts = store.conflicts(
                    session, store._decode(owner)["assignment"], ""
                )
                if conflicts:
                    raise ScopeOverlap(conflicts)
    return {"status": "ready", **counts}
