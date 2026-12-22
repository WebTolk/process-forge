"""Stdio MCP facade over PF reads, lifecycle and explicitly bound native actions."""

from __future__ import annotations

import argparse
import codecs
import hashlib
import importlib.util
import json
import math
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Capture the stdlib-only native leaf before any Core/adapter import. Python's
# -B flag does not prevent execution of an existing unchecked bytecode cache.
_native_root = Path(__file__).absolute().parents[2]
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


if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __name__ == "__main__" and "--backend-request" not in sys.argv[1:]:
    # The transport is imported only after trusted native publication capture.
    # It never executes this process's captured business Core after an update.
    from pf_runtime.mcp_bridge import main as _bridge_main

    raise SystemExit(_bridge_main())

if TYPE_CHECKING:
    from pf_runtime.action_tools import (
        ActionToolDependencies as _ActionToolDependencies,
    )
    from pf_runtime.action_tools import ActionToolError as _ActionToolError
    from pf_runtime.action_tools import ActionToolService as _ActionToolService


def _load_action_tool_api() -> tuple[
    type[_ActionToolDependencies],
    type[_ActionToolError],
    type[_ActionToolService],
    set[str],
    dict[str, str],
    Callable[[str], dict[str, Any]],
]:
    """Load the native adapter only after the trusted source image is active."""
    from pf_runtime.action_tools import (
        MUTATING_TOOL_NAMES,
        TOOL_DESCRIPTIONS,
        ActionToolDependencies,
        ActionToolError,
        ActionToolService,
        action_tool_schema,
    )

    return (
        ActionToolDependencies,
        ActionToolError,
        ActionToolService,
        MUTATING_TOOL_NAMES,
        TOOL_DESCRIPTIONS,
        action_tool_schema,
    )


(
    ActionToolDependencies,
    ActionToolError,
    ActionToolService,
    MUTATING_TOOL_NAMES,
    TOOL_DESCRIPTIONS,
    action_tool_schema,
) = _load_action_tool_api()

_RUNTIME_BOOTSTRAP: Any | None = None

TOOLS = {
    "pf.context": (
        "Read the project mode, context freshness and policy, process choices, and Work summary. "
        "An explicit project_root can be read without a Ledger session."
    ),
    "pf.project_state": (
        "Read the project state reported by the selected Garage or Forge route. "
        "Use pf.work.state for the exact Work stage and obligations."
    ),
    "pf.project_initialization.status": (
        "Read initialization readiness and repair recommendations for a project. "
        "Accepts an explicit project_root without a Ledger session."
    ),
    "pf.project_initialization.initialize": (
        "Initialize project files and context for the project bound to an existing Ledger session. "
        "Set apply to true to run initialization."
    ),
    "pf.project_initialization.repair": (
        "Apply a supported repair to the Ledger-bound project, including agent entry migration. "
        "Set apply to true. The default repair_action is refresh_context."
    ),
    "pf.work_state": (
        "Read the legacy project, context, Work and session summary. "
        "Use pf.work.state with exact selectors for a particular Work."
    ),
    "pf.work.state": (
        "Read the selected Work's stage, context validity, execution readiness, obligations and evidence guidance. "
        "Supply run_id, assignment_id and context_id to address a known Work."
    ),
    "pf.work.start": (
        "Start governed Work from an objective and optional scope_intent. Supply a returned process_id "
        "when process choice is required. Use pf.continuation.resume to resume a known Work."
    ),
    "pf.work.transition": (
        "Submit an outcome and required evidence for the selected Work. PF validates the transition "
        "and determines the next stage or completion."
    ),
    "pf.continuation.create": (
        "Preview a continuation for exact run, assignment and context IDs. "
        "Set apply to true to persist the reference and its capsule checksum."
    ),
    "pf.continuation.status": (
        "Discover eligible Work candidates when continuation_id is omitted. "
        "For an exact continuation_id, report waiting conditions and Work readiness separately."
    ),
    "pf.continuation.resume": (
        "Resume a verified v2 continuation by ID and return exact Work selectors. Persist selection when a session "
        "is bound. A legacy v1 record only resumes waiting; create a v2 binding to resume Work."
    ),
    "pf.work.cancel": (
        "Preview cancellation of one exact Work using its capsule checksum and a reason. "
        "Set apply to true to cancel the assignment when no worker or active lease blocks it."
    ),
    "pf.work.search": (
        "Search verified material for exact run, assignment and context IDs. "
        "Results are limited to resources pinned to Work and allowed by current project and stage access."
    ),
    "pf.work.resolve": (
        "Verify and resolve one resource_id for exact run, assignment and context IDs. "
        "Requires the pinned resource to be allowed by current project and stage access."
    ),
    "pf.resolve": (
        "Read project identity or resolve a resource_id selected in its fresh snapshot. "
        "Use pf.work.resolve for access within a specific Work."
    ),
    "pf.search": (
        "Search indexed local resources selected in the project's fresh snapshot. "
        "Return matches or local index status without refreshing the index. Use pf.work.search for Work scope."
    ),
    "pf.workplace_state": "Read derived workplace Ledger state using an existing bound Ledger session.",
    "pf.session_context": (
        "Read a bounded view of project context, Work, search readiness and blockers for an existing bound Ledger session."
    ),
    "pf.session_chat": (
        "Read a page of private transcript messages for an existing bound Ledger session. "
        "Use before or cursor to page backward and roles to filter senders."
    ),
    "pf.session_activity": (
        "Read the latest normalized project activity visible to an existing bound Ledger session. "
        "Use limit to bound the returned entries."
    ),
}

MUTATING_TOOLS = {
    "pf.project_initialization.initialize",
    "pf.project_initialization.repair",
    "pf.work.start",
    "pf.work.transition",
    "pf.continuation.create",
    "pf.continuation.resume",
    "pf.work.cancel",
}

