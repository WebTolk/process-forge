"""Machine-readable recovery guidance for known storage blockers."""

from __future__ import annotations

from .contracts import JsonObject

_STORAGE_INSPECT = "storage-inspect"
_GUIDANCE = {
    "journal_migration_required": (
        "Legacy journal import required",
        "Inspect the legacy records before importing them into the selected journal.",
        "cli:journal-maintenance inspect",
        "confirm_writers_stopped_before_import",
    ),
    "storage_migration_required": (
        "Storage migration required",
        "Inspect the selected storage before applying the required migration.",
        _STORAGE_INSPECT,
        "confirm_writers_stopped_before_migration",
    ),
    "storage_resume_required": (
        "Storage migration needs to resume",
        "Inspect the migration checkpoint before resuming the same plan.",
        _STORAGE_INSPECT,
        "verify_plan_and_confirm_writers_stopped",
    ),
    "execution_activity_unknown": (
        "Writer activity could not be verified",
        "Check the storage owner and writer activity before deciding on maintenance.",
        "cli:runtime status",
        "verify_storage_owner_and_writer_activity",
    ),
}


def storage_report_remediation(
    report: JsonObject,
    *,
    scope: str,
    kind: str,
    inspect_options: tuple[str, ...],
) -> JsonObject:
    """Use a migration report's verified target facts when they are available."""
    failure = report.get("error")
    code = failure.get("code") if isinstance(failure, dict) else report.get("state")
    if code == "storage_resume_required":
        pending = [
            target
            for target in report.get("targets", ())
            if target["state"] == "pending"
        ]
        if len(pending) == 1:
            scope, kind = pending[0]["scope"], pending[0]["kind"]
    return storage_remediation(
        code, scope=scope, kind=kind, inspect_options=inspect_options
    )


def storage_remediation(
    code: object,
    *,
    scope: str = "unknown",
    kind: str = "unknown",
    inspect_options: tuple[str, ...] = (),
) -> JsonObject:
    """Return additive guidance using the storage facts confirmed by the caller."""
    if not isinstance(code, str) or code not in _GUIDANCE:
        return {}

    if code == "execution_activity_unknown":
        scope, kind = "unknown", "unknown"
    title, description, action_id, operator_action = _GUIDANCE[code]
    next_action: JsonObject = {"id": action_id, "read_only": True}
    if action_id == _STORAGE_INSPECT:
        next_action["entrypoint"] = "tools/migrate-storage.py"
        next_action["arguments"] = ["--inspect", *inspect_options]

    return {
        "remediation": {
            "title": title,
            "description": description,
            "target": {"scope": scope, "kind": kind},
            "next_action": next_action,
            "operator_action": operator_action,
        }
    }
