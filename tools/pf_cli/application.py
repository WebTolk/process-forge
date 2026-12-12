"""Execute one CLI invocation using the published parser and handlers."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from pf_cli.forge_work import ForgeWorkError
from processforge_core import diagnostics
from processforge_core.operations.result import CommandOutput
from processforge_core.sqlite_storage import JournalError


def command_output(args: argparse.Namespace) -> CommandOutput:
    """Read the output supplied by the caller or use the CLI's stdout."""
    output = getattr(args, "_command_output", None)
    return output if isinstance(output, CommandOutput) else CommandOutput(sys.stdout)


class CliApplication:
    """Own invocation ordering; command policy stays with existing handlers."""

    def __init__(
        self,
        *,
        parser_factory: Callable[[], argparse.ArgumentParser],
        project_id_resolver: Callable[[Path], str],
        entry_file: str | Path,
    ) -> None:
        """Bind the CLI application to its parser and command output."""
        self._parser_factory = parser_factory
        self._project_id_resolver = project_id_resolver
        self._entry_file = entry_file

    def run(
        self, argv: list[str] | None = None, *, output: CommandOutput | None = None
    ) -> int:
        """Parse the arguments and dispatch the selected command."""
        parser = self._parser_factory()
        args = parser.parse_args(argv)
        if output is not None:
            args._command_output = output
        # Installation replacement must run after invocation/diagnostic scopes
        # have unwound. It owns its explicit updater boundary separately.
        if (
            args.command == "core-update"
            and (
                getattr(args, "core_update_command", "") == "apply"
                or (
                    getattr(args, "core_update_command", "") == "repair"
                    and getattr(args, "resume", False)
                )
            )
        ) or (
            args.command in {"runtime", "server"}
            and getattr(args, "runtime_command", "") in {"serve", "run"}
        ):
            # Long-lived dispatch owns short startup/request/cycle/final scopes.
            return args.func(args)
        # Stage selection can run under the normal invocation leases. An external
        # Core installer needs those leases released before replacing this client.
        if args.command == "update" and getattr(args, "update_command", "") == "apply":
            args._deferred_core_update = None
        with ExitStack() as operation:
            from pf_native_control import current_entry

            entry = current_entry()
            if entry is not None:
                operation.enter_context(entry.operation())
            if args.command.partition("-")[0] in {"work", "continuation"}:
                from processforge_core.project.coordination_state import (
                    bind_work_executor,
                )

                bind_work_executor(operation, "garage")
            if args.command != "config":
                from processforge_core.project.configuration_inputs import (
                    configuration_operation,
                )
                from processforge_core.project.metadata import ProjectMetadataReader

                value = getattr(args, "project_root", None)
                # Repeatable roots stay with the handler; never pin one project's
                # configuration across a batch of independently selected roots.
                project = (
                    Path(value).expanduser().resolve()
                    if value and not isinstance(value, list)
                    else None
                )
                value = getattr(args, "workplace_root", None) or getattr(
                    args, "workplace", None
                )
                workplace = Path(value).expanduser().resolve() if value else None
                if workplace is not None and workplace.name == "workplace.yaml":
                    workplace = workplace.parent
                if project is not None:
                    declared = ProjectMetadataReader(project).workplace_manifest()
                    if declared is not None:
                        if (
                            workplace is not None
                            and workplace != declared.parent.resolve()
                        ):
                            raise SystemExit("FAIL: configuration_scope_invalid")
                        workplace = declared.parent.resolve()
                if project is not None or workplace is not None:
                    operation.enter_context(
                        configuration_operation(
                            project,
                            workplace,
                            device_config_path=getattr(
                                args, "device_config_path", None
                            ),
                        )
                    )
            result = self._run_parsed(parser, args)
        install_core = getattr(args, "_deferred_core_update", None)
        if result == 0 and install_core is not None:
            return install_core()
        return result

    def _run_parsed(
        self, parser: argparse.ArgumentParser, args: argparse.Namespace
    ) -> int:
        """Dispatch inside the exact native and full-configuration operation."""
        strict_authoring_commands = {
            "authoring-transaction-recover",
            "knowledge-add-url",
            "knowledge-add-resource",
            "platform-contract-install",
            "platform-create",
            "process-authoring-apply",
            "process-create",
        }
        apply_optional = (
            args.command == "workplace-setup"
            and getattr(args, "workplace_setup_command", "") in {"review", "status"}
        ) or args.command == "project-context-refresh"
        if hasattr(args, "apply") and args.apply and getattr(args, "dry_run", False):
            parser.error("choose either --dry-run or --apply")
        if args.command in strict_authoring_commands and not (
            bool(getattr(args, "apply", False)) ^ bool(getattr(args, "dry_run", False))
        ):
            parser.error("choose exactly one of --dry-run or --apply")
        if (
            hasattr(args, "apply")
            and not args.apply
            and not apply_optional
            and args.command not in strict_authoring_commands
        ):
            if not getattr(args, "dry_run", False):
                args.mode_implicit = True
            args.dry_run = True
        # Initialization owns its post-preflight events. Eager CLI diagnostics must
        # not turn status, a preview, or an entry refusal into a project write.
        if args.command in {
            "agent-entry",
            "agent-start-prompt",
            "init-project",
            "project-init",
            "project-onboard",
            "project-init-status",
            "project-init-repair",
            "diagnostics-status",
            "diagnostics-export",
            "diagnostics-configure",
            "monitor",
            "config",
        } or (args.command == "server" and args.runtime_command == "status"):
            return args.func(args)
        project_value = getattr(args, "project_root", None)
        project = (
            Path(project_value).expanduser().resolve()
            if isinstance(project_value, str)
            else None
        )
        run_id = getattr(args, "run", None)
        session_id = getattr(args, "session", None)
        options = diagnostics.invocation_options(
            args.diagnostic_profile,
            args.diagnostic_threshold,
            args.diagnostic_components,
            args.diagnostic_sink,
        )
        logger = diagnostics.for_project(
            project, run_id=run_id, session_id=session_id, invocation=options
        )
        with diagnostics.operation(
            logger,
            "cli",
            str(args.command),
            defer_project_writes=args.command.partition("-")[0]
            in {"work", "continuation"},
            project_id=self._project_id_resolver(project)
            if project and (project / ".pf").is_dir()
            else None,
            run_id=run_id,
            session_id=session_id or None,
            build=diagnostics.identity_for(logger, self._entry_file),
        ):
            try:
                result = args.func(args)
            except ForgeWorkError as exc:
                diagnostics.refuse_project_write()
                output = command_output(args)
                if getattr(args, "json", False):
                    output.write(
                        json.dumps(
                            {
                                "action": "blocked",
                                "status": "blocked",
                                "reason": str(exc),
                            }
                        )
                    )
                else:
                    output.write(f"FAIL: {exc}")
                result = 1
            except JournalError as exc:
                raise SystemExit("FAIL: " + str(exc)) from None
            if result:
                diagnostics.emit(
                    "error", "cli.nonzero_exit", {"exit_code": result}, component="cli"
                )
            return result