TOOLS.update(TOOL_DESCRIPTIONS)
MUTATING_TOOLS.update(MUTATING_TOOL_NAMES)


def runtime_bootstrap() -> Any:
    """Load Runtime integration state lazily for the MCP server."""
    global _RUNTIME_BOOTSTRAP
    if _RUNTIME_BOOTSTRAP is None:
        repo_root = Path(__file__).resolve().parents[2]
        module_name = "processforge_core.bootstrap"
        module = sys.modules.get(module_name)
        if module is None:
            bootstrap_path = repo_root / "src" / "processforge_core" / "bootstrap.py"
            spec = importlib.util.spec_from_file_location(module_name, bootstrap_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"could not load bootstrap module: {bootstrap_path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        _RUNTIME_BOOTSTRAP = module.bootstrap_runtime(__file__)
    return _RUNTIME_BOOTSTRAP


class _DeferredRuntime:
    """Load business Core only after protocol validation needs its services."""

    def __getattr__(self, name: str) -> Any:
        return getattr(runtime_bootstrap(), name)


def operator_start_publications(
    arguments: dict[str, Any], workplace: Path, runtime: Any
) -> dict[str, Any]:
    """Check or repair publications for a project bound to this Workplace."""
    from processforge_core.common.request_scope import scoped_request
    from processforge_core.composition import build_process_execution_service
    from processforge_core.project.configuration_inputs import configuration_operation
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )

    if (
        set(arguments) != {"project_root", "apply"}
        or not isinstance(arguments["project_root"], str)
        or not arguments["project_root"].strip()
        or type(arguments["apply"]) is not bool
    ):
        return {
            "action": "blocked",
            "reason": "invalid_arguments",
            "project_write_allowed": False,
        }

    @scoped_request
    def execute() -> dict[str, Any]:
        project = runtime.host.resolve_project(arguments["project_root"], runtime.core)
        owner = ProjectCoordinationStateService()
        declared = owner.resolve_project_workplace_manifest(project)
        if declared is None or declared.parent.resolve() != workplace.resolve():
            return {
                "action": "blocked",
                "reason": "configuration_scope_invalid",
                "project_write_allowed": False,
            }
        with configuration_operation(project, workplace):
            return build_process_execution_service(
                project, workplace, runtime.core
            ).start_publications(apply=arguments["apply"])

    return execute()


def operator_work_start(
    arguments: dict[str, Any], workplace: Path, runtime: Any
) -> dict[str, Any]:
    """Start native CLI Work, including an optional operator-supplied egress binding."""
    from processforge_core.egress.contracts import EgressError, security_intent
    from processforge_core.project.metadata import ProjectMetadataReader

    start = {key: value for key, value in arguments.items() if key != "security"}
    if (
        not isinstance(start.get("project_root"), str)
        or set(start) - {"project_root", "objective", "process_id", "scope_intent"}
        or not isinstance(start.get("objective"), str)
        or not isinstance(start.get("process_id", ""), str)
    ):
        return {"action": "blocked", "reason": "invalid_arguments"}
    security = None
    try:
        if "security" in arguments:
            security = security_intent(arguments["security"])
    except EgressError:
        return {"action": "blocked", "reason": "egress_contract_invalid"}
    project = runtime.host.resolve_project(start["project_root"], runtime.core)
    declared = ProjectMetadataReader(project).workplace_manifest()
    if declared is not None and declared.parent.resolve() != workplace.resolve():
        return {
            "action": "blocked",
            "reason": "configuration_scope_invalid",
            "project_write_allowed": False,
        }
    return tool_result(
        "pf.work.start", start, workplace, "", runtime, operator_security=security
    )


