"""Machine-readable recovery guidance for known storage blockers."""

from __future__ import annotations

from .contracts import JsonObject, MaintenanceError, StoreTarget

_STORAGE_INSPECT = "script:tools/migrate-storage.py"
_HISTORY_RECOVERY = {
    "history_backup_invalid",
    "history_workplace_registry_missing",
    "history_source_inventory_required",
}
_GUIDANCE = {
    "history_source_inventory_required": (
        "Original Workplace journal inventory required",
        "Keep writers stopped. Restore the original journal files at their original relative paths. For --resume, pass --verified-journal-backup with a separate complete Workplace backup taken before the interrupted import. PF verifies every journal path and its bytes before continuing.",
        _STORAGE_INSPECT,
        "verify_complete_preimport_journal_backup",
    ),
    "history_backup_invalid": (
        "History recovery evidence does not match",
        "Restore the original journal bytes at their recorded paths and verify the backup from the interrupted import.",
        _STORAGE_INSPECT,
        "restore_and_verify_history_backups",
    ),
    "history_workplace_registry_missing": (
        "Workplace Host registry is missing",
        "Keep writers stopped and restore the Host registry from the same migration before resuming.",
        _STORAGE_INSPECT,
        "restore_workplace_host_registry",
    ),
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


class HistoryRecoveryError(MaintenanceError):
    """Report all independent backups needed to verify an interrupted Workplace import."""

    def __init__(self, inputs: dict[str, str]) -> None:
        """Resolve the recorded remediation binding for the selected scope."""
        binding = next(
            name
            for state in ("mismatch", "invalid", "required")
            for name, result in inputs.items()
            if result == state
        )
        self.reason = binding.removeprefix("verified_") + "_" + inputs[binding]
        self.inputs = inputs
        super().__init__(
            "history_source_inventory_required"
            if self.reason == "journal_backup_required"
            else "history_backup_invalid"
        )


_BACKUP_GUIDANCE = {
    "host_checkpoint_mismatch": (
        "Active Workplace Host registry differs from its migration checkpoint",
        "restore_checkpointed_workplace_host",
    ),
    "host_backup_required": (
        "Original Workplace Host backup required",
        "verify_original_host_backup",
    ),
    "host_backup_invalid": (
        "Workplace Host backup does not match the interrupted import",
        "restore_and_verify_original_host_backup",
    ),
    "journal_backup_required": (
        "Complete pre-import Workplace journal backup required",
        "verify_complete_preimport_journal_backup",
    ),
    "journal_backup_invalid": (
        "Workplace journal backup has a different owner or source set",
        "restore_and_verify_original_journal_backup",
    ),
}


class StorageTargetError(MaintenanceError):
    """Report a blocker detected while checking one owner-selected target."""

    def __init__(self, code: str, target: StoreTarget) -> None:
        """Record the stable public error code for a remediation refusal."""
        super().__init__(code)
        self.selected_target = {"scope": target.scope, "kind": target.kind}


def storage_report_remediation(
    report: JsonObject,
    *,
    bindings: tuple[str, ...],
    owner_scope: str = "unknown",
    inspect_options: tuple[str, ...] = (),
) -> JsonObject:
    """Derive the subject from the owner report and preserve partial knowledge."""
    failure = report.get("error")
    code = failure.get("code") if isinstance(failure, dict) else report.get("state")
    scope, kind = owner_scope, "unknown"
    pending = [
        row for row in report.get("targets", ()) if row.get("state") == "pending"
    ]
    selected = report.get("selected_target")
    requested = report.get("requested_target")
    if isinstance(selected, dict) and "scope" in selected and "kind" in selected:
        scope, kind = selected["scope"], selected["kind"]
    elif (
        isinstance(code, str)
        and code in _HISTORY_RECOVERY
        and isinstance(requested, dict)
        and requested.get("kind") == "history"
        and requested.get("scope") in {"workplace", "project"}
    ):
        scope, kind = requested["scope"], "history"
    elif code == "storage_resume_required" and pending:
        scopes = {row["scope"] for row in pending}
        kinds = {row["kind"] for row in pending}
        scope = next(iter(scopes)) if len(scopes) == 1 else "unknown"
        kind = next(iter(kinds)) if len(kinds) == 1 else "unknown"
    elif report.get("operation") in {
        "project-database-inspect",
        "project-database-apply",
        "project-database-resume",
    }:
        # The consolidation report is emitted only after the project owner is bound.
        scope = "project"
    guidance = storage_remediation(
        code, scope=scope, kind=kind, bindings=bindings, inspect_options=inspect_options
    )
    if (
        guidance
        and isinstance(failure, dict)
        and failure.get("reason") in _BACKUP_GUIDANCE
    ):
        inputs = failure["inputs"]
        recovery = guidance["remediation"]
        title, action = _BACKUP_GUIDANCE[failure["reason"]]
        description = ["Keep writers stopped."]
        if failure["reason"] == "host_checkpoint_mismatch":
            description.append(
                "Restore the active Host registry from its exact offline backup at the interrupted checkpoint."
            )
        if "verified_host_backup" in inputs:
            description.append(
                "Supply --verified-host-backup with a separate offline registry.sqlite3 matching the exact interrupted Host state."
            )
        if "verified_journal_backup" in inputs:
            description.append(
                "Supply --verified-journal-backup with a complete pre-import backup of this Workplace and restore every journal at its original path."
            )
        description.append(
            "Inspect with these bindings, then use the same bindings with --resume --offline-confirmed."
        )
        recovery.update(
            title=title, description=" ".join(description), operator_action=action
        )
        recovery["next_action"]["context_arguments"].update(
            {
                "--" + name.replace("_", "-"): name
                for name in ("verified_host_backup", "verified_journal_backup")
                if name in inputs
            }
        )
    if code == "storage_resume_required" and guidance:
        checkpoints = report.get("checkpoints", [])
        if checkpoints:
            recovery = guidance["remediation"]
            recovery["checkpoints"] = checkpoints
            if any(
                row["plan_status"] in {"missing", "invalid", "unavailable"}
                for row in checkpoints
            ):
                recovery["description"] = (
                    "The pending checkpoint could not be verified. Recover the matching original plan before resuming."
                )
                recovery["operator_action"] = "recover_and_verify_original_plan"
            elif len({row.get("checkpoint") for row in checkpoints}) > 1:
                recovery["description"] = (
                    "Inspect each pending checkpoint and resume it with its owning migration or initializer."
                )
                recovery["operator_action"] = "verify_each_checkpoint_before_resuming"
            elif checkpoints[0].get("checkpoint") == "online_project_events":
                recovery["description"] = (
                    "The online event plan is verified. Resume it with --project-events --resume for the same project and workplace with a compatible Runtime."
                )
                recovery["operator_action"] = (
                    "resume_project_events_with_compatible_runtime"
                )
            elif checkpoints[0].get("checkpoint") == "domain_initializer":
                recovery["description"] = (
                    "First creation of a storage domain is pending. Confirm its writers have stopped, then run --resume --offline-confirmed with the same roots."
                )
                recovery["operator_action"] = (
                    "confirm_writers_stopped_before_resuming_initializer"
                )
            elif checkpoints[0].get("checkpoint") == "execution_initializer":
                recovery["description"] = (
                    "A fresh execution initializer is pending. Inspect its owner and writer activity before recovery."
                )
                recovery["operator_action"] = "verify_pending_execution_initializer"
    return guidance


def storage_remediation(
    code: object,
    *,
    scope: str = "unknown",
    kind: str = "unknown",
    bindings: tuple[str, ...] = ("project_root",),
    optional_bindings: tuple[str, ...] = (),
    inspect_options: tuple[str, ...] = (),
) -> JsonObject:
    """Return additive guidance using the storage facts confirmed by the caller."""
    if not isinstance(code, str) or code not in _GUIDANCE:
        return {}

    if code == "execution_activity_unknown":
        scope, kind = "unknown", "unknown"
    title, description, action_id, operator_action = _GUIDANCE[code]
    if code in _HISTORY_RECOVERY:
        if kind != "history" or scope not in {"project", "workplace"}:
            return {}
        if code == "history_backup_invalid" and scope == "workplace":
            description += (
                " If the older importer left no Host checkpoint, use --verified-host-backup"
                " with an independent offline copy known to contain the Host state at the interruption."
            )
    next_action: JsonObject = {"id": action_id, "read_only": True}
    if action_id == _STORAGE_INSPECT:
        next_action.update(
            kind="script",
            entrypoint="tools/migrate-storage.py",
            arguments=["--history", scope, "--inspect"]
            if code in _HISTORY_RECOVERY
            else ["--inspect-checkpoints", *inspect_options],
            context_arguments={
                "--" + name.replace("_", "-"): name for name in bindings
            },
        )
        if optional_bindings:
            next_action["optional_context_arguments"] = {
                "--" + name.replace("_", "-"): name for name in optional_bindings
            }

    return {
        "remediation": {
            "title": title,
            "description": description,
            "target": {"scope": scope, "kind": kind},
            "next_action": next_action,
            "operator_action": operator_action,
        }
    }
