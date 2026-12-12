#!/usr/bin/env python3
"""Inspect storage or perform an explicit, admitted storage migration."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

# Capture the stdlib-only native leaf before any Core/adapter import. Python's
# -B flag does not prevent execution of an existing unchecked bytecode cache.
_native_root = Path(__file__).absolute().parents[1]
_native_module = sys.modules.get("pf_native_control")
if _native_module is None:
    _native_path = _native_root / "tools/pf_native_control.py"
    _native_source = _native_path.read_bytes()
    _native_module = type(sys)("pf_native_control")
    _native_module.__file__ = str(_native_path)
    setattr(_native_module, "_captured_source", _native_source)
    sys.modules["pf_native_control"] = _native_module
    exec(  # nosec B102
        compile(_native_source, str(_native_path), "exec", dont_inherit=True),
        _native_module.__dict__,
    )
_captured_native_source = getattr(_native_module, "_captured_source", None)
if not isinstance(_captured_native_source, bytes):
    # A previously imported unsealed library is a supported source-mode caller.
    # It cannot promote itself to a sealed publication via its current-file hash.
    if getattr(_native_module, "_PUBLICATION_SEAL", None) is not None:
        raise getattr(_native_module, "NativeControlError")()
    _native_entry = None
else:
    _native_entry = getattr(_native_module, "bootstrap_entry")(
        _native_root, trusted_leaf=_captured_native_source
    )


sys.path.insert(0, str(Path(__file__).absolute().parents[1] / "src"))

if TYPE_CHECKING:
    from processforge_core.configuration import ConfigurationProvider
    from processforge_core.maintenance.storage_migration import StorageMigrationHost


def _absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise argparse.ArgumentTypeError("absolute contained path required")
    return path


def main(
    argv: Sequence[str] | None = None,
    *,
    configuration_builder: Callable[..., ConfigurationProvider] | None = None,
    host_factory: Callable[..., StorageMigrationHost] | None = None,
) -> int:
    """Run the native storage migration CLI for the selected project."""
    from pf_native_control import NativeControlError

    from processforge_core.maintenance.storage_migration import StorageMigrationService

    try:
        return _main_in_operation(
            argv, configuration_builder=configuration_builder, host_factory=host_factory
        )
    except NativeControlError as error:
        report = StorageMigrationService._failure(
            StorageMigrationService._report("storage"), error
        )
        print(json.dumps(report, sort_keys=True))
        return 1


def _main_in_operation(
    argv: Sequence[str] | None = None,
    *,
    configuration_builder: Callable[..., ConfigurationProvider] | None = None,
    host_factory: Callable[..., StorageMigrationHost] | None = None,
) -> int:
    """Emit one JSON report for explicit, admitted storage maintenance.

    Factories are native DI seams for host composition and tests. Production
    obtains both cold builders from Core composition, never imports old tools
    or starts Runtime/MCP. A missing factory is a truthful bounded refusal.
    """
    from pf_native_control import operation_lease

    with operation_lease():
        from processforge_core.configuration import ConfigurationProvider
        from processforge_core.maintenance.contracts import MaintenanceError
        from processforge_core.maintenance.project_event_maintenance import (
            run_project_event_migration,
        )
        from processforge_core.maintenance.remediation import (
            HistoryRecoveryError,
            StorageTargetError,
            storage_report_remediation,
        )
        from processforge_core.maintenance.storage_inspection import (
            checkpoint_report,
            inspect_checkpoints,
        )
        from processforge_core.maintenance.storage_migration import (
            StorageMigrationHost,
            StorageMigrationService,
            run_storage_migration,
            validate_storage_context,
        )

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--project-root", type=_absolute)
        parser.add_argument("--workplace-root", type=_absolute)
        parser.add_argument("--device-config", type=_absolute)
        parser.add_argument(
            "--verified-host-backup",
            type=_absolute,
            help="A separate, trusted offline copy of registry.sqlite3 for ambiguous legacy Workplace recovery.",
        )
        parser.add_argument("--evidence-dir", type=_absolute)
        parser.add_argument(
            "--verified-journal-backup",
            type=_absolute,
            help="A separate complete offline Workplace backup with the original journal paths from before import.",
        )
        selectors = parser.add_mutually_exclusive_group()
        selectors.add_argument(
            "--history",
            choices=("project", "workplace"),
            help="Import complete journals into the selected owner's database.",
        )
        selectors.add_argument(
            "--project-database",
            action="store_true",
            help="Consolidate this project's qualified SQLite journals into project_main.",
        )
        selectors.add_argument(
            "--project-events",
            action="store_true",
            help="Select only the enrolled project's SQLite event journal.",
        )
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--inspect", action="store_true")
        modes.add_argument(
            "--inspect-checkpoints",
            action="store_true",
            help="Check pending storage identity plans and initializer metadata without opening SQLite.",
        )
        modes.add_argument("--apply", action="store_true")
        modes.add_argument("--resume", action="store_true")
        parser.add_argument("--json", action="store_true")
        parser.add_argument(
            "--offline-confirmed",
            action="store_true",
            help="Confirm that you stopped PF and its writers for general storage maintenance.",
        )
        args = parser.parse_args(argv)
        if args.project_root is None and args.workplace_root is None:
            parser.error("--project-root or --workplace-root required")
        if args.history and getattr(args, args.history + "_root") is None:
            parser.error("--history requires the root of the selected owner")
        if (args.verified_host_backup or args.verified_journal_backup) and not (
            args.history == "workplace" and (args.resume or args.inspect)
        ):
            parser.error(
                "verified backups require --history workplace with --inspect or --resume"
            )
        if args.project_database and args.project_root is None:
            parser.error("--project-database requires --project-root")
        if args.project_events and (
            args.project_root is None or args.workplace_root is None
        ):
            parser.error(
                "--project-events requires --project-root and --workplace-root"
            )
        owner_scope = "unknown"
        host: StorageMigrationHost | None = None
        effective_config: dict[str, object] = {}
        operation: Literal["inspect", "apply", "resume"] = (
            "apply" if args.apply else "resume" if args.resume else "inspect"
        )
        try:
            if configuration_builder is None or host_factory is None:
                from processforge_core import composition

                configuration_builder = configuration_builder or getattr(
                    composition, "build_configuration_provider", None
                )
                host_factory = host_factory or getattr(
                    composition, "build_storage_migration_host", None
                )
            if configuration_builder is None or host_factory is None:
                raise MaintenanceError("storage_host_factory_unavailable")
            provider = configuration_builder(
                device_config_path=args.device_config,
                workplace_root=args.workplace_root,
                project_root=args.project_root,
            )
            snapshot = provider.snapshot()
            if snapshot.errors:
                raise MaintenanceError("storage_configuration_invalid")
            pinned = ConfigurationProvider.pinned(
                snapshot.config, errors=snapshot.errors
            )
            effective_config = snapshot.config.to_dict()
            host = host_factory(
                project_root=args.project_root,
                workplace_root=args.workplace_root,
                device_config_path=args.device_config,
                configuration=pinned,
                evidence_dir=args.evidence_dir,
                **(
                    {"offline_confirmed": True}
                    if args.offline_confirmed and not args.project_events
                    else {}
                ),
                **({"project_events_only": True} if args.project_events else {}),
            )
            if not isinstance(host, StorageMigrationHost):
                raise MaintenanceError("storage_host_factory_invalid")
            context = (
                host.context
                if args.evidence_dir is not None
                or (args.project_events and operation != "inspect")
                else None
            )
            # Host verifies enrollment, effective target/profile/owner and evidence
            # containment. An explicit selector must stay in owner maintenance roots.
            if args.evidence_dir is not None:
                if context is None:
                    raise AssertionError(
                        "Evidence selection requires a storage context"
                    )
                from processforge_core.maintenance.storage_migration import (
                    storage_owner_root,
                )

                roots = {
                    storage_owner_root(context, t)
                    for t in validate_storage_context(context)
                }
                if not any(
                    args.evidence_dir.is_relative_to(root / "maintenance")
                    and args.evidence_dir != root / "maintenance"
                    for root in roots
                ):
                    raise MaintenanceError("storage_evidence_unsafe")
            unified_events: list[dict[str, object]] = (
                getattr(host.service, "project_journals", lambda _: [])(host.context)
                if args.project_events and not args.inspect_checkpoints
                else []
            )
            if args.inspect_checkpoints:
                result = checkpoint_report(host, effective_config)
            elif unified_events:
                result = StorageMigrationService._report("storage-" + operation)
                result.update(status="ready", phase="ready", targets=unified_events)
                result["per_target_counts"]["ready"] = len(unified_events)
            elif args.history:
                from processforge_core.history.migration import migrate
                from processforge_core.history.store import History

                owner = History(
                    getattr(args, args.history + "_root"),
                    args.history,
                    args.workplace_root,
                    pinned,
                )
                if operation == "inspect":
                    result = migrate(
                        owner,
                        apply=False,
                        resume=bool(
                            args.verified_host_backup or args.verified_journal_backup
                        ),
                        verified_host_backup=args.verified_host_backup,
                        verified_journal_backup=args.verified_journal_backup,
                    )
                else:
                    with host.service._admitted_gate(
                        host.context, owner.directory, None
                    ):
                        if host.service.safety(host.context).state != "proven":
                            raise MaintenanceError(
                                "storage_offline_confirmation_required"
                            )
                        result = migrate(
                            owner,
                            apply=True,
                            host=host,
                            resume=operation == "resume",
                            verified_host_backup=args.verified_host_backup,
                            verified_journal_backup=args.verified_journal_backup,
                        )
            elif args.project_database:
                from processforge_core.maintenance.project_database import consolidate

                try:
                    result = consolidate(host, operation)
                except MaintenanceError as error:
                    if error.code != "journal_migration_required":
                        raise
                    try:
                        selected = validate_storage_context(host.context)
                    except (MaintenanceError, OSError):
                        selected = ()
                    if any(t.scope == "project" and t.kind == "main" for t in selected):
                        owner_scope = "project"
                    raise
            elif not args.project_events:
                result = run_storage_migration(host, operation=operation)
            elif operation == "inspect":
                result = run_project_event_migration(
                    host, operation=operation, offline_confirmed=False
                )
            else:
                from processforge_core.maintenance.project_event_coordinator import (
                    run_online_project_event_migration,
                )
                from processforge_core.maintenance.project_event_maintenance import (
                    selected_project_event_target,
                )

                if (
                    context is None
                    or context.project_root is None
                    or context.workplace_root is None
                ):
                    raise MaintenanceError("storage_project_event_target_invalid")
                result = run_online_project_event_migration(
                    project_root=context.project_root,
                    workplace_root=context.workplace_root,
                    device_config_path=context.device_config_path,
                    configuration=pinned,
                    operation=operation,
                    expected_target=selected_project_event_target(context),
                )
        except Exception as error:
            result = StorageMigrationService._failure(
                StorageMigrationService._report(
                    "storage-inspect-checkpoints"
                    if args.inspect_checkpoints
                    else "storage-" + operation
                ),
                error,
            )
            if isinstance(error, StorageTargetError):
                result["selected_target"] = error.selected_target
            if isinstance(error, HistoryRecoveryError):
                result["error"].update(reason=error.reason, inputs=error.inputs)
        if (
            host is not None
            and (result.get("error") or {}).get("code") == "storage_resume_required"
        ):
            pending = [
                row
                for row in result.get("targets", ())
                if row.get("state") == "pending"
            ]
            if not pending and result.get("selected_target"):
                pending = [result["selected_target"]]
            if pending:
                result["checkpoints"] = inspect_checkpoints(
                    host, effective_config, pending
                )
        if args.project_events:
            result["requested_target"] = {"kind": "events", "scope": "project"}
        elif args.project_database:
            result["requested_target"] = {
                "kind": "project_database",
                "scope": "project",
            }
        elif args.history:
            result["requested_target"] = {"kind": "history", "scope": args.history}
        result.update(
            storage_report_remediation(
                result,
                owner_scope=owner_scope,
                bindings=tuple(
                    name
                    for name in (
                        "project_root",
                        "workplace_root",
                        "device_config",
                        "verified_host_backup",
                        "verified_journal_backup",
                    )
                    if getattr(args, name) is not None
                ),
                inspect_options=("--project-events",) if args.project_events else (),
            )
        )
        print(
            json.dumps(
                result,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        )
        return 1 if result.get("blocked") or result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