def tool_result(
    name: str,
    arguments: dict[str, Any],
    workplace: Path,
    session_id: str,
    runtime: Any,
    *,
    operator_security: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an admitted MCP tool call and build its structured result."""
    from contextlib import ExitStack

    from pf_native_control import current_entry

    from pf_runtime import session_read
    from processforge_core.common.request_scope import scoped_request
    from processforge_core.project.configuration_inputs import configuration_operation

    def execute() -> dict[str, Any]:
        with ExitStack() as operation:
            entry = current_entry()
            if entry is not None:
                operation.enter_context(entry.operation())
            if isinstance(runtime, _DeferredRuntime):
                from processforge_core.project.coordination_state import (
                    bind_work_executor,
                )

                # The stdio bridge selected the local backend before this request.
                bind_work_executor(operation, "garage")
            configured = str(session_id or "")
            requested = str(arguments.get("session_id") or "")
            if configured and requested and configured != requested:
                raise session_read.SessionReadError("session_mismatch")
            session = configured or requested
            selected = None
            if arguments.get("project_root"):
                selected = runtime.host.resolve_project(
                    str(arguments["project_root"]), runtime.core
                )
            if session:
                bound = runtime.host.project_for_session(
                    argparse.Namespace(session=session, project_root=None),
                    workplace,
                    runtime.core,
                )
                if selected is not None and (
                    selected.resolve() != bound.resolve()
                    or runtime.core.project_id(selected)
                    != runtime.core.project_id(bound)
                ):
                    raise session_read.SessionReadError("session_project_mismatch")
                selected = bound
            if selected is not None:
                operation.enter_context(configuration_operation(selected, workplace))
            return _tool_result(
                name,
                arguments,
                workplace,
                session_id,
                runtime,
                operator_security=operator_security,
            )

    return scoped_request(execute)()


def _tool_result(
    name: str,
    arguments: dict[str, Any],
    workplace: Path,
    session_id: str,
    runtime: Any,
    *,
    operator_security: dict[str, Any] | None = None,
) -> dict[str, Any]:
    host = runtime.host
    core = runtime.core
    from pf_runtime import session_read
    from processforge_core.composition import (
        build_process_execution_service,
        build_project_context_service,
        build_resource_resolve_service,
        build_resource_search_service,
    )
    from processforge_core.resources.local_search import LocalSearchError
    from processforge_core.work.context import ContextContractError
    from processforge_core.work.creation_scope import CreationScopeService

    configured_session = str(session_id or "")
    requested_session = str(arguments.get("session_id") or "")
    if (
        configured_session
        and requested_session
        and requested_session != configured_session
    ):
        raise session_read.SessionReadError("session_mismatch")
    supplied_session = configured_session or requested_session
    project_root = arguments.get("project_root")

    def resolve_garage_project(*, strict_binding: bool = False) -> Path:
        if project_root:
            candidate = host.resolve_project(str(project_root), core)
            if supplied_session:
                bound = host.project_for_session(
                    argparse.Namespace(session=supplied_session, project_root=None),
                    workplace,
                    core,
                )
                if core.project_id(bound) != core.project_id(candidate):
                    raise session_read.SessionReadError("session_project_mismatch")
                if strict_binding and bound.resolve() != candidate.resolve():
                    raise session_read.SessionReadError("session_project_mismatch")
            return candidate
        if supplied_session:
            return host.project_for_session(
                argparse.Namespace(session=supplied_session, project_root=None),
                workplace,
                core,
            )
        raise session_read.SessionReadError("missing_project_root")

    if name in TOOL_DESCRIPTIONS:
        bound_project = resolve_garage_project(strict_binding=True)

        def registered_driver_ref(driver_id: str) -> str:
            if core.safe_id(driver_id, "manual") != driver_id:
                raise ActionToolError("driver_id_required")
            from processforge_core.resources.registries import WorkplaceRegistryReader
            from processforge_core.runtime.catalog import RuntimeDriverCatalogReader

            path = RuntimeDriverCatalogReader(core.ROOT).registered_path(
                driver_id,
                workplace_manifest=WorkplaceRegistryReader().normalize_workplace_manifest(
                    workplace
                ),
                project_root=bound_project,
            )
            if path is None:
                raise ActionToolError("registered_driver_manifest_unavailable")
            return str(path.resolve())

        properties = runtime.properties
        dependencies = ActionToolDependencies(
            parser_factory=core.build_parser,
            native_command=core.native_action_result,
            registered_driver_ref=registered_driver_ref,
            work_state=lambda **selectors: build_process_execution_service(
                bound_project, workplace, core
            ).state(session_id=supplied_session, **selectors),
            session_record=lambda: host.ledger_session(
                supplied_session, workplace, core
            ),
            version=properties.loaded.version,
            identity=lambda: dict(properties.report()),
        )
        return ActionToolService(
            dependencies, bound_project, workplace, supplied_session
        ).execute(name, arguments)

    if name == "pf.session_context":
        return session_read.session_context_payload(
            workplace, core, session_id=supplied_session, project_root_ref=project_root
        )
    if name == "pf.session_chat":
        return session_read.session_chat_payload(
            workplace,
            core,
            session_id=supplied_session,
            project_root_ref=project_root,
            limit=arguments.get("limit"),
            before=arguments.get("before"),
            cursor=arguments.get("cursor"),
            roles=arguments.get("roles"),
        )
    if name == "pf.session_activity":
        return session_read.session_activity_payload(
            workplace,
            core,
            session_id=supplied_session,
            project_root_ref=project_root,
            limit=arguments.get("limit"),
        )
    if name == "pf.context":
        bound_project = resolve_garage_project()
        from processforge_core.composition import build_work_metadata_read_pass

        work_metadata = build_work_metadata_read_pass(bound_project)
        service = build_project_context_service(
            bound_project, workplace, core, work_metadata=lambda: work_metadata
        )
        context = service.context(session_id=supplied_session)
        snapshot = service.snapshot()
        knowledge = snapshot.get("knowledge_resources")
        if not isinstance(knowledge, dict):
            knowledge = {}
        selected = knowledge.get("selected")
        if not isinstance(selected, list):
            selected = []
        context_work = context.get("work")
        if not isinstance(context_work, dict):
            context_work = {}
        active_work = context_work.get("active_work", [])
        current_work = build_process_execution_service(
            bound_project, workplace, core, work_metadata=lambda: work_metadata
        ).state(session_id=supplied_session)
        # Keep the MCP bootstrap response bounded. Full assignment objectives
        # can be large and are already available through the governed capsule.
        payload = {
            "schema_version": 1,
            "kind": "pf.context",
            "mode": context.get("mode"),
            "project": context.get("project", {}),
            "context": context.get("context", {}),
            "process": context.get("process", {}),
            "resources": {
                **(
                    context.get("resources", {})
                    if isinstance(context.get("resources"), dict)
                    else {}
                ),
                "authorized_knowledge_ids": [
                    str(item.get("id"))
                    for item in selected
                    if isinstance(item, dict) and item.get("id")
                ],
            },
            "work": {
                "governed": bool(context_work.get("governed")),
                "active_runs": context_work.get("active_runs", []),
                "active_work": [
                    {
                        key: item.get(key)
                        for key in (
                            "run_id",
                            "assignment_id",
                            "run_status",
                            "status",
                            "state",
                            "stage",
                            "process",
                        )
                    }
                    for item in active_work
                    if isinstance(item, dict)
                ],
                "recommendation": context_work.get("recommendation"),
                "current": current_work
                if current_work.get("action") != "start_recommended"
                else {"action": "start_recommended"},
            },
            "session": context.get("session", {}),
            "derived_reports": context.get("derived_reports", {}),
            "diagnostics": context.get("diagnostics", []),
        }
        if isinstance(context.get("continuation"), dict):
            payload["continuation"] = context["continuation"]
        return payload
    if name == "pf.project_state":
        bound_project = resolve_garage_project()
        return host.project_state_payload(
            workplace,
            core,
            session=supplied_session,
            project_root_ref=str(bound_project),
        )
    if name == "pf.project_initialization.status":
        from processforge_core.project import initialization as project_initialization

        bound_project = resolve_garage_project()
        return project_initialization.status(
            bound_project, core, workplace=str(workplace)
        )
    if name == "pf.work_state":
        bound_project = resolve_garage_project()
        context = build_project_context_service(bound_project, workplace, core).context(
            session_id=supplied_session
        )
        return {
            "project": context["project"],
            "work": context["work"],
            "context": context["context"],
            "session": context.get("session", {}),
        }
    if name == "pf.work.state":
        bound_project = resolve_garage_project()
        return build_process_execution_service(bound_project, workplace, core).state(
            session_id=supplied_session,
            run_id=arguments.get("run_id", ""),
            assignment_id=arguments.get("assignment_id", ""),
            context_id=arguments.get("context_id", ""),
        )
    if name.startswith("pf.continuation.") or name == "pf.work.cancel":
        from processforge_core.work.continuation import ContinuationService

        allowed_arguments = set(tool_schema(name)["properties"])
        if set(arguments) - allowed_arguments:
            raise session_read.SessionReadError("invalid_arguments")
        bound_project = resolve_garage_project()
        request = {
            key: value
            for key, value in arguments.items()
            if key not in {"project_root", "session_id"}
        }
        operation = (
            "cancel_work" if name == "pf.work.cancel" else name.rsplit(".", 1)[1]
        )
        if operation == "resume":
            request["session_id"] = supplied_session
        return ContinuationService(
            bound_project,
            workplace,
            core,
            events=getattr(runtime, "_process_events", None),
            summaries=getattr(runtime, "_work_summaries", None),
        ).request(operation, **request)
    if name == "pf.work.start":
        if set(arguments) - {
            "session_id",
            "project_root",
            "objective",
            "process_id",
            "scope_intent",
        }:
            raise session_read.SessionReadError("invalid_arguments")
        bound_project = resolve_garage_project()
        scope_intent = None
        if "scope_intent" in arguments:
            try:
                scope_intent = CreationScopeService.validate(arguments["scope_intent"])
            except ContextContractError as exc:
                raise session_read.SessionReadError(
                    str(exc) or "work_scope_invalid"
                ) from exc
        return build_process_execution_service(
            bound_project,
            workplace,
            core,
            events=getattr(runtime, "_process_events", None),
            summaries=getattr(runtime, "_work_summaries", None),
        ).start(
            objective=str(arguments.get("objective") or ""),
            process_id=str(arguments.get("process_id") or "").strip(),
            session_id=supplied_session,
            scope_intent=scope_intent,
            security=operator_security,
        )
    if name == "pf.work.transition":
        bound_project = resolve_garage_project()
        return build_process_execution_service(
            bound_project,
            workplace,
            core,
            events=getattr(runtime, "_process_events", None),
            summaries=getattr(runtime, "_work_summaries", None),
        ).transition(
            outcome=str(arguments.get("outcome") or ""),
            evidence=arguments.get("evidence"),
            notes=str(arguments.get("notes") or ""),
            session_id=supplied_session,
            run_id=arguments.get("run_id", ""),
            assignment_id=arguments.get("assignment_id", ""),
            context_id=arguments.get("context_id", ""),
        )
    if name in {"pf.work.search", "pf.work.resolve"}:
        from processforge_core.work.resources import WorkResourceService

        bound_project = resolve_garage_project()
        run_id = arguments.get("run_id")
        assignment_id = arguments.get("assignment_id")
        context_id = arguments.get("context_id")
        # Keep invalid selectors invalid; never coerce them into usable IDs.
        return WorkResourceService(bound_project, workplace, core).read(
            operation=name.rsplit(".", 1)[1],
            run_id=run_id if isinstance(run_id, str) else "",
            assignment_id=assignment_id if isinstance(assignment_id, str) else "",
            context_id=context_id if isinstance(context_id, str) else "",
            resource_id=arguments.get("resource_id"),
            query=arguments.get("query"),
            limit=arguments.get("limit"),
            limitstart=arguments.get("limitstart"),
            offset=arguments.get("offset"),
        )
    if name == "pf.resolve":
        bound_project = resolve_garage_project()
        context = core.project_context_check_result(
            bound_project, explicit_workplace=str(workplace)
        )
        if str(context.get("status") or "") not in {"fresh", "fresh_with_updates"}:
            raise session_read.SessionReadError("snapshot_not_fresh")
        return build_resource_resolve_service(bound_project, workplace).resolve(
            resource_id=str(arguments.get("resource_id") or "") or None
        )
    if name == "pf.search":
        bound_project = resolve_garage_project()
        try:
            return build_resource_search_service(bound_project, workplace, core).search(
                query=arguments.get("query"),
                limit=arguments.get("limit"),
                limitstart=arguments.get("limitstart"),
                offset=arguments.get("offset"),
            )
        except LocalSearchError as exc:
            raise session_read.SessionReadError(exc.code) from exc
    if not supplied_session:
        raise session_read.SessionReadError("missing_session")
    # A stdio MCP server has no HTTP handler to enforce this for us.  Bind the
    # supplied session to Ledger first and reject every conflicting project.
    bound_project = host.project_for_session(
        argparse.Namespace(session=supplied_session, project_root=None), workplace, core
    )
    if project_root:
        requested_project = host.resolve_project(str(project_root), core)
        if core.project_id(bound_project) != core.project_id(requested_project):
            raise session_read.SessionReadError("session_project_mismatch")
    if name in {
        "pf.project_initialization.initialize",
        "pf.project_initialization.repair",
    }:
        from processforge_core.project import initialization as project_initialization

        if arguments.get("apply") is not True:
            raise session_read.SessionReadError("apply_required")
        allowed_actions = {
            "pf.project_initialization.initialize": {
                "session_id",
                "project_root",
                "apply",
                "answers",
                "project_type",
                "coordination_mode",
                "platforms",
                "specializations",
                "process",
                "force",
                "allow_missing_workplace",
                "entry_budget_policy",
            },
            "pf.project_initialization.repair": {
                "session_id",
                "project_root",
                "apply",
                "repair_action",
                "reason",
                "entry_budget_policy",
            },
        }
        if set(arguments) - allowed_actions[name]:
            raise session_read.SessionReadError("invalid_arguments")
        request = {
            key: value
            for key, value in arguments.items()
            if key in allowed_actions[name]
        }
        request["project_root"] = str(bound_project)
        request["workplace"] = str(workplace)
        request["command"] = f"mcp:{name}"
        try:
            from processforge_core.project.file_templates import (
                ProjectFileTemplateBuilder,
            )

            if name.endswith(".initialize"):
                return project_initialization.initialize_project(
                    request,
                    core,
                    build_project_files=ProjectFileTemplateBuilder(
                        runtime.repo_root
                    ).build_project_files,
                )
            return project_initialization.repair_project(
                request,
                core,
                build_project_files=ProjectFileTemplateBuilder(
                    runtime.repo_root
                ).build_project_files,
            )
        except project_initialization.ProjectInitializationError as exc:
            raise session_read.SessionReadError(exc.code) from exc
    if name == "pf.workplace_state":
        return host.workplace_state_payload(workplace, core)
    raise session_read.SessionReadError("unknown_tool")


def scope_intent_tool_schema() -> dict[str, Any]:
    """Describe the scope declarations accepted by Work tools."""
    from processforge_core.work.context_documents import WORKSPACE_ACCESS_KEYS
    from processforge_core.work.creation_scope import (
        WORKSPACE_ACCESS_MAX_ITEMS,
        WORKSPACE_RESOURCE_ID_MAX_LENGTH,
        WORKSPACE_RESOURCE_ID_PATTERN,
    )

    string_array = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "required": ["schema_version", "assignment"],
        "additionalProperties": False,
        "properties": {
            "schema_version": {"type": "integer"},
            "predecessor": {
                "type": "object",
                "required": ["run_id", "assignment_id", "capsule_checksum"],
                "additionalProperties": False,
                "properties": {
                    "run_id": {"type": "string", "minLength": 1},
                    "assignment_id": {"type": "string", "minLength": 1},
                    "capsule_checksum": {"type": "string", "minLength": 1},
                },
            },
            "predecessor_handoff": {"type": "string", "minLength": 1},
            "assignment": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "allowed_files": string_array,
                    "allowed_read_files": string_array,
                    "workspace_access": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            group: {
                                "type": "array",
                                "maxItems": WORKSPACE_ACCESS_MAX_ITEMS,
                                "uniqueItems": True,
                                "items": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": WORKSPACE_RESOURCE_ID_MAX_LENGTH,
                                    "pattern": WORKSPACE_RESOURCE_ID_PATTERN,
                                },
                            }
                            for group in WORKSPACE_ACCESS_KEYS
                        },
                    },
                    "forbidden_files": string_array,
                    "allowed_actions": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["read", "write_artifact", "write_product"],
                        },
                    },
                    "forbidden_actions": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["read", "write_artifact", "write_product"],
                        },
                    },
                    "execution_mode": {
                        "oneOf": [
                            {"type": "string", "minLength": 1},
                            {
                                "type": "object",
                                "properties": {
                                    "kind": {"type": "string", "minLength": 1},
                                    "code_changes_allowed": {"type": "boolean"},
                                    "artifact_changes_allowed": {"type": "boolean"},
                                    "requires_review": {"type": "boolean"},
                                },
                                "additionalProperties": True,
                            },
                        ],
                    },
                    "required_sources": string_array,
                    "required_outputs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["id", "path"],
                            "additionalProperties": False,
                            "properties": {
                                "id": {"type": "string", "minLength": 1},
                                "path": {"type": "string", "minLength": 1},
                                "type": {"type": "string"},
                                "required": {"type": "boolean"},
                            },
                        },
                    },
                    "expected_report": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "artifact": {"type": "string", "minLength": 1},
                            "language": {"type": "string"},
                            "format": {"type": "string"},
                        },
                    },
                    "ownership": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "owner_id": {"type": "string"},
                            "role": {"type": "string"},
                            "writer": {"type": "boolean"},
                        },
                    },
                },
            },
        },
    }


def tool_schema(name: str) -> dict[str, Any]:
    """Return the published input schema for the selected tool."""
    if name in TOOL_DESCRIPTIONS:
        return action_tool_schema(name)
    properties: dict[str, Any] = {
        "session_id": {"type": "string"},
        "project_root": {"type": "string"},
    }
    required: list[str] = []
    if name in {
        "pf.work.state",
        "pf.work.transition",
        "pf.work.cancel",
        "pf.continuation.create",
    }:
        properties.update(
            {
                key: {"type": "string", "minLength": 1}
                for key in ("run_id", "assignment_id", "context_id")
            }
        )
    if name.startswith("pf.continuation."):
        properties["continuation_id"] = {"type": "string", "minLength": 1}
        if name != "pf.continuation.status":
            required.append("continuation_id")
    if name == "pf.continuation.create":
        properties.update(
            {
                "apply": {"type": "boolean"},
                "expected_artifacts": {
                    "type": "array",
                    "maxItems": 128,
                    "items": {"type": "string"},
                },
                "handoff_id": {"type": "string"},
                "instruction": {"type": "string"},
            }
        )
        required.extend(["run_id", "assignment_id", "context_id"])
    if name == "pf.work.cancel":
        properties.update(
            {
                "apply": {"type": "boolean"},
                "reason": {"type": "string", "minLength": 1},
                "capsule_checksum": {"type": "string"},
                "evidence": {
                    "type": "array",
                    "maxItems": 128,
                    "items": {"type": "string"},
                },
            }
        )
        required.extend(
            ["run_id", "assignment_id", "context_id", "capsule_checksum", "reason"]
        )
    if name in {"pf.resolve", "pf.work.resolve"}:
        properties["resource_id"] = {"type": "string"}
    if name in {"pf.search", "pf.work.search"}:
        properties.update(
            {
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "limitstart": {"type": "integer", "minimum": 0},
                "offset": {"type": "integer", "minimum": 0},
            }
        )
    if name in {"pf.work.search", "pf.work.resolve"}:
        properties.update(
            {
                key: {"type": "string", "minLength": 1}
                for key in ("run_id", "assignment_id", "context_id")
            }
        )
        required.extend(
            [
                "run_id",
                "assignment_id",
                "context_id",
                "query" if name.endswith("search") else "resource_id",
            ]
        )
    if name == "pf.work.start":
        properties.update({"objective": {"type": "string", "minLength": 1}})
        properties["process_id"] = {"type": "string", "minLength": 1}
        properties["scope_intent"] = scope_intent_tool_schema()
        required.append("objective")
    if name == "pf.work.transition":
        properties.update(
            {
                "outcome": {"type": "string", "minLength": 1},
                "evidence": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object", "additionalProperties": True},
                        ]
                    },
                },
                "notes": {"type": "string"},
            }
        )
        required.append("outcome")
    if name == "pf.project_initialization.initialize":
        properties.update(
            {
                "apply": {"type": "boolean"},
                "answers": {"type": "object"},
                "project_type": {"type": "string"},
                "coordination_mode": {
                    "type": "string",
                    "enum": ["inherit", "simple", "organized"],
                },
                "platforms": {"type": "array", "items": {"type": "string"}},
                "specializations": {"type": "array", "items": {"type": "string"}},
                "process": {"type": "string"},
                "force": {"type": "boolean"},
                "allow_missing_workplace": {"type": "boolean"},
            }
        )
    if name == "pf.project_initialization.repair":
        properties.update(
            {
                "apply": {"type": "boolean"},
                "repair_action": {
                    "type": "string",
                    "enum": [
                        "refresh_context",
                        "restore_deterministic_artifacts",
                        "migrate_agent_entry",
                        "install_codex_hooks",
                    ],
                },
                "reason": {"type": "string"},
            }
        )
    if name in {
        "pf.project_initialization.initialize",
        "pf.project_initialization.repair",
    }:
        properties["entry_budget_policy"] = {
            "type": "array",
            "maxItems": 32,
            "items": {"type": "object"},
        }
    if name in {"pf.session_chat", "pf.session_activity"}:
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": 100}
    if name == "pf.session_chat":
        properties.update(
            {
                "before": {"type": "string"},
                "cursor": {"type": "string"},
                "roles": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["user", "assistant", "system"],
                    },
                },
            }
        )
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def tool_annotations(name: str) -> dict[str, bool]:
    """Describe the effect classification of the selected MCP tool."""
    mutating = name in MUTATING_TOOLS
    return {
        "readOnlyHint": not mutating,
        "destructiveHint": name == "pf.worker.start",
        "idempotentHint": not mutating,
        "openWorldHint": name == "pf.worker.start",
    }


def safe_tool_error(exc: Exception | SystemExit) -> str:
    """Render a public tool error without sensitive exception details."""
    code = getattr(exc, "code", "read_failed")
    error: dict[str, Any] = {"code": code}
    if code == "missing_session":
        error["remediation"] = {
            "kind": "ledger_session_required",
            "summary": "This Forge-only MCP tool requires a real Ledger-bound host session id.",
            "checks": [
                "Use pf.context, pf.project_state, pf.work_state, pf.resolve, pf.search, or pf.work.start when the operation can stay in Garage mode.",
                "Ask the operator to verify the configured host session integration and Agent Ledger route when a Forge-only view is required.",
                "After the operator resolves host integration, retry from a fresh host session.",
            ],
            "repair_actions": [],
            "operator_action": "verify_host_session_integration",
            "manual_fallback": "Use session-start only for controlled local diagnostics; do not invent production session ids.",
        }
    elif code in {"unknown_session", "session_not_routed", "session_project_mismatch"}:
        error["remediation"] = {
            "kind": "ledger_session_binding_invalid",
            "summary": "The supplied session id is not bound to the requested project in Ledger.",
            "checks": [
                "Use the current session id recorded by Codex hook ingress.",
                "Verify the session project root matches the MCP request project_root.",
            ],
        }
    elif code == "missing_project_root":
        error["remediation"] = {
            "kind": "project_root_required",
            "summary": "Garage read-only tools can run without a Ledger session, but need project_root when no session is supplied.",
            "checks": [
                "Call pf.context, pf.search, pf.resolve, or pf.work.start with project_root set to a valid ProcessForge project."
            ],
        }
    return json.dumps({"error": error}, ensure_ascii=False, sort_keys=True)


def schema_accepts(value: Any, schema: dict[str, Any]) -> bool:
    """Validate the bounded JSON Schema vocabulary used by tool_schema()."""
    if "anyOf" in schema and not any(
        schema_accepts(value, item) for item in schema["anyOf"]
    ):
        return False
    if (
        "oneOf" in schema
        and sum(schema_accepts(value, item) for item in schema["oneOf"]) != 1
    ):
        return False
    types = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
    }
    if "type" in schema and not types.get(schema["type"], False):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get(
            "maxLength", len(value)
        ):
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            return False
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if any(key not in value for key in schema.get("required", [])):
            return False
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            return False
        if any(
            key in value and not schema_accepts(value[key], item)
            for key, item in properties.items()
        ):
            return False
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get(
            "maxItems", len(value)
        ):
            return False
        if "items" in schema:
            return all(schema_accepts(item, schema["items"]) for item in value)
    return True


def rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """Build the correlated JSON-RPC error response."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def respond(
    request: Any,
    workplace: Path,
    session_id: str,
    runtime: Any,
    *,
    backend_metadata: bool = False,
) -> dict[str, Any] | None:
    """Hold a lease only while processing this request, never during stdio idle."""
    from contextlib import ExitStack

    from pf_native_control import NativeControlError, current_entry

    try:
        with ExitStack() as operation:
            entry = current_entry()
            if entry is not None:
                operation.enter_context(entry.operation())
            response = _respond_in_operation(request, workplace, session_id, runtime)
            if (
                backend_metadata
                and response is not None
                and isinstance(response.get("result"), dict)
            ):
                # Capture loaded identity/catalogue while this native lease is live.
                response["result"].setdefault("_meta", {})["processforge/backend"] = (
                    _backend_metadata(runtime)
                )
            return response
    except NativeControlError as error:
        if not isinstance(request, dict) or "id" not in request:
            return None
        if request.get("method") == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "content": [{"type": "text", "text": safe_tool_error(error)}],
                    "isError": True,
                },
            }
        return rpc_error(request["id"], -32603, "internal error")


