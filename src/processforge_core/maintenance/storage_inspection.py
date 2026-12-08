"""Inspect pending storage identity checkpoints without opening a database."""

from __future__ import annotations

from ..executions.composition import _fresh_initialization
from ..executions.model import ExecutionError
from .contracts import JsonObject, MaintenanceError, StoreTarget
from .storage_migration import (
    StorageMigrationHost,
    _descriptor,
    _safe,
    _slot,
    storage_owner_root,
    validate_storage_context,
)


def _checkpoint(host: StorageMigrationHost, target: StoreTarget) -> JsonObject | None:
    root = storage_owner_root(host.context, target)
    if target.kind == "main":
        initializer = _fresh_initialization(root)
        if initializer is None or initializer["state"] != "pending":
            return None
        return {"checkpoint": "execution_initializer", "plan_status": "not_applicable"}

    slot = _slot(root, target)
    if slot is None or slot["state"] != "pending":
        return None
    directory = host.service._journal(root, slot["plan_checksum"])
    try:
        # Distinguish an absent file from malformed or unreadable evidence.
        _safe(directory / "plan.json").stat()
    except FileNotFoundError:
        return {"plan_status": "missing", "reason": "migration_source_unavailable"}
    plan = host.service._load(root, slot, target, _descriptor())
    return {"plan_status": "verified", "plan_checksum": plan["plan_checksum"]}


def inspect_checkpoints(
    host: StorageMigrationHost, pending: list[JsonObject] | None = None
) -> list[JsonObject]:
    """Read only the current owner's pending pins and their selected plan files."""
    expected = None if pending is None else {(r["scope"], r["kind"]) for r in pending}
    rows: list[JsonObject] = []
    try:
        targets = validate_storage_context(host.context)
    except (MaintenanceError, ExecutionError, OSError):
        if expected is None:
            raise
        targets = ()
    for target in targets:
        key = (target.scope, target.kind)
        if expected is not None and key not in expected:
            continue
        try:
            facts = _checkpoint(host, target)
        except (MaintenanceError, ExecutionError) as error:
            unavailable = error.code in {
                "migration_source_unavailable",
                "migration_source_changed",
            }
            facts = {
                "plan_status": "unavailable" if unavailable else "invalid",
                "reason": error.code,
            }
        except OSError:
            facts = {
                "plan_status": "unavailable",
                "reason": "migration_source_unavailable",
            }
        if facts is None:
            continue
        rows.append({"scope": target.scope, "kind": target.kind, **facts})
    if expected is not None:
        observed = {(row["scope"], row["kind"]) for row in rows}
        for scope, kind in sorted(expected - observed):
            rows.append(
                {
                    "scope": scope,
                    "kind": kind,
                    "plan_status": "unavailable",
                    "reason": "storage_checkpoint_changed",
                }
            )
    return rows


def checkpoint_report(host: StorageMigrationHost) -> JsonObject:
    rows = inspect_checkpoints(host)
    issue = next((row["reason"] for row in rows if "reason" in row), None)
    return {
        "schema_version": 1,
        "operation": "storage-inspect-checkpoints",
        "status": "blocked" if issue else "inspected",
        "blocked": bool(issue),
        "checkpoints": rows,
        "error": {"code": issue} if issue else None,
    }
