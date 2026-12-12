"""Inspect pending storage identity checkpoints without opening a database."""

from __future__ import annotations

from pathlib import Path
from time import monotonic

from ..executions.composition import _fresh_initialization
from ..executions.model import ExecutionError
from ..project.metadata import declared_workplace_id
from ..resources.local_search import index_path
from . import project_event_coordinator as online_events
from .contracts import (
    JsonObject,
    MaintenanceError,
    StorageMigrationContext,
    StoreTarget,
)
from .execution_migration import _hash, _read
from .fresh_project import _domain, _physical, _selected
from .storage_migration import (
    StorageMigrationHost,
    _descriptor,
    _safe,
    _slot,
    storage_owner_root,
    validate_storage_context,
)


def _domain_initializer(
    host: StorageMigrationHost, root: Path, target: StoreTarget, slot: JsonObject
) -> bool:
    if host.service._selector(root, target).exists():
        return False
    if target.scope == "project" and target.kind in {"events", "raw", "search"}:
        receipt = _selected(host, target)
        if receipt is None or (
            receipt["schema_version"] == 2 and target.kind in {"events", "raw"}
        ):
            return False
        domain = _domain(receipt, target)
        return domain["store_id"] == slot["store_id"] and slot[
            "plan_checksum"
        ] == _hash({"creation_id": receipt["creation_id"], "domain": domain})
    if target.scope != "workplace" or target.kind != "search":
        return False
    return (
        target.target == index_path(root, root)
        and declared_workplace_id(_safe(root / "workplace.yaml")) == target.owner_id
        and slot["plan_checksum"]
        == _hash(
            {
                "initializer": "workplace-search",
                "root_identity": _physical(root),
                "owner_id": target.owner_id,
                "target_relative_path": target.target_relative_path,
                "store_id": slot["store_id"],
            }
        )
    )


def _online_plan(
    host: StorageMigrationHost,
    root: Path,
    target: StoreTarget,
    slot: JsonObject,
    effective_config: JsonObject,
) -> JsonObject:
    evidence = online_events._discover(root, target, monotonic() + 30.0)
    if (
        evidence is None
        or evidence.slot != slot
        or evidence.plan["migration_id"] != online_events.MIGRATION_ID
    ):
        raise MaintenanceError("storage_project_event_evidence_conflict")
    context = host.context
    selected = StorageMigrationContext(
        context.project_root,
        context.workplace_root,
        context.device_config_path,
        (target,),
    )
    generation = online_events._generation(
        "project_events_v2", selected, effective_config
    )
    online_events._authentic_plan(
        evidence.plan,
        {online_events.MIGRATION_ID: _hash(online_events._online_descriptor())},
        {online_events.MIGRATION_ID: (generation,)},
        lambda: generation,  # The released-generation fallback is only used for v1.
    )
    return evidence.plan


def _checkpoint(
    host: StorageMigrationHost, target: StoreTarget, effective_config: JsonObject
) -> JsonObject | None:
    root = storage_owner_root(host.context, target)
    if target.kind == "main":
        initializer = _fresh_initialization(root)
        if initializer is None or initializer["state"] != "pending":
            return None
        return {"checkpoint": "execution_initializer", "plan_status": "not_applicable"}

    slot = _slot(root, target)
    if slot is None or slot["state"] != "pending":
        return None
    if _domain_initializer(host, root, target, slot):
        return {"checkpoint": "domain_initializer", "plan_status": "not_applicable"}
    directory = host.service._journal(root, slot["plan_checksum"])
    path = _safe(directory / "plan.json")
    try:
        # Distinguish an absent file from malformed or unreadable evidence.
        path.stat()
    except FileNotFoundError:
        return {"plan_status": "missing", "reason": "migration_source_unavailable"}
    if (target.scope, target.kind) == ("project", "events") and _read(path).get(
        "migration_id"
    ) == online_events.MIGRATION_ID:
        plan = _online_plan(host, root, target, slot, effective_config)
        return {
            "checkpoint": "online_project_events",
            "plan_status": "verified",
            "plan_checksum": plan["plan_checksum"],
        }
    plan = host.service._load(root, slot, target, _descriptor())
    return {"plan_status": "verified", "plan_checksum": plan["plan_checksum"]}


def inspect_checkpoints(
    host: StorageMigrationHost,
    effective_config: JsonObject,
    pending: list[JsonObject] | None = None,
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
            facts = _checkpoint(host, target, effective_config)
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


def checkpoint_report(
    host: StorageMigrationHost, effective_config: JsonObject
) -> JsonObject:
    """Read the retained storage migration checkpoint report."""
    rows = inspect_checkpoints(host, effective_config)
    issue = next((row["reason"] for row in rows if "reason" in row), None)
    return {
        "schema_version": 1,
        "operation": "storage-inspect-checkpoints",
        "status": "blocked" if issue else "inspected",
        "blocked": bool(issue),
        "checkpoints": rows,
        "error": {"code": issue} if issue else None,
    }