def _respond_in_operation(
    request: Any, workplace: Path, session_id: str, runtime: Any
) -> dict[str, Any] | None:
    src_root = str(Path(__file__).resolve().parents[2] / "src")
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    valid, rejected = _validate_request(request)
    if not valid:
        return rejected
    if isinstance(request, dict):
        params = request.get("params")
        method = request.get("method")
        if method in (
            "initialize",
            "ping",
            "tools/list",
            "notifications/initialized",
            "resources/list",
            "resources/templates/list",
            "resources/read",
            "resources/subscribe",
            "resources/unsubscribe",
        ) or (
            method == "tools/call"
            and isinstance(params, dict)
            and (
                params.get("name")
                in (
                    "pf.project_initialization.status",
                    "pf.project_initialization.initialize",
                    "pf.project_initialization.repair",
                )
                or params.get("name") in TOOL_DESCRIPTIONS
            )
        ):
            # Protocol reads, initialization and new action preflight create no logs.
            # Native CLI diagnostics follow the new tools' binding/schema checks.
            # The dispatcher still validates schemas, sessions and apply; the
            # initializer owns durable events after its entry preflight passes.
            return _respond(request, workplace, session_id, runtime)
    from processforge_core import diagnostics

    arguments = {}
    tool_name = ""
    if isinstance(request, dict) and isinstance(request.get("params"), dict):
        tool_name = str(request["params"].get("name") or "")
        candidate = request["params"].get("arguments")
        arguments = candidate if isinstance(candidate, dict) else {}
    supplied_session = session_id or arguments.get("session_id") or None
    project = None
    # Never create optional private files before project/session authorization.
    try:
        if arguments.get("project_root"):
            candidate = runtime.host.resolve_project(
                str(arguments["project_root"]), runtime.core
            )
            if session_id and arguments.get("session_id") not in (None, "", session_id):
                raise ValueError("session mismatch")
            if supplied_session:
                bound = runtime.host.project_for_session(
                    argparse.Namespace(session=supplied_session, project_root=None),
                    workplace,
                    runtime.core,
                )
                if (
                    runtime.core.project_id(bound) != runtime.core.project_id(candidate)
                    or bound.resolve() != candidate.resolve()
                ):
                    raise ValueError("session project mismatch")
            project = candidate
        elif supplied_session:
            project = runtime.host.project_for_session(
                argparse.Namespace(session=supplied_session, project_root=None),
                workplace,
                runtime.core,
            )
    except (Exception, SystemExit):
        pass  # original dispatcher remains the authority for returned errors
    logger = diagnostics.for_project(project, session_id=supplied_session)
    identity = {
        "request_id": request.get("id")
        if isinstance(request, dict) and "id" in request
        else None,
        "session_id": supplied_session,
        "project_id": runtime.core.project_id(project) if project else None,
        "build": diagnostics.identity_for(logger, __file__),
    }
    if identity["request_id"] is None:
        identity.pop("request_id")  # generated operation id, never a fabricated session
    with diagnostics.operation(
        logger,
        "mcp",
        "mcp.request",
        defer_project_writes=tool_name.startswith(("pf.work.", "pf.continuation.")),
        **identity,
    ):
        response = _respond(request, workplace, session_id, runtime)
        if response and (
            "error" in response or response.get("result", {}).get("isError")
        ):
            diagnostics.emit(
                "error",
                "mcp.request_error",
                {"rpc_error": response.get("error", {}).get("code")},
                component="mcp",
            )
        return response


