"""Transaction snapshots and their replayable current state in owner history."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..common.yaml_io import load_yaml_document
from ..history.store import History
from ..maintenance.contracts import MaintenanceError
from .plans import AuthoringPlan


def owner(runtime: Path) -> History:
    """Resolve the history owner for the authoring transaction runtime."""
    if runtime.name != "runtime":
        raise MaintenanceError("history_runtime_root_invalid")
    if runtime.parent.name == ".pf":
        return History(runtime.parent.parent, "project")
    return History(runtime.parent, "workplace")


def store_snapshot(
    con: sqlite3.Connection, history: History, tx: str, record: dict[str, Any]
) -> int:
    """Capture the journal snapshot for the selected transaction."""
    if record.get("transaction_id") != tx or not isinstance(record.get("state"), str):
        raise MaintenanceError("history_authoring_identity_invalid")
    seq = history.insert(con, "authoring_transaction", tx, record)
    con.execute(
        "INSERT INTO history_authoring_heads VALUES(?,?,?) ON CONFLICT(tx) DO UPDATE SET state=excluded.state,seq=excluded.seq",
        (tx, record["state"], seq),
    )
    return seq


class AuthoringJournalStore:
    """Read and persist snapshots of an authoring transaction."""

    def read(self, path: Path) -> dict[str, Any]:
        """Read an authoring journal from the bound history owner."""
        history = owner(path.parents[2])
        with history.connection() as con:
            if con is not None:
                row = con.execute(
                    "SELECT record FROM history_authoring_heads h JOIN history_records r ON h.seq=r.seq WHERE h.tx=?",
                    (path.parent.name,),
                ).fetchone()
                return json.loads(row[0]) if row else {}
        return load_yaml_document(path)

    def write_data(self, path: Path, journal: dict[str, Any]) -> None:
        """Persist an authoring journal update through its history owner."""
        history = owner(path.parents[2])
        with history.write_connection() as con:
            store_snapshot(con, history, path.parent.name, journal)

    def write(self, plan: AuthoringPlan, journal: dict[str, Any]) -> None:
        """Persist the current authoring plan transaction journal."""
        path = (
            plan.runtime_root
            / "authoring-transactions"
            / plan.transaction_id
            / "journal.yaml"
        )
        self.write_data(path, journal)