def _respond(
    request: Any, workplace: Path, session_id: str, runtime: Any
) -> dict[str, Any] | None:
    valid, rejected = _validate_request(request)
    if not valid:
        return rejected
    response = respond_valid(request, workplace, session_id, runtime)
    return None if "id" not in request else response


def _validate_request(request: Any) -> tuple[bool, dict[str, Any] | None]:
    """Reject malformed protocol before optional diagnostics or Core dispatch."""
    request_id = request.get("id") if isinstance(request, dict) else None
    valid_id = (
        request_id is None
        or isinstance(request_id, str)
        or (
            type(request_id) in {int, float}
            and (not isinstance(request_id, float) or math.isfinite(request_id))
        )
    )
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
        or not valid_id
    ):
        return False, rpc_error(
            request_id if valid_id else None, -32600, "invalid request"
        )
    notification = "id" not in request
    method = request["method"]
    params = request.get("params", {})
    params_valid = isinstance(params, dict)
    if params_valid and method == "tools/call":
        name = params.get("name")
        params_valid = (
            isinstance(name, str)
            and name in TOOLS
            and schema_accepts(
                params,
                {
                    "type": "object",
                    "required": ["name"],
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string"},
                        "arguments": {"type": "object"},
                        "_meta": {"type": "object"},
                    },
                },
            )
        )
        if params_valid:
            params_valid = schema_accepts(
                params.get("arguments", {}), tool_schema(name)
            )
    elif params_valid and method == "ping":
        params_valid = schema_accepts(
            params,
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {"_meta": {"type": "object"}},
            },
        )
    elif params_valid and method in {
        "resources/read",
        "resources/subscribe",
        "resources/unsubscribe",
    }:
        params_valid = schema_accepts(
            params,
            {
                "type": "object",
                "required": ["uri"],
                "additionalProperties": False,
                "properties": {
                    "uri": {"type": "string", "minLength": 1},
                    "_meta": {"type": "object"},
                },
            },
        )
    elif params_valid and method in {
        "initialize",
        "tools/list",
        "resources/list",
        "resources/templates/list",
    }:
        params_valid = schema_accepts(
            params,
            {
                "type": "object",
                "properties": {
                    "_meta": {"type": "object"},
                    "cursor": {"type": "string"},
                    "protocolVersion": {"type": "string"},
                    "capabilities": {"type": "object"},
                    "clientInfo": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "version": {"type": "string"},
                        },
                    },
                },
            },
        )
    if not params_valid:
        return False, (
            None if notification else rpc_error(request_id, -32602, "invalid params")
        )
    return True, None


CORE_IDENTITY_URI = "pf://core/identity"


def _catalog_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": tool_schema(name),
            "annotations": tool_annotations(name),
        }
        for name, description in TOOLS.items()
    ]


def _catalog_resources() -> list[dict[str, str]]:
    return [
        {
            "uri": CORE_IDENTITY_URI,
            "name": "core-identity",
            "description": "Portable metadata of the executing Core; not payload integrity proof.",
            "mimeType": "application/json",
        }
    ]


def _loaded_identity(runtime: Any) -> dict[str, str]:
    loaded = runtime.properties.loaded
    return {
        name: str(getattr(loaded, name, "unknown"))
        for name in (
            "version",
            "build_id",
            "source_commit",
            "source_kind",
            "status",
            "reason",
        )
    }


def _fingerprint(value: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
    )


def _backend_metadata(runtime: Any) -> dict[str, Any]:
    return {
        "contract_version": 1,
        "core": _loaded_identity(runtime),
        "tools_revision": _fingerprint(_catalog_tools()),
        "resources_revision": _fingerprint(_catalog_resources()),
        "resource_versions": {
            CORE_IDENTITY_URI: _fingerprint(_loaded_identity(runtime))
        },
    }


def respond_valid(
    request: dict[str, Any], workplace: Path, session_id: str, runtime: Any
) -> dict[str, Any] | None:
    """Dispatch a validated MCP request to its supported handler."""
    method = str(request.get("method") or "")
    request_id = request.get("id")
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "notifications/initialized":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {
                    "name": "processforge",
                    "version": runtime.properties.loaded.version,
                },
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"listChanged": True, "subscribe": True},
                },
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"tools": _catalog_tools()},
        }
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"resources": _catalog_resources()},
        }
    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resourceTemplates": []}}
    if method in {"resources/read", "resources/subscribe", "resources/unsubscribe"}:
        if request["params"]["uri"] != CORE_IDENTITY_URI:
            return rpc_error(request_id, -32002, "resource not found")
        result = {}
        if method == "resources/read":
            result = {
                "contents": [
                    {
                        "uri": CORE_IDENTITY_URI,
                        "mimeType": "application/json",
                        "text": json.dumps(
                            _loaded_identity(runtime),
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    }
                ]
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            result = tool_result(
                str(params.get("name") or ""),
                arguments,
                workplace,
                session_id,
                runtime,
            )
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                result, ensure_ascii=False, sort_keys=True
                            ),
                        }
                    ]
                },
            }
        except (Exception, SystemExit) as exc:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": safe_tool_error(exc)}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": "method not found"},
    }


def reject_json_constant(value: str) -> Any:
    """Reject a JSON value that is outside the protocol's numeric format."""
    raise ValueError(f"invalid JSON constant: {value}")


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            encoding = getattr(stream, "encoding", None)
            if isinstance(encoding, str):
                try:
                    if codecs.lookup(encoding).name == "utf-8":
                        continue
                except LookupError:
                    pass
            reconfigure(encoding="utf-8", errors=getattr(stream, "errors", None))


def main() -> int:
    """Run the local ProcessForge MCP server."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--workplace", required=True)
    parser.add_argument("--session", default=os.environ.get("PF_MCP_SESSION_ID", ""))
    parser.add_argument(
        "--backend-request", action="store_true", help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    _configure_stdio_utf8()
    src_root = str(Path(__file__).resolve().parents[2] / "src")
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    runtime = _DeferredRuntime()
    # The explicit workplace resolver is exactly expanduser().resolve(). Avoid
    # importing business Core merely to normalize a path or reject bad protocol.
    workplace = Path(args.workplace).expanduser().resolve()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line, parse_constant=reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            print(json.dumps(rpc_error(None, -32700, "parse error")), flush=True)
            continue
        try:
            if args.backend_request:
                response = respond(
                    request, workplace, args.session, runtime, backend_metadata=True
                )
            else:
                response = respond(request, workplace, args.session, runtime)
        except Exception:
            response = (
                rpc_error(request.get("id"), -32603, "internal error")
                if isinstance(request, dict) and "id" in request
                else None
            )
        if response is not None:
            print(json.dumps(response, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
