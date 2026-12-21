"""Lazy local Runtime host PoC built on existing ProcessForge Core functions.

The Runtime host keeps only rebuildable handles and session routing cache in
workplace runtime state. Durable project facts remain in existing `.pf` files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import RUNTIME_PROTOCOL_VERSION
from .builtin_provider_adapters import DEFAULT_ADAPTER_REGISTRY
from .provider_adapters import AdapterRegistry, WorkerBinding
from .raw_ingress_kernel import (
    NativeAgentEvent,
    RawIngressKernel,
    deterministic_derived_key,
)

if TYPE_CHECKING:
    from processforge_core.runtime.health import TickObservation
    from processforge_core.runtime.inspector import InspectorObservations
    from processforge_core.runtime.metrics import Budget

# One Runtime process may serve several concurrent loopback requests.  This
# lock protects the read-modify-write cache and event-deduplication sequence;
# durable authority still belongs to the existing PF Core files.
STATE_LOCK = threading.RLock()
PROCESS_DEFINITION_CACHE: dict[
    tuple[str, str], tuple[Path, int, dict[str, Any], str]
] = {}
STAGE_PROJECTION_CACHE: dict[str, tuple[tuple[Any, ...], set[Path]]] = {}


def event_journal(project_root: Path, workplace_root: Path | None = None):
    """Read the event journal associated with the selected project."""
    from processforge_core.agents.process_events import ProcessEventRecorder

    return ProcessEventRecorder().event_journal_for_project(
        project_root, workplace_root
    )


def state_lock() -> threading.RLock:
    """Return the lock that serializes changes to host projections."""
    return STATE_LOCK


def state_path(workplace_root: Path) -> Path:
    """Locate the Runtime host's workplace state document."""
    return workplace_root / "runtime" / "pf-runtime-host" / "state.json"


def projection_path(project_root: Path, core: Any) -> Path:
    """Locate the Runtime host's projection for the current project."""
    return (
        core.locate_flow_root(project_root)
        / "artifacts"
        / "projections"
        / "command-history.md"
    )


def stage_obligations_path(project_root: Path) -> Path:
    """Locate the derived stage-obligations record for the project."""
    from processforge_core.project.metadata import ProjectMetadataReader

    return (
        ProjectMetadataReader(project_root).flow_root()
        / "artifacts"
        / "projections"
        / "stage-obligations.json"
    )


def content_hash(payload: Any) -> str:
    """Hash a payload using a stable JSON representation."""
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def output_fact(project_root: Path, output: dict[str, Any]) -> dict[str, Any]:
    """Build a readiness fact for the declared output."""
    from processforge_core.common.paths import rel
    from processforge_core.work.outputs import WorkOutputPolicy

    output_id = str(output.get("id") or "output")
    path = WorkOutputPolicy().task_path(project_root, output)
    if path is None:
        return {
            "id": output_id,
            "status": "invalid",
            "path": "",
            "reason": "required output has no path",
        }
    if not path.is_file():
        return {
            "id": output_id,
            "status": "missing",
            "path": rel(path, project_root),
        }
    stat = path.stat()
    return {
        "id": output_id,
        "status": "present",
        "path": rel(path, project_root),
        "size": stat.st_size,
        "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def journal_events(project_root: Path, core: Any) -> list[dict[str, Any]]:
    """Read the project events used to derive Runtime host state."""
    from processforge_core.work.consistency import RunTaskInputReader

    path, _outbox = RunTaskInputReader().event_runtime_paths(project_root)
    return [
        event for _sequence, event, _error in event_journal(project_root).records(path)
    ]


def execution_stage(
    task: dict[str, Any], run_state: dict[str, Any], process: dict[str, Any]
) -> str:
    """Resolve a Stage from durable task/run state and a Process declaration.

    Runtime never invents stage names: an assignment may declare `stage`, and a
    process may explicitly map durable worker statuses for its own runtime
    boundary. Unknown or invalid values deliberately remain empty.
    """
    if str(task.get("status") or "") in {"done", "completed", "cancelled", "failed"}:
        return ""
    stages = process["stages"] if isinstance(process.get("stages"), list) else []
    stage_ids = {str(item.get("id") or "") for item in stages if isinstance(item, dict)}
    declared = str(task.get("stage") or "")
    if declared in stage_ids:
        return declared
    boundary = (
        process["runtime_execution_boundary"]
        if isinstance(process.get("runtime_execution_boundary"), dict)
        else {}
    )
    by_status = (
        boundary["stage_by_worker_status"]
        if isinstance(boundary.get("stage_by_worker_status"), dict)
        else {}
    )
    mapped = str(by_status.get(str(run_state.get("status") or "")) or "")
    return mapped if mapped in stage_ids else ""


def resolved_process(
    project_root: Path, process_id: str, core: Any
) -> dict[str, Any] | None:
    """Resolve a process once, then invalidate only when its declaration changes."""
    from processforge_core.maintenance.package_publication import package_read
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )

    root = project_root.resolve()
    manifest = ProjectCoordinationStateService().resolve_project_workplace_manifest(
        root
    )
    workplace = manifest.parent if manifest is not None else None
    with package_read(workplace) as generation:
        key = (str(root), process_id)
        cached = PROCESS_DEFINITION_CACHE.get(key)
        if cached is not None:
            path, modified_ns, process, cached_generation = cached
            try:
                if (
                    cached_generation == generation
                    and path.is_file()
                    and path.stat().st_mtime_ns == modified_ns
                ):
                    return process
            except OSError:
                pass

        from processforge_core.process_catalog.catalog_read import (
            ProcessCatalogReadService,
        )

        catalog = ProcessCatalogReadService(
            root, distribution_root=core.ROOT, workplace_manifest=manifest
        )
        try:
            definition = catalog.resolve_definition(process_id)
        except SystemExit:
            return None
        try:
            modified_ns = definition.path.stat().st_mtime_ns
        except OSError:
            modified_ns = -1
        PROCESS_DEFINITION_CACHE[key] = (
            definition.path,
            modified_ns,
            definition.process,
            generation,
        )
        return definition.process


def declared_stage_obligations(
    project_root: Path, core: Any, *, dependencies: set[Path] | None = None
) -> list[dict[str, Any]]:
    """Read technical obligations from process definitions, never from Runtime policy."""
    from processforge_core.work.consistency import RunTaskInputReader

    inputs = RunTaskInputReader()
    results: list[dict[str, Any]] = []
    process_cache: dict[str, dict[str, Any] | None] = {}
    for task in inputs.active_tasks(project_root):
        process_id = inputs.task_process_id(task)
        if not process_id:
            continue
        if process_id not in process_cache:
            process_cache[process_id] = resolved_process(project_root, process_id, core)
        process = process_cache[process_id]
        if not process:
            continue
        run_id = str(task.get("run_id") or "")
        if dependencies is not None:
            if run_id:
                from processforge_core.work.paths import WorkPaths

                dependencies.add(
                    WorkPaths().worker_run(project_root, run_id, str(task["id"]))[
                        "status"
                    ]
                )
            from processforge_core.work.context_documents import ContextContractInputs

            for output in ContextContractInputs().normalize_required_outputs(
                task.get("required_outputs")
            ):
                from processforge_core.work.outputs import WorkOutputPolicy

                path = WorkOutputPolicy().task_path(project_root, output)
                if path is not None:
                    dependencies.add(path)
            expected = (
                task["expected_report"]
                if isinstance(task.get("expected_report"), dict)
                else {}
            )
            if expected.get("artifact"):
                from processforge_core.work.outputs import WorkOutputPolicy

                path = WorkOutputPolicy().task_path(
                    project_root, {"path": expected["artifact"]}
                )
                if path is not None:
                    dependencies.add(path)
        run_state = (
            core.load_agent_run_state(project_root, run_id, str(task.get("id")))
            if run_id
            else {}
        )
        stage_id = execution_stage(task, run_state, process)
        stages = process["stages"] if isinstance(process.get("stages"), list) else []
        stage = next(
            (
                item
                for item in stages
                if isinstance(item, dict) and str(item.get("id") or "") == stage_id
            ),
            None,
        )
        obligations = (
            stage["automation_bindings"]
            if isinstance(stage, dict)
            and isinstance(stage.get("automation_bindings"), list)
            else []
        )
        if (
            not obligations
            and isinstance(stage, dict)
            and isinstance(stage.get("technical_obligations"), list)
        ):
            obligations = stage["technical_obligations"]
        for obligation in obligations:
            if isinstance(obligation, dict) and str(obligation.get("projector") or ""):
                results.append(
                    {
                        "task": task,
                        "run_state": run_state,
                        "process_id": process_id,
                        "stage_id": stage_id,
                        "process": process,
                        "obligation": obligation,
                    }
                )
    return results


def required_outputs_for_task(
    project_root: Path, task: dict[str, Any]
) -> list[dict[str, Any]]:
    """Read the outputs required by the task's context."""
    from processforge_core.work.context_documents import ContextContractInputs

    required = [
        output_fact(project_root, output)
        for output in ContextContractInputs().normalize_required_outputs(
            task.get("required_outputs")
        )
        if bool(output.get("required", True))
    ]
    expected = (
        task["expected_report"] if isinstance(task.get("expected_report"), dict) else {}
    )
    expected_path = str(expected.get("artifact") or "")
    if expected_path:
        required.append(
            output_fact(project_root, {"id": "expected-report", "path": expected_path})
        )
    return required


def obligation_base(
    item: dict[str, Any], required: list[dict[str, Any]], core: Any
) -> dict[str, Any]:
    """Build common identifiers for a declared stage obligation."""
    task = item["task"]
    obligation = item["obligation"]
    return {
        "id": f"{item['process_id']}:{item['stage_id']}:{obligation.get('id') or 'obligation'}:{task['id']}",
        "projector": str(obligation.get("projector") or ""),
        "task_id": str(task["id"]),
        "run_id": str(task.get("run_id") or ""),
        "process_id": item["process_id"],
        "stage_id": item["stage_id"],
        "obligation_id": str(obligation.get("id") or "obligation"),
        "gate": str(obligation.get("gate") or ""),
        "required_outputs": required,
    }


def build_required_output_readiness(
    item: dict[str, Any], project_root: Path, core: Any
) -> dict[str, Any]:
    """Evaluate the task's required outputs against recorded evidence."""
    task = item["task"]
    required = required_outputs_for_task(project_root, task)
    statuses = {str(output.get("status") or "") for output in required}
    readiness = (
        "invalid"
        if "invalid" in statuses
        else ("missing" if "missing" in statuses else "ready")
    )
    row = obligation_base(item, required, core)
    row["readiness"] = readiness
    row["source_fingerprint"] = content_hash(
        {
            "assignment": task,
            "worker_state": item["run_state"],
            "required_outputs": required,
            "process": item["process"],
            "obligation": item["obligation"],
        }
    )
    return row


def declared_verification_event(
    project_root: Path, task_id: str, verification: dict[str, Any], core: Any
) -> dict[str, Any] | None:
    """Find the event carrying the latest declared verification result."""
    passed_event = str(verification.get("passed_event") or "")
    failed_event = str(verification.get("failed_event") or "")
    from processforge_core.work.consistency import RunTaskInputReader

    return event_journal(project_root).latest_assignment_event(
        RunTaskInputReader().event_runtime_paths(project_root)[0],
        task_id,
        {passed_event, failed_event},
    )


def build_verification_state(
    item: dict[str, Any], project_root: Path, core: Any
) -> dict[str, Any]:
    """Build verification state for the task's stage obligation."""
    task = item["task"]
    obligation = item["obligation"]
    verification = (
        obligation["verification"]
        if isinstance(obligation.get("verification"), dict)
        else {}
    )
    required = required_outputs_for_task(project_root, task)
    event = declared_verification_event(
        project_root, str(task["id"]), verification, core
    )
    passed_event = str(verification.get("passed_event") or "")
    failed_event = str(verification.get("failed_event") or "")
    event_type = str(event.get("event_type") or "") if event else ""
    result = (
        "passed"
        if event_type == passed_event
        else ("failed" if event_type == failed_event else "not_run")
    )
    event_data = event["data"] if event and isinstance(event.get("data"), dict) else {}
    from processforge_core.work.outputs import WorkOutputPolicy

    current_inputs = WorkOutputPolicy().fingerprint(project_root, task)
    evidence_inputs = str(event_data.get("verification_fingerprint") or "")
    readiness = (
        "ready"
        if result == "passed" and evidence_inputs == current_inputs
        else (
            "stale"
            if result == "passed" and evidence_inputs
            else (
                "missing"
                if result == "passed"
                else ("invalid" if result == "failed" else "missing")
            )
        )
    )
    row = obligation_base(item, required, core)
    row["readiness"] = readiness
    row["verification"] = {
        "result": result,
        "event_id": str(event.get("event_id") or "") if event else "",
        "event_type": event_type,
        "time": str(event.get("time") or "") if event else "",
        "input_fingerprint": evidence_inputs,
    }
    row["source_fingerprint"] = content_hash(
        {
            "assignment": task,
            "required_outputs": required,
            "process": item["process"],
            "obligation": obligation,
            "verification": verification,
            "event": event or {},
            "current_inputs": current_inputs,
        }
    )
    return row


PROJECTOR_BUILDERS = {
    "required-output-readiness": build_required_output_readiness,
    "verification-state": build_verification_state,
}


def stage_obligation_rows(
    project_root: Path, core: Any, *, dependencies: set[Path] | None = None
) -> list[dict[str, Any]]:
    """Build the required output and verification rows for the project."""
    rows: list[dict[str, Any]] = []
    for item in declared_stage_obligations(
        project_root, core, dependencies=dependencies
    ):
        builder = PROJECTOR_BUILDERS.get(str(item["obligation"].get("projector") or ""))
        if builder is not None:
            rows.append(builder(item, project_root, core))
    return rows


def rebuild_stage_obligations(project_root: Path, core: Any) -> Path:
    """Rebuild the stage-obligations projection from current project state."""
    key = str(project_root.resolve())
    STAGE_PROJECTION_CACHE.pop(key, None)
    rows = stage_obligation_rows(project_root, core)
    import processforge_core.common.clock as _core_common_clock
    from processforge_core.work.consistency import RunTaskInputReader

    payload = {
        "schema_version": 1,
        "kind": "stage-obligations",
        "generated_at": _core_common_clock.now_utc(),
        "project_id": core.project_id(project_root),
        "source": {
            "event_journal": core.rel(
                RunTaskInputReader().event_runtime_paths(project_root)[0], project_root
            ),
            "authority": "process-definitions+durable-assignments+inspector-state",
        },
        "obligations": rows,
    }
    out = stage_obligations_path(project_root)
    write_json(out, payload)
    return out


def _stage_input_signature(
    project_root: Path, core: Any, dependencies: set[Path]
) -> tuple[Any, ...]:
    flow_root = core.locate_flow_root(project_root)
    paths = dependencies | set((flow_root / "assignments").glob("*.yaml"))
    facts: list[tuple[Any, ...]] = []
    for path in sorted(paths):
        try:
            stat = path.stat()
            facts.append(
                (
                    str(path),
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_size,
                    stat.st_mtime_ns,
                    stat.st_ctime_ns,
                )
            )
        except FileNotFoundError:
            facts.append((str(path), None))
    from processforge_core.work.consistency import RunTaskInputReader

    return (
        tuple(facts),
        event_journal(project_root).verification_revision(
            RunTaskInputReader().event_runtime_paths(project_root)[0]
        ),
    )


def refresh_stage_obligations(project_root: Path, core: Any) -> Path:
    """Refresh the UI cache only after its file inputs or verification state change.

    Work gates still inspect current inputs independently of this projection.
    No journal scan, YAML reload or output hashing occurs on an unchanged tick.
    """
    key = str(project_root.resolve())
    cached = STAGE_PROJECTION_CACHE.get(key)
    out = stage_obligations_path(project_root)
    if (
        cached is not None
        and out.is_file()
        and _stage_input_signature(project_root, core, cached[1]) == cached[0]
    ):
        return out
    dependencies = {
        core.locate_flow_root(project_root) / "process-forge.yaml",
        core.locate_flow_root(project_root) / "process-forge.local.yaml",
    }
    # Capture task inputs before building; a concurrent change leaves the next
    # tick dirty instead of treating an old projection as current.
    before = _stage_input_signature(project_root, core, dependencies)
    rows = stage_obligation_rows(project_root, core, dependencies=dependencies)
    dependencies.update(
        value[0]
        for cache_key, value in PROCESS_DEFINITION_CACHE.items()
        if cache_key[0] == key
    )
    import processforge_core.common.clock as _core_common_clock
    from processforge_core.work.consistency import RunTaskInputReader

    payload = {
        "schema_version": 1,
        "kind": "stage-obligations",
        "generated_at": _core_common_clock.now_utc(),
        "project_id": core.project_id(project_root),
        "source": {
            "event_journal": core.rel(
                RunTaskInputReader().event_runtime_paths(project_root)[0], project_root
            ),
            "authority": "process-definitions+durable-assignments+inspector-state",
        },
        "obligations": rows,
    }
    write_json(out, payload)
    after = _stage_input_signature(project_root, core, dependencies)
    initial_paths = {fact[0] for fact in before[0]}
    stable = before[1] == after[1] and before[0] == tuple(
        fact for fact in after[0] if fact[0] in initial_paths
    )
    if len(STAGE_PROJECTION_CACHE) >= 128:
        STAGE_PROJECTION_CACHE.clear()
    if stable:
        STAGE_PROJECTION_CACHE[key] = (after, dependencies)
    return out


def stage_obligations_payload(project_root: Path) -> dict[str, Any]:
    """Read and validate the published stage-obligations projection."""
    from processforge_core.common.paths import rel
    from processforge_core.runtime.work_state import stage_obligations_freshness
    from processforge_core.work.outputs import WorkOutputPolicy
    from processforge_core.work.worker_assignment import WorkerAssignmentService

    path = stage_obligations_path(project_root)
    if not path.is_file():
        return {
            "status": "missing",
            "path": rel(path, project_root),
            "obligations": [],
        }
    try:
        stored = read_json(path)
    except (OSError, json.JSONDecodeError):
        return {
            "status": "invalid",
            "path": rel(path, project_root),
            "obligations": [],
        }
    if str(stored.get("kind") or "") != "stage-obligations" or not isinstance(
        stored.get("obligations"), list
    ):
        return {
            "status": "invalid",
            "path": rel(path, project_root),
            "obligations": [],
        }
    projected: list[dict[str, Any]] = []
    for row in stored["obligations"]:
        if not isinstance(row, dict):
            continue
        readiness = str(row.get("readiness") or "invalid")
        freshness = "current" if readiness == "ready" else readiness
        try:
            task = WorkerAssignmentService().load(
                project_root, str(row.get("task_id") or "")
            )
            for output in (
                row["required_outputs"]
                if isinstance(row.get("required_outputs"), list)
                else []
            ):
                if isinstance(output, dict):
                    current = output_fact(
                        project_root,
                        {"id": output.get("id"), "path": output.get("path")},
                    )
                    if current.get("status") != output.get("status") or current.get(
                        "sha256"
                    ) != output.get("sha256"):
                        freshness = "stale"
            verification = (
                row["verification"] if isinstance(row.get("verification"), dict) else {}
            )
            if verification and str(
                verification.get("input_fingerprint") or ""
            ) != WorkOutputPolicy().fingerprint(project_root, task):
                freshness = "stale"
        except (OSError, SystemExit, ValueError):
            freshness = "stale"
        projected.append({**row, "freshness": freshness})
    return {
        "status": stage_obligations_freshness(projected),
        "path": rel(path, project_root),
        "generated_at": stored.get("generated_at"),
        "obligations": projected,
    }


def read_json(path: Path) -> dict[str, Any]:
    """Load JSON when the state document is present."""
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write the Runtime host state through its verified store."""
    from processforge_core.runtime_service_state import RuntimeServiceStateWriter

    RuntimeServiceStateWriter().write(path, payload)


def call_quiet(func: Any, args: argparse.Namespace) -> int:
    """Run a Core callable using a private command output stream."""
    from processforge_core.operations.result import CommandOutput

    args._command_output = CommandOutput(None)
    return int(func(args) or 0)


def host_registry(workplace_root: Path):
    """Open the registry for the selected workplace host."""
    from processforge_core.runtime.host_registry import HostRegistry

    return HostRegistry(workplace_root)


def load_state(
    workplace_root: Path, *, sessions: bool = False, prepare: bool = False
) -> dict[str, Any]:
    """Read host state from the registry and prepare it when requested."""
    registry = host_registry(workplace_root)
    if prepare:
        registry.ensure()
    try:
        payload = registry.snapshot(sessions=sessions)
    except FileNotFoundError:
        registry.require_fresh()
        payload = {"projects": [], "sessions": {}, "session_count": 0}
    payload.setdefault("schema_version", 1)
    payload.setdefault("runtime_protocol_version", RUNTIME_PROTOCOL_VERSION)
    payload.setdefault("status", "lazy")
    return payload


@contextmanager
def _registration_errors() -> Iterator[None]:
    """Keep typed maintenance diagnostics when normalizing coverage refusals."""
    from processforge_core.executions.model import ExecutionError
    from processforge_core.maintenance.contracts import MaintenanceError

    try:
        yield
    except MaintenanceError:
        raise
    except (ValueError, TimeoutError) as error:
        raise ExecutionError("execution_activity_unknown") from error


def save_state(
    workplace_root: Path,
    state: dict[str, Any],
    core: Any,
    *,
    budget: Budget | None = None,
) -> None:
    """Persist rebuilt host state with its timestamp and Core identity."""
    from processforge_core.common.clock import now_utc
    from processforge_core.composition import build_core_properties
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    properties = build_core_properties()
    state.update(
        updated_at=now_utc(),
        workplace_root=str(workplace_root),
        schema_version=2,
        processforge_core_version=properties.loaded.version,
        core_identity=properties.report(),
    )
    with ExecutionAdmission().workplace(workplace_root):
        registry = host_registry(workplace_root)
        with _registration_errors():
            registry.merge(state, budget=budget)


def event_exists(project_root: Path, event_id: str, core: Any) -> bool:
    """Check whether the project journal contains a selected event."""
    from processforge_core.work.consistency import RunTaskInputReader

    return event_journal(project_root).contains(
        RunTaskInputReader().event_runtime_paths(project_root)[0], event_id
    )


def stable_event_id(payload: dict[str, Any]) -> str:
    """Reuse a supplied event ID or derive one from stable event fields."""
    raw = payload.get("event_id") or payload.get("id")
    if raw:
        text = str(raw)
        return (
            text
            if text.startswith("evt_")
            else "evt_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
        )
    basis = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return "evt_" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


def resolve_workplace(
    args: argparse.Namespace, project_root: Path | None, core: Any
) -> Path:
    """Resolve the workplace for the selected host command and project."""
    return core.resolve_workplace_root(
        getattr(args, "workplace", None), project_root=project_root
    )


def resolve_project(project_ref: str, core: Any) -> Path:
    """Resolve and validate the project path supplied to the Runtime host."""
    project_root = Path(project_ref).expanduser().resolve()
    from processforge_core.work.consistency import RunTaskInputReader

    RunTaskInputReader().require_flow_root(project_root)
    return project_root


def route_project(project_ref: str, workplace_root: Path, core: Any) -> dict[str, Any]:
    """Resolve a project and read the metadata used for event routing."""
    project_root = resolve_project(project_ref, core)
    manifest = core.locate_flow_root(project_root) / "process-forge.yaml"
    if not manifest.is_file():
        raise SystemExit(f"FAIL: project is not ProcessForge-onboarded: {project_root}")
    from processforge_core.agents.telemetry import TelemetryEventService
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )

    coordination = ProjectCoordinationStateService().effective_project_coordination(
        project_root, str(workplace_root)
    )
    project_key = core.project_id(project_root)
    return {
        "project_id": project_key,
        "project_root": str(project_root),
        "flow_root": TelemetryEventService().flow_label(project_root),
        "effective_mode": coordination.get("effective_mode", "simple"),
        "director_enabled": bool(
            coordination.get("director_available")
            and coordination.get("effective_mode") == "organized"
        ),
    }


def hook_configuration(project_root: Path, workplace_root: Path, core: Any):
    """Read the hook admission configuration for the selected project."""
    from processforge_core.agents.hook_admission import collect_hooks
    from processforge_core.project.configuration_inputs import (
        project_configuration_reader,
    )

    configuration = project_configuration_reader.project_configuration(
        project_root, workplace_root
    )
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )

    coordination = ProjectCoordinationStateService().effective_project_coordination(
        project_root, str(workplace_root)
    )
    return configuration, collect_hooks(
        str(coordination["effective_mode"]), configuration.config
    )


def ignored_hook() -> dict[str, Any]:
    """Build the result returned when an incoming hook is ignored."""
    return {
        "status": "ignored",
        "reason": "garage_hooks_disabled",
        "raw_event_id": None,
        "accepted": False,
        "deduplicated": False,
        "raw_location": None,
        "routing_status": "ignored",
        "normalized_event_ids": [],
        "chat_message_ids": [],
        "diagnostics": {"hook_collection": {"status": "disabled", "mode": "garage"}},
    }


def registration_admission(
    workplace_root: Path, project_roots: list[Path]
) -> AbstractContextManager[None]:
    """Fence routing publication before taking the host's memory lock."""
    from contextlib import ExitStack

    from processforge_core.project.metadata import ProjectMetadataReader
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    @contextmanager
    def admitted() -> Iterator[None]:
        admission = ExecutionAdmission()
        with admission.workplace(workplace_root), ExitStack() as projects:
            admission.check_stopping(workplace_root)
            for root in sorted(
                set(project_roots),
                key=lambda root: (ProjectMetadataReader(root).project_id(), str(root)),
            ):
                projects.enter_context(admission.project(root))
            yield

    return admitted()


def remember_project(state: dict[str, Any], handle: dict[str, Any]) -> None:
    """Record the project in the host's workplace registry."""
    from processforge_core.executions.model import ExecutionError
    from processforge_core.runtime.host_registry import route_identity

    projects = []
    try:
        root, key = route_identity(handle)
        for item in state.get("projects", []):
            prior_root, prior_key = route_identity(item)
            if prior_key == key:
                if prior_root != root:
                    raise ExecutionError("execution_activity_unknown")
            elif prior_root == root:
                raise ExecutionError("execution_activity_unknown")
            else:
                projects.append(item)
    except ValueError as error:
        raise ExecutionError("execution_activity_unknown") from error
    projects.append(handle)
    state["projects"] = sorted(
        projects, key=lambda item: str(item.get("project_id") or "")
    )


def register_worker_project(
    workplace_root: Path, project_root: Path, core: Any
) -> None:
    """Publish observation routing under the start gates, before reservation.

    The selected project's metadata supplies the route; cache membership is not
    launch authority. Only absence initializes a cache. Invalid or incomplete
    prior coverage must never be repaired by hiding other registered projects.
    """
    from processforge_core.executions.model import ExecutionError
    from processforge_core.runtime.execution_admission import ExecutionAdmission
    from processforge_core.runtime.host_registry import route_identity, verify_routes
    from processforge_core.runtime.metrics import Budget, contained, registered_projects

    if not ExecutionAdmission.held(project_root, workplace_root):
        raise ExecutionError("execution_activity_unknown")
    try:
        with state_lock():
            registry = host_registry(workplace_root)
            budget = Budget()
            contained(project_root / ".pf/process-forge.yaml", project_root)
            try:
                handle = route_project(str(project_root), workplace_root, core)
            except SystemExit as error:
                # Translate only the legacy CLI's operational failures.
                if not isinstance(error.code, str) or not error.code.startswith(
                    "FAIL: "
                ):
                    raise
                raise ExecutionError("execution_activity_unknown") from None
            root, key = route_identity(handle)
            if root != project_root or key is None:
                raise ExecutionError("execution_activity_unknown")
            budget.check()
            state = registry.published_snapshot(budget=budget)
            previously_published = state is not None
            if state is None:
                registry.ensure(handle)
                budget = Budget()
                state = registry.snapshot(budget=budget)
            known = any(
                route_identity(item) == (root, key) for item in state["projects"]
            )
            if previously_published and known:
                # The registry proves membership. Recheck the selected manifest
                # under the gates without probing any other project's files.
                verify_routes({"projects": [handle], "sessions": {}}, budget=budget)
                return
            if known:
                verify_routes(state, handle, budget=budget)
                return
            budget.check()
            remember_project(state, handle)
            # Merge checks the union before writing. Admission also needs to
            # confirm the published coverage before the worker is reserved.
            routes = {route_identity(item)[0] for item in state["projects"]}
            save_state(workplace_root, state, core, budget=budget)
            # Merge already budgeted the resulting rows. Bound their readback
            # independently under the same admission deadline.
            readback = Budget()
            readback.deadline = budget.deadline
            published, _registration, complete = registered_projects(
                workplace_root, budget=readback
            )
            if not complete or not routes.issubset(published):
                raise ExecutionError("execution_activity_unknown")
    except (OSError, ValueError, TypeError):
        raise ExecutionError("execution_activity_unknown") from None


def remember_session(
    state: dict[str, Any],
    session_id: str,
    handle: dict[str, Any],
    agent_id: str,
    core: Any,
) -> None:
    """Record a session and its associated project in host state."""
    if not session_id:
        return
    sessions = state.setdefault("sessions", {})
    import processforge_core.common.clock as _core_common_clock

    sessions[session_id] = {
        "cache_only": True,
        "agent_id": agent_id,
        "session_id": session_id,
        "project_id": handle["project_id"],
        "project_root": handle["project_root"],
        "last_seen_at": _core_common_clock.now_utc(),
    }


def ledger_session(session_id: str, workplace_root: Path, core: Any) -> dict[str, Any]:
    """Return the Core-owned session record; Runtime state is never authority."""
    if not session_id:
        return {}
    core.update_stale_agent_presence(workplace_root)
    from processforge_core.agents.presence import AgentPresenceReader

    return AgentPresenceReader(workplace_root).find(session_id=session_id)


def load_input(args: argparse.Namespace) -> dict[str, Any]:
    """Decode event input from the given file or standard input."""
    value = getattr(args, "input", None)
    if not value or value == "-":
        text = input()
    else:
        text = Path(value).read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise SystemExit("FAIL: runtime event input must be a JSON object")
    return data


def normalize_event(
    raw: dict[str, Any], project_root: Path, core: Any
) -> dict[str, Any]:
    """Normalize the event type and payload fields for host ingestion."""
    event_type = str(raw.get("event_type") or raw.get("type") or "")
    if not event_type:
        raise SystemExit("FAIL: runtime event input missing event_type")
    source = raw["source"] if isinstance(raw.get("source"), dict) else {}
    adapter = str(source.get("adapter") or raw.get("adapter") or "generic")
    agent_id = str(
        source.get("agent") or raw.get("agent_id") or raw.get("agent") or "agent"
    )
    session_id = str(source.get("session_id") or raw.get("session_id") or "")
    run_id = str(raw.get("run_id") or "")
    task_id = str(raw.get("task_id") or "")
    subject = str(raw.get("subject") or task_id or run_id or session_id or event_type)
    data = raw["payload"] if isinstance(raw.get("payload"), dict) else raw.get("data")
    if not isinstance(data, dict):
        data = {}
    if run_id and "run_id" not in data:
        data["run_id"] = run_id
    if task_id and "task_id" not in data:
        data["task_id"] = task_id
    from processforge_core.agents.telemetry import TelemetryEventService

    event_id = stable_event_id(raw)
    correlation = raw.get("correlation_id") or session_id or run_id
    if not correlation:
        correlation = (
            "corr-" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:12]
        )
    event = TelemetryEventService().processforge_event(
        project_root,
        event_type,
        session_id=session_id or None,
        assignment_id_value=task_id or None,
        subject=subject,
        data=data,
        correlation_id=str(correlation),
        event_id=event_id,
        actor={
            "type": "agent",
            "id": core.safe_id(agent_id, "agent"),
            "role": str(raw.get("role") or ""),
        },
    )
    event["source"] = f"processforge.runtime.{core.safe_id(adapter, 'adapter')}"
    return event


def ledger_from_event(
    raw: dict[str, Any],
    project_root: Path,
    workplace_root: Path,
    handle: dict[str, Any],
    core: Any,
) -> None:
    """Map a host event to the applicable agent ledger operation."""
    event_type = str(raw.get("event_type") or raw.get("type") or "")
    source = raw["source"] if isinstance(raw.get("source"), dict) else {}
    agent_id = str(
        source.get("agent") or raw.get("agent_id") or raw.get("agent") or "agent"
    )
    session_id = str(source.get("session_id") or raw.get("session_id") or "")
    role = raw.get("role") or source.get("role") or []
    roles = (
        [role]
        if isinstance(role, str) and role
        else [str(item) for item in role]
        if isinstance(role, list)
        else []
    )
    common = {
        "workplace": str(workplace_root),
        "project_root": str(project_root),
        "agent": agent_id,
        "session": session_id,
        "process": str(raw.get("process_id") or ""),
        "run": str(raw.get("run_id") or ""),
        "task": str(raw.get("task_id") or ""),
    }
    if event_type in {"agent.session.started", "agent.session.resumed"}:
        call_quiet(
            core.command_agent_checkin,
            argparse.Namespace(
                **common,
                project_id=handle["project_id"],
                role=roles,
                capability=[],
                supports_specialization=[],
                ttl=int(raw.get("ttl") or 300),
                json=False,
            ),
        )
    elif (
        event_type
        in {"agent.heartbeat", "agent.command.completed", "agent.tool.completed"}
        and session_id
    ):
        from processforge_core.agents.presence import AgentPresenceReader

        presence = AgentPresenceReader(workplace_root).find(
            agent_id=agent_id, session_id=session_id
        )
        if presence:
            call_quiet(core.command_agent_heartbeat, argparse.Namespace(**common))
    elif event_type in {"agent.session.ended", "agent.session.stopped"} and session_id:
        from processforge_core.agents.presence import AgentPresenceReader

        presence = AgentPresenceReader(workplace_root).find(
            agent_id=agent_id, session_id=session_id
        )
        if presence:
            call_quiet(core.command_agent_checkout, argparse.Namespace(**common))


def rebuild_projection(project_root: Path, core: Any) -> Path:
    """Rebuild the host projection for the selected project under the lock."""
    with state_lock():
        import processforge_core.common.clock as _core_common_clock
        from processforge_core.work.consistency import RunTaskInputReader

        events_path, _outbox = RunTaskInputReader().event_runtime_paths(project_root)
        rows = [
            item
            for _sequence, item, _error in event_journal(project_root).records(
                events_path
            )
            if str(item.get("event_type") or "").startswith("agent.")
        ]
        out = projection_path(project_root, core)
        lines = [
            "# Runtime Command History",
            "",
            f"- source: `{core.rel(events_path, project_root)}`",
            f"- generated_at: `{_core_common_clock.now_utc()}`",
            "",
            "| time | event | actor | session | subject | status |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for item in rows:
            data = item["data"] if isinstance(item.get("data"), dict) else {}
            actor = item["actor"] if isinstance(item.get("actor"), dict) else {}
            session = item["session"] if isinstance(item.get("session"), dict) else {}
            status = data.get("status") or data.get("exit_code") or ""
            lines.append(
                "| {time} | `{event}` | `{actor}` | `{session}` | `{subject}` | `{status}` |".format(
                    time=str(item.get("time") or ""),
                    event=str(item.get("event_type") or ""),
                    actor=str(actor.get("id") or ""),
                    session=str(session.get("id") or ""),
                    subject=str(item.get("subject") or ""),
                    status=str(status),
                )
            )
        from processforge_core.runtime_service_state import RuntimeServiceStateWriter

        RuntimeServiceStateWriter().write_text(out, "\n".join(lines) + "\n")
        return out


def command_init(args: argparse.Namespace, core: Any) -> int:
    """Initialize host registration for the selected projects."""
    project_roots = [
        resolve_project(value, core) for value in getattr(args, "project_root", [])
    ]
    workplace_root = resolve_workplace(
        args, project_roots[0] if project_roots else None, core
    )
    with registration_admission(workplace_root, project_roots), state_lock():
        # Import or recovery can refuse coverage before the first merge.
        with _registration_errors():
            state = load_state(workplace_root, prepare=True)
        for project_root in project_roots:
            remember_project(
                state, route_project(str(project_root), workplace_root, core)
            )
        save_state(workplace_root, state, core)
    print(f"RUNTIME_HOST: initialized projects={len(state.get('projects', []))}")
    return 0


def command_event(args: argparse.Namespace, core: Any) -> int:
    """Read and ingest a Runtime host event from the CLI."""
    raw = load_input(args)
    workplace_root = (
        resolve_workplace(args, None, core)
        if getattr(args, "workplace", None)
        else None
    )
    payload = ingest_event(
        raw, workplace_root, core, project_ref=getattr(args, "project_root", None)
    )
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    elif payload.get("routing_status") == "ignored":
        return 0
    else:
        print(
            f"EVENT: {payload['event_id']} duplicate={str(payload['duplicate']).lower()} project={payload['project_id']}"
        )
    return 0


def _ingest_derived_event(
    raw: dict[str, Any],
    workplace_root: Path | None,
    core: Any,
    *,
    project_ref: str | None = None,
    native_activity: bool = False,
    replayed: bool = False,
    admitted_hook_session: bool = False,
) -> dict[str, Any]:
    project_ref = project_ref or raw.get("project_root") or raw.get("cwd")
    if not project_ref:
        raise SystemExit(
            "FAIL: runtime event requires --project-root or project_root/cwd in input"
        )
    project_root = resolve_project(str(project_ref), core)
    workplace_root = workplace_root or core.resolve_workplace_root(
        None, project_root=project_root
    )
    from processforge_core.maintenance.event_ingress import event_ingress_admission

    journal = event_journal(project_root, workplace_root)
    with event_ingress_admission(
        project_root, workplace_root, journal.storage_host, writing=True
    ):
        handle = route_project(str(project_root), workplace_root, core)
        source = raw.get("source")
        if not isinstance(source, dict):
            source = {}
        session_id = str(source.get("session_id") or raw.get("session_id") or "")
        event_type = str(raw.get("event_type") or raw.get("type") or "")
        presence: dict[str, Any] = {}
        if session_id:
            presence = ledger_session(session_id, workplace_root, core)
            if presence:
                if str(presence.get("project_id") or "") != handle["project_id"]:
                    raise PermissionError(
                        "session is not authorized for requested project_root"
                    )
            elif not admitted_hook_session and event_type not in {
                "agent.session.started",
                "agent.session.resumed",
            }:
                raise PermissionError(f"runtime session is not routed: {session_id}")
        event = normalize_event(raw, project_root, core)
        from processforge_core.agents.hook_policy import HookDispatchPolicy
        from processforge_core.work.consistency import RunTaskInputReader

        host_registry(workplace_root).ensure()
        duplicate = event_exists(
            project_root, HookDispatchPolicy().event_id_value(event), core
        )
        if not duplicate or (
            not presence
            and event_type in {"agent.session.started", "agent.session.resumed"}
        ):
            # Native activity refreshes once, after all ingress effects pass.
            # Recovery of a historical event is not evidence of live presence.
            if not native_activity or (
                (
                    event_type in {"agent.session.ended", "agent.session.stopped"}
                    and not presence.get("finished_at")
                    and presence.get("status") != "checked_out"
                )
                or (
                    not replayed
                    and event_type in {"agent.session.started", "agent.session.resumed"}
                )
            ):
                ledger_from_event(raw, project_root, workplace_root, handle, core)
        if session_id and event_type in {
            "agent.session.started",
            "agent.session.resumed",
        }:
            registered = ledger_session(session_id, workplace_root, core)
            if (
                not registered
                or str(registered.get("project_id") or "") != handle["project_id"]
            ):
                raise PermissionError("runtime session registration failed")
        from processforge_core.agents.process_events import ProcessEventRecorder

        duplicate = not ProcessEventRecorder().admit_process_event(
            project_root, event, workplace_root=workplace_root
        )
        with state_lock():
            state = load_state(workplace_root)
            remember_project(state, handle)
            remember_session(
                state,
                session_id,
                handle,
                str(
                    source.get("agent") or raw.get("agent_id") or raw.get("agent") or ""
                ),
                core,
            )
            save_state(workplace_root, state, core)
        projection = projection_path(project_root, core)
        stage_projection = stage_obligations_path(project_root)
        payload = {
            "event_id": HookDispatchPolicy().event_id_value(event),
            "duplicate": duplicate,
            "project_id": handle["project_id"],
            "events": core.rel(
                RunTaskInputReader().event_runtime_paths(project_root)[0], project_root
            ),
            "projection": core.rel(projection, project_root),
            "stage_projection": core.rel(stage_projection, project_root),
        }
        return payload


def _is_native_envelope(raw: dict[str, Any]) -> bool:
    return bool(
        raw.get("provider")
        and raw.get("adapter")
        and raw.get("native_event_type")
        and isinstance(raw.get("raw_payload"), dict)
    )


def _runtime_native_envelope(
    raw: dict[str, Any], project_ref: str | None
) -> dict[str, Any]:
    """Wrap legacy normalized Runtime input without changing its derived ID."""
    source = raw["source"] if isinstance(raw.get("source"), dict) else {}
    return {
        "provider": "processforge",
        "adapter": "runtime-legacy",
        "native_event_type": str(
            raw.get("event_type") or raw.get("type") or "runtime.event"
        ),
        "payload_version": "1",
        "raw_payload": dict(raw),
        "native_event_id": raw.get("event_id"),
        "native_id_scope": "adapter",
        "native_event_id_stable": bool(raw.get("event_id")),
        "source_session_id": str(
            source.get("session_id") or raw.get("session_id") or ""
        )
        or None,
        "source_project_ref": str(
            project_ref or raw.get("project_root") or raw.get("cwd") or ""
        )
        or None,
        "derived_event": dict(raw),
    }


def _ingress_envelope(
    raw: dict[str, Any], project_ref: str | None
) -> tuple[dict[str, Any], bool]:
    if _is_native_envelope(raw):
        return dict(raw), False
    if any(
        key in raw
        for key in (
            "provider",
            "native_event_type",
            "raw_payload",
            "derived_event",
            "derived_conversation_messages",
            "native_id_scope",
            "native_event_id_stable",
        )
    ):
        # A partial native claim must never gain normalized Runtime privileges.
        return {
            "provider": "processforge",
            "adapter": "malformed-envelope",
            "native_event_type": "MalformedNativeEnvelope",
            "raw_payload": dict(raw),
            "payload_version": "1",
            "native_id_scope": "adapter",
            "native_event_id_stable": False,
            "source_session_id": str(
                raw.get("source_session_id") or raw.get("session_id") or ""
            )
            or None,
            "source_project_ref": str(
                raw.get("source_project_ref")
                or project_ref
                or raw.get("project_root")
                or raw.get("cwd")
                or ""
            ),
        }, True
    return _runtime_native_envelope(raw, project_ref), False


def _raw_receipt_payload(receipt: Any) -> dict[str, Any]:
    return {
        "raw_event_id": receipt.raw_event_id,
        "accepted": receipt.accepted,
        "deduplicated": receipt.deduplicated,
        "raw_location": receipt.raw_location,
        "routing_status": receipt.routing_status,
        "normalized_event_ids": list(receipt.normalized_event_ids),
        "chat_message_ids": list(receipt.chat_message_ids),
        "diagnostics": dict(receipt.diagnostics),
    }


def _conversation_denial(
    reason: str, **details: Any
) -> tuple[list[str], dict[str, Any]]:
    return [], {"conversation": {"status": "denied", "reason": reason, **details}}


def _conversation_deferred(
    reason: str, **details: Any
) -> tuple[list[str], dict[str, Any]]:
    return [], {"conversation": {"status": "deferred", "reason": reason, **details}}


def _conversation_reason(diagnostics: dict[str, Any]) -> str:
    conversation = (
        diagnostics["conversation"]
        if isinstance(diagnostics.get("conversation"), dict)
        else {}
    )
    return str(conversation.get("reason") or "")


def _adapter_admission(
    envelope: dict[str, Any],
    project_root: Path,
    core: Any,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> str:
    policy = registry.resolve(envelope)
    if policy is None:
        return "adapter_untrusted"
    try:
        if not policy.valid_raw_identity(envelope) or not policy.validate(envelope):
            return "provenance_rejected"
        session = str(envelope.get("source_session_id") or "")
        derived = envelope.get("derived_event")
        if derived is not None:
            if not isinstance(derived, dict):
                return "provenance_rejected"
            derived_ref = str(derived.get("project_root") or derived.get("cwd") or "")
            if derived_ref and resolve_project(derived_ref, core) != project_root:
                raise PermissionError(
                    "derived event project_root does not match native envelope"
                )
            source = derived.get("source") or {}
            if not isinstance(source, dict):
                return "provenance_rejected"
            # Every supplied session spelling must agree, not only the first.
            if any(
                str(value) != session
                for value in (source.get("session_id"), derived.get("session_id"))
                if value
            ):
                return "provenance_rejected"
        messages = envelope.get("derived_conversation_messages")
        if messages is not None:
            if not isinstance(messages, list) or len(messages) > 128:
                return "provenance_rejected"
            for item in messages:
                if not isinstance(item, dict):
                    return "provenance_rejected"
                source = item.get("content_source") or {}
                if (
                    not isinstance(source, dict)
                    or str(item.get("session_id") or session) != session
                ):
                    return "provenance_rejected"
                for key in ("provider", "adapter", "native_event_type"):
                    if key in source and source[key] != envelope.get(key):
                        return "provenance_rejected"
                if not policy.allows_message(envelope, item):
                    return "provenance_rejected"
    except PermissionError:
        raise
    except (Exception, SystemExit):
        return "provenance_rejected"
    return ""


def _is_worker_conversation(
    envelope: dict[str, Any], registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY
) -> bool:
    policy = registry.resolve(envelope)
    return policy is not None and policy.session_mode == "worker"


def _ensure_hook_session(
    envelope: dict[str, Any],
    project_root: Path,
    workplace_root: Path,
    core: Any,
    registry: AdapterRegistry,
    *,
    register: bool = False,
) -> str:
    """Validate native ownership; register only after admitted activity effects."""
    policy = registry.resolve(envelope)
    if policy is None or policy.session_mode != "ledger":
        return ""
    session_id = str(envelope.get("source_session_id") or "")
    from processforge_core.agents.presence import AgentPresenceReader

    matches = [
        item
        for item in AgentPresenceReader(workplace_root).records()
        if str(item.get("session_id") or "") == session_id
    ]
    if len(matches) > 1:
        return "session_ambiguous"
    if matches:
        if str(matches[0].get("agent_id") or "") != policy.provider:
            return "session_owner_mismatch"
        if register and str(matches[0].get("project_id") or "") != core.project_id(
            project_root
        ):
            raise PermissionError(
                "session is not authorized for requested project_root"
            )
        if matches[0].get("finished_at") or matches[0].get("status") == "checked_out":
            derived = envelope.get("derived_event")
            if (
                register
                or not isinstance(derived, dict)
                or _derived_event_type(derived)
                not in {"agent.session.ended", "agent.session.stopped"}
            ):
                return "session_ended"
            # An exact-owner terminal replay may repair its existing effects;
            # derived routing must not check out this finished presence again.
        # Early validation leaves project denial to the established effect paths;
        # final registration must validate it here, after those paths completed.
        return ""
    if not register or not policy.can_register_session(envelope):
        return ""
    derived = envelope.get("derived_event")
    if isinstance(derived, dict) and _derived_event_type(derived) in {
        "agent.session.started",
        "agent.session.resumed",
    }:
        return ""  # The normal lifecycle registers once through Ledger/Core.
    handle = route_project(str(project_root), workplace_root, core)
    checkin = {
        "event_type": "agent.session.started",
        "session_id": session_id,
        "source": {"agent": policy.provider, "session_id": session_id},
    }
    with registration_admission(workplace_root, [project_root]):
        host_registry(workplace_root).ensure()
        ledger_from_event(checkin, project_root, workplace_root, handle, core)
    presence = ledger_session(session_id, workplace_root, core)
    return (
        ""
        if presence
        and str(presence.get("session_id") or "") == session_id
        and str(presence.get("agent_id") or "") == policy.provider
        and str(presence.get("project_id") or "") == handle["project_id"]
        and not presence.get("finished_at")
        and presence.get("status") != "checked_out"
        else "session_registration_failed"
    )


def _pending_conversation_state_key(
    project_root: Path, session_id: str, core: Any
) -> str:
    project_id = core.project_id(project_root)
    digest = hashlib.sha256(
        json.dumps(
            {"project_id": project_id, "session_id": session_id}, sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    return "pending_" + digest[:32]


def _capture_fingerprint(item: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(item, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


def _capture_delivered(previous: dict[str, Any] | None, item: dict[str, Any]) -> bool:
    if not previous or previous.get("routing_status") != "conversation_flushed":
        return False
    fingerprint = previous.get("capture_sha256")
    if fingerprint is not None and fingerprint != _capture_fingerprint(item):
        raise ValueError("conflicting delivered conversation capture")
    return True


def _defer_conversation_capture(
    envelope: dict[str, Any],
    receipt: Any,
    project_root: Path,
    workplace_root: Path,
    core: Any,
) -> None:
    session_id = str(envelope.get("source_session_id") or "")
    raw_id = str(receipt.raw_event_id or "")
    if not session_id or not raw_id:
        return
    with registration_admission(workplace_root, [project_root]), state_lock():
        key = _pending_conversation_state_key(project_root, session_id, core)
        group = {"project_id": core.project_id(project_root), "session_id": session_id}
        item = {"raw_event_id": raw_id, "envelope": dict(envelope)}
        host_registry(workplace_root).put_capture(key, group, raw_id, item)


def _flush_deferred_conversation(
    project_root: Path,
    workplace_root: Path,
    session_id: str,
    core: Any,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> tuple[list[str], dict[str, Any]]:
    if not session_id:
        return [], {}
    session_key = _pending_conversation_state_key(project_root, session_id, core)
    with registration_admission(workplace_root, [project_root]), state_lock():
        stored = host_registry(workplace_root).pending(session_key)
    if not stored:
        return [], {}
    queued = stored["items"]
    if (
        stored.get("project_id") != core.project_id(project_root)
        or stored.get("session_id") != session_id
    ):
        raise ValueError("pending conversation session scope mismatch")
    for raw_id, item in queued.items():
        if (
            not isinstance(item, dict)
            or item.get("raw_event_id") != raw_id
            or not isinstance(item.get("envelope"), dict)
            or item["envelope"].get("source_session_id") != session_id
        ):
            raise ValueError("invalid pending conversation capture")
        project_ref = item["envelope"].get("source_project_ref")
        if project_ref and resolve_project(project_ref, core) != project_root:
            raise ValueError("pending conversation project scope mismatch")
    if not queued:
        return [], {}
    identifiers: list[str] = []
    failures: list[dict[str, Any]] = []
    succeeded: list[str] = []
    kernel = RawIngressKernel(
        workplace_root, flow_root=core.locate_flow_root(project_root)
    )
    for raw_id, item in queued.items():
        if _capture_delivered(kernel.result(raw_id), item):
            succeeded.append(raw_id)
            continue
        chat_ids, capture_diagnostics = _conversation_messages(
            item["envelope"],
            argparse.Namespace(raw_event_id=raw_id),
            project_root,
            workplace_root,
            core,
            registry=registry,
        )
        identifiers.extend(chat_ids)
        reason = _conversation_reason(capture_diagnostics)
        if reason:
            failures.append({"raw_event_id": raw_id, "reason": reason})
        else:
            # Commit the delivery receipt before retiring the entry. A retry
            # before this commit reuses the transcript's deterministic IDs.
            kernel.finish(
                raw_id,
                {
                    "routing_status": "conversation_flushed",
                    "capture_sha256": _capture_fingerprint(item),
                },
            )
            if not _capture_delivered(kernel.result(raw_id), item):
                raise ValueError("missing conversation delivery receipt")
            succeeded.append(raw_id)
    if succeeded:
        with registration_admission(workplace_root, [project_root]), state_lock():
            host_registry(workplace_root).acknowledge(
                session_key, {raw_id: queued[raw_id] for raw_id in succeeded}
            )
    diagnostics: dict[str, Any] = {
        "deferred_conversation": {
            "flushed": len(queued),
            "chat_message_ids": identifiers,
        }
    }
    if failures:
        diagnostics["deferred_conversation"]["failures"] = failures
    return identifiers, diagnostics


def _derived_event_type(raw: dict[str, Any]) -> str:
    return str(raw.get("event_type") or raw.get("type") or "")


def _derived_session_id(raw: dict[str, Any]) -> str:
    source = raw["source"] if isinstance(raw.get("source"), dict) else {}
    return str(source.get("session_id") or raw.get("session_id") or "")


def _is_safe_automatic_content(content: str) -> bool:
    # Marker names may appear in a safe worker report that explains which
    # private values were withheld. Reject their values (via secret/path
    # checks below), not the vocabulary used to describe that policy.
    return not bool(
        __import__("re").search(r"(?:[a-zA-Z]:[\\/]|/(?:users|home|tmp|var)/)", content)
    )


def _worker_input_contract(
    binding: WorkerBinding, project_root: Path, core: Any
) -> dict[str, Any] | None:
    contract_path = (
        project_root
        / ".pf"
        / "runtime"
        / "agent-runs"
        / binding.run_id
        / binding.task_id
        / "worker-input-contract.json"
    )
    try:
        if (
            not contract_path.resolve().is_relative_to(project_root.resolve())
            or contract_path.is_symlink()
            or contract_path.stat().st_size > 2 * 1024 * 1024
        ):
            return None
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    required = {
        "run_id": binding.run_id,
        "task_id": binding.task_id,
        "attempt": binding.attempt,
        "stdin_payload_hash": binding.content_hash,
        "expected_report": binding.expected_report,
        "summary": binding.summary,
    }
    return (
        required
        if isinstance(contract, dict)
        and all(
            str(contract.get(key) or "") == value for key, value in required.items()
        )
        else None
    )


def _allowed_conversation_message(
    envelope: dict[str, Any],
    item: dict[str, Any],
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> bool:
    policy = registry.resolve(envelope)
    return policy is not None and policy.allows_message(envelope, item)


def _worker_session_authorized(
    envelope: dict[str, Any],
    project_root: Path,
    core: Any,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> bool:
    policy = registry.resolve(envelope)
    binding = policy.worker_binding(envelope) if policy is not None else None
    if (
        policy is None
        or not isinstance(binding, WorkerBinding)
        or binding.category
        not in {
            "input",
            "output",
        }
    ):
        return False
    if not all(
        re.fullmatch(r"[a-z0-9]+(?:-+[a-z0-9]+)*", value)
        for value in (binding.run_id, binding.task_id)
    ) or not re.fullmatch(r"[0-9]+", binding.attempt):
        return False
    if str(envelope.get("source_session_id") or "") != binding.session_id:
        return False
    if (
        binding.content_hash
        != "sha256:" + hashlib.sha256(binding.content.encode("utf-8")).hexdigest()
    ):
        return False
    try:
        from processforge_core.work.worker_assignment import WorkerAssignmentService

        _worker_assignment_service = WorkerAssignmentService()
        task = _worker_assignment_service.load(project_root, binding.task_id)
        if str(task.get("run_id") or "") != binding.run_id:
            return False
        participant = policy.worker_participant(envelope, task)
        if not participant or any(
            item.get("participant") != participant
            for item in envelope.get("derived_conversation_messages", [])
        ):
            return False
        state = core.load_agent_run_state(project_root, binding.run_id, binding.task_id)
        if not state or binding.attempt != str(state.get("attempt") or ""):
            return False
        from processforge_core.work.outputs import WorkOutputPolicy

        expected_report = WorkOutputPolicy().expected_report(task)
        if not expected_report or binding.expected_report != expected_report:
            return False
        from processforge_core.work.outputs import WorkOutputPolicy

        report = WorkOutputPolicy().path(project_root, expected_report)
        if binding.category == "input":
            return _worker_input_contract(binding, project_root, core) is not None
        return (
            report.is_file()
            and report.read_text(encoding="utf-8", errors="replace") == binding.content
        )
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError, SystemExit):
        return False


def _is_session_end_fallback_duplicate(
    envelope: dict[str, Any],
    item: dict[str, Any],
    project_root: Path,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> bool:
    policy = registry.resolve(envelope)
    identifiers, types = (
        policy.fallback_participants(envelope, item) if policy else ((), ())
    )
    if not identifiers and not types:
        return False
    content = item.get("content")
    turn_id = str(item.get("turn_id") or "")
    session_id = str(envelope.get("source_session_id") or "")
    if not isinstance(content, str) or not content.strip() or not session_id:
        return False
    from processforge_core.chat.transcripts import ChatTranscriptReader

    for existing in ChatTranscriptReader(project_root).assistant_candidates(
        session_id, turn_id, content
    ):
        body = existing["message"] if isinstance(existing.get("message"), dict) else {}
        participant = (
            existing["participant"]
            if isinstance(existing.get("participant"), dict)
            else {}
        )
        existing_primary = (
            str(participant.get("id") or "") in identifiers
            or str(participant.get("type") or "") in types
        )
        if (
            (not turn_id or str(existing.get("turn_id") or "") == turn_id)
            and existing_primary
            and body.get("role") == "assistant"
            and body.get("content") == content
        ):
            return True
    return False


def _conversation_messages(
    envelope: dict[str, Any],
    receipt: Any,
    project_root: Path,
    workplace_root: Path,
    core: Any,
    *,
    ended_session_presence: dict[str, Any] | None = None,
    admitted_hook_session: bool = False,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> tuple[list[str], dict[str, Any]]:
    reason = _adapter_admission(envelope, project_root, core, registry)
    if reason:
        return _conversation_denial(reason)
    policy = registry.resolve(envelope)
    messages = envelope.get("derived_conversation_messages")
    if messages is None:
        return [], {}
    if not isinstance(messages, list):
        return _conversation_denial("messages_not_list")
    session_id = str(envelope.get("source_session_id") or "")
    if not session_id:
        return _conversation_denial("missing_session")
    is_worker = _is_worker_conversation(envelope, registry)
    presence = ledger_session(session_id, workplace_root, core)
    if is_worker:
        authorized = _worker_session_authorized(envelope, project_root, core, registry)
    else:
        active_presence = presence or ended_session_presence or {}
        authorized = (
            str(active_presence.get("project_id") or "")
            == core.project_id(project_root)
            if active_presence
            else admitted_hook_session
        )
    if not authorized:
        return _conversation_denial("session_not_authorized", session_id=session_id)
    identifiers: list[str] = []
    for sequence, item in enumerate(messages):
        if not isinstance(item, dict):
            return _conversation_denial("message_not_object", sequence=sequence)
        content = item.get("content")
        role = str(item.get("message_role") or "")
        participant = (
            item["participant"] if isinstance(item.get("participant"), dict) else {}
        )
        source = (
            item["content_source"]
            if isinstance(item.get("content_source"), dict)
            else {}
        )
        if (
            not isinstance(content, str)
            or not content.strip()
            or role not in {"user", "assistant", "system"}
        ):
            return _conversation_denial("invalid_message", sequence=sequence)
        if not _allowed_conversation_message(envelope, item, registry):
            return _conversation_denial(
                "untrusted_conversation_provenance", sequence=sequence
            )
        if _is_session_end_fallback_duplicate(envelope, item, project_root, registry):
            continue
        # A PF-owned expected report has already passed task/attempt/path and
        # exact-content authorization, then native-id/hash/provenance checks.
        # Its private transcript may retain diagnostic path text. Native host
        # messages and all metadata retain the automatic-capture path filter.
        owned_report = (
            is_worker and policy is not None and policy.owns_report(envelope, item)
        )
        if (
            not owned_report and not _is_safe_automatic_content(content)
        ) or not _is_safe_automatic_content(
            json.dumps(source, ensure_ascii=False, sort_keys=True)
        ):
            return _conversation_denial("unsafe_automatic_content", sequence=sequence)

        from processforge_core.common.privacy import contains_secret_value

        if contains_secret_value(content):
            return _conversation_denial("unsafe_automatic_content", sequence=sequence)
        raw_id = str(receipt.raw_event_id or "")
        key = deterministic_derived_key(
            raw_id,
            "conversation_message",
            f"processforge.conversation-capture.{envelope['adapter']}",
            "1",
            {
                "session_id": session_id,
                "turn_id": str(item.get("turn_id") or raw_id),
                "message_role": role,
                "delivery_sequence": int(
                    (item.get("delivery") or {}).get("sequence") or sequence
                ),
                "content_hash": "sha256:"
                + hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
        )
        message_id = "msg_" + key[:32]
        event_id = (
            "evt_"
            + hashlib.sha256(
                ("chat.message.recorded:" + message_id).encode("utf-8")
            ).hexdigest()[:32]
        )
        from processforge_core.chat.writer import ChatTranscriptWriter

        _path, record, _event = ChatTranscriptWriter().append_chat_message(
            project_root,
            session_id=session_id,
            participant_id=str(
                participant.get("id") or envelope.get("adapter") or "agent"
            ),
            participant_role=str(participant.get("role") or role),
            participant_type=str(participant.get("type") or "agent"),
            message_role=role,
            content=content,
            turn_id=str(item.get("turn_id") or raw_id),
            parent_message_id=str(item.get("parent_message_id") or "") or None,
            source_kind=str(source.get("kind") or "automatic_capture"),
            assignment_id_value=str(
                (envelope.get("raw_payload") or {}).get("task_id") or ""
            )
            or None,
            message_id=message_id,
            event_id=event_id,
        )
        identifiers.append(str(record.get("message_id") or message_id))
    return identifiers, {}


def ingest_event(
    raw: dict[str, Any],
    workplace_root: Path | None,
    core: Any,
    *,
    project_ref: str | None = None,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> dict[str, Any]:
    """Validate and process an event against its project and session scope."""
    from contextlib import ExitStack

    from pf_native_control import current_entry

    from processforge_core.project.configuration_inputs import configuration_operation

    with ExitStack() as operation:
        entry = current_entry()
        if entry is not None:
            operation.enter_context(entry.operation())
        envelope, _malformed = _ingress_envelope(raw, project_ref)
        source = str(envelope.get("source_project_ref") or project_ref or "")
        project = resolve_project(source, core) if source else None
        selected_workplace = workplace_root
        if project is not None:
            selected_workplace = selected_workplace or core.resolve_workplace_root(
                None, project_root=project
            )
            operation.enter_context(
                configuration_operation(project, selected_workplace)
            )
        return _ingest_event_operation(
            raw, selected_workplace, core, project_ref=project_ref, registry=registry
        )


def _ingest_event_operation(
    raw: dict[str, Any],
    workplace_root: Path | None,
    core: Any,
    *,
    project_ref: str | None = None,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> dict[str, Any]:
    from processforge_core import diagnostics

    envelope, _malformed = _ingress_envelope(raw, project_ref)
    source = str(envelope.get("source_project_ref") or project_ref or "")
    project = resolve_project(source, core) if source else None
    logger = diagnostics.for_project(
        project, session_id=envelope.get("source_session_id")
    )
    with diagnostics.operation(
        logger,
        "runtime",
        "runtime.ingress",
        project_root=str(project) if project else None,
        session_id=envelope.get("source_session_id"),
        build=diagnostics.identity_for(logger, __file__),
    ):
        result = _ingest_event(
            raw, workplace_root, core, project_ref=project_ref, registry=registry
        )
        diagnostics.emit(
            "info",
            "runtime.ingress_result",
            {
                key: result.get(key)
                for key in ("status", "routing_status", "raw_event_id")
            },
            component="runtime",
        )
        return result


def _ingest_event(
    raw: dict[str, Any],
    workplace_root: Path | None,
    core: Any,
    *,
    project_ref: str | None = None,
    registry: AdapterRegistry = DEFAULT_ADAPTER_REGISTRY,
) -> dict[str, Any]:
    """Persist a private raw event before attempting its derived project effect.

    Adapters provide native envelopes and may attach an already-normalized
    ``derived_event``.  The Host remains provider-neutral: it only validates
    project scope and executes the existing normalized-event behavior.
    """
    envelope, malformed = _ingress_envelope(raw, project_ref)
    source_project_ref = str(envelope.get("source_project_ref") or project_ref or "")
    if not source_project_ref:
        raise SystemExit(
            "FAIL: runtime event requires --project-root or project_root/cwd in input"
        )
    project_root = resolve_project(source_project_ref, core)
    workplace_root = workplace_root or core.resolve_workplace_root(
        None, project_root=project_root
    )
    policy = registry.resolve(envelope)
    configuration, collect = hook_configuration(project_root, workplace_root, core)
    # Explicit PF operations include governed worker report collection; this
    # setting controls automatic observer hooks, not their mandatory results.
    if not collect and not (
        policy is not None and policy.session_mode in {"none", "worker"}
    ):
        return ignored_hook()
    try:
        identity_valid = policy is None or policy.valid_raw_identity(envelope)
    except (Exception, SystemExit):
        identity_valid = False
    # Invalid provider identity controls must not alias a legitimate receipt
    # (e.g. an ignored unstable native ID). Preserve its exact raw payload in
    # a distinct deterministic namespace, then deny effects after persistence.
    raw_version = str(envelope.get("payload_version") or "1")
    if not identity_valid:
        claimed = {
            key: envelope.get(key)
            for key in (
                "provider",
                "adapter",
                "native_event_type",
                "native_event_id",
                "native_id_scope",
                "native_event_id_stable",
                "payload_version",
            )
        }
        raw_version = (
            "processforge.rejected-identity.v1:"
            + hashlib.sha256(
                json.dumps(claimed, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        )
    native = NativeAgentEvent(
        provider=str(envelope["provider"]),
        adapter=str(envelope["adapter"]),
        native_event_type=str(envelope["native_event_type"]),
        raw_payload=dict(envelope["raw_payload"]),
        payload_version=raw_version,
        native_event_id=(str(envelope.get("native_event_id") or "") or None)
        if identity_valid
        else None,
        native_id_scope=str(envelope.get("native_id_scope") or "provider")
        if identity_valid
        else "adapter",
        native_event_id_stable=bool(envelope.get("native_event_id_stable", True))
        if identity_valid
        else False,
        source_session_id=str(envelope.get("source_session_id") or "") or None,
        source_project_ref=source_project_ref,
    )
    settings = configuration.config.logging
    # Take admission before the journal's identity gate, just as the derived
    # event writer does. Release both before starting the raw receipt.
    from processforge_core.maintenance.event_ingress import event_ingress_admission
    from processforge_core.work.consistency import RunTaskInputReader

    journal = event_journal(project_root, workplace_root)
    with event_ingress_admission(project_root, workplace_root, journal.storage_host):
        journal.count(RunTaskInputReader().event_runtime_paths(project_root)[0])
    from processforge_core.configuration import ConfigurationProvider

    pinned = ConfigurationProvider.pinned(
        configuration.config, errors=configuration.errors
    )
    kernel = RawIngressKernel(
        workplace_root,
        flow_root=core.locate_flow_root(project_root),
        record_raw=settings.raw_hooks,
        configuration=pinned,
    )
    receipt = kernel.ingest(native)
    response = _raw_receipt_payload(receipt)
    response["diagnostics"]["logging"] = {
        "raw_hooks": settings.raw_hooks,
        "events": settings.events,
    }
    if configuration.errors:
        response["diagnostics"]["configuration_errors"] = list(configuration.errors)
    if not receipt.accepted:
        return response
    reason = (
        _adapter_admission(envelope, project_root, core, registry)
        if identity_valid and not malformed
        else "provenance_rejected"
    )
    if reason:
        response = {
            **response,
            "routing_status": "denied",
            "diagnostics": {
                **response["diagnostics"],
                "adapter": {"status": "denied", "reason": reason},
                "conversation": {"status": "denied", "reason": reason},
            },
        }
        kernel.finish(str(receipt.raw_event_id), response)
        return response

    reason = _ensure_hook_session(
        envelope, project_root, workplace_root, core, registry
    )
    if reason:
        response["routing_status"] = "denied"
        response["diagnostics"]["conversation"] = {"status": "denied", "reason": reason}
        kernel.finish(str(receipt.raw_event_id), response)
        return response

    if receipt.deduplicated:
        previous = kernel.result(str(receipt.raw_event_id))
        required_ids = (
            list(previous.get("normalized_event_ids", [])) if previous else []
        )
        if previous:
            required_ids.extend(
                "evt_"
                + hashlib.sha256(
                    ("chat.message.recorded:" + message_id).encode("utf-8")
                ).hexdigest()[:32]
                for message_id in previous.get("chat_message_ids", [])
            )
        if (
            previous
            and previous.get("routing_status") == "routed"
            and not _conversation_reason(previous.get("diagnostics", {}))
            and (
                policy is None
                or policy.session_mode != "ledger"
                or bool(
                    ledger_session(
                        str(envelope.get("source_session_id") or ""),
                        workplace_root,
                        core,
                    )
                )
            )
            and all(
                event_exists(project_root, identifier, core)
                for identifier in required_ids
            )
        ):
            return {
                **previous,
                "deduplicated": True,
                "duplicate": True,
                "diagnostics": {
                    **previous.get("diagnostics", {}),
                    **response["diagnostics"],
                },
            }

    derived = envelope.get("derived_event")
    derived_event_type = (
        _derived_event_type(derived) if isinstance(derived, dict) else ""
    )
    derived_session_id = (
        _derived_session_id(derived) if isinstance(derived, dict) else ""
    )
    # This local admission is not a presence record. A first native activity
    # may publish its validated effects before Core check-in, but historical
    # receipts and raw-only input must never acquire enrollment authority.
    admitted_hook_session = bool(
        policy is not None
        and policy.session_mode == "ledger"
        and policy.can_register_session(envelope)
        and not receipt.deduplicated
        and derived_event_type
        not in {
            "agent.session.started",
            "agent.session.resumed",
            "agent.session.ended",
            "agent.session.stopped",
        }
        and (isinstance(derived, dict) or envelope.get("derived_conversation_messages"))
        and not ledger_session(
            str(envelope.get("source_session_id") or ""), workplace_root, core
        )
    )
    ended_session_presence: dict[str, Any] | None = None
    if (
        isinstance(derived, dict)
        and derived_event_type in {"agent.session.ended", "agent.session.stopped"}
        and isinstance(envelope.get("derived_conversation_messages"), list)
        and derived_session_id
    ):
        ended_session_presence = ledger_session(
            derived_session_id, workplace_root, core
        )

    if isinstance(derived, dict):
        derived_ref = str(derived.get("project_root") or derived.get("cwd") or "")
        if derived_ref and resolve_project(derived_ref, core) != project_root:
            raise PermissionError(
                "derived event project_root does not match native envelope"
            )
        # Preserve the established CLI/Runtime 403 behavior for project/session
        # denial.  The raw receipt already exists at this point for later audit.
        routed = _ingest_derived_event(
            derived,
            workplace_root,
            core,
            project_ref=str(project_root),
            native_activity=policy is not None and policy.session_mode == "ledger",
            replayed=receipt.deduplicated,
            admitted_hook_session=admitted_hook_session,
        )
        response = {
            **routed,
            **response,
            "routing_status": "routed",
            "normalized_event_ids": [str(routed["event_id"])],
        }
        if derived_event_type in {"agent.session.started", "agent.session.resumed"}:
            flushed_ids, flushed_diagnostics = _flush_deferred_conversation(
                project_root, workplace_root, derived_session_id, core, registry
            )
            response["chat_message_ids"] = [*response["chat_message_ids"], *flushed_ids]
            response["diagnostics"] = {**response["diagnostics"], **flushed_diagnostics}

    chat_message_ids, conversation_diagnostics = _conversation_messages(
        envelope,
        receipt,
        project_root,
        workplace_root,
        core,
        ended_session_presence=ended_session_presence,
        admitted_hook_session=admitted_hook_session,
        registry=registry,
    )
    deferred = False
    if (
        _conversation_reason(conversation_diagnostics) == "session_not_authorized"
        and not _is_worker_conversation(envelope, registry)
        and derived_event_type not in {"agent.session.ended", "agent.session.stopped"}
        and str(envelope.get("source_session_id") or "")
        and not ledger_session(
            str(envelope.get("source_session_id") or ""), workplace_root, core
        )
    ):
        _defer_conversation_capture(
            envelope, receipt, project_root, workplace_root, core
        )
        deferred = True
        chat_message_ids, conversation_diagnostics = _conversation_deferred(
            "session_not_authorized",
            session_id=str(envelope.get("source_session_id") or ""),
        )
    response["chat_message_ids"] = [*response["chat_message_ids"], *chat_message_ids]
    response["diagnostics"] = {**response["diagnostics"], **conversation_diagnostics}
    if (
        policy is not None
        and policy.session_mode == "ledger"
        and policy.can_register_session(envelope)
        and not receipt.deduplicated
        and not response.get("duplicate")
        and not _conversation_reason(conversation_diagnostics)
        and (isinstance(derived, dict) or chat_message_ids)
        and derived_event_type
        not in {
            "agent.session.started",
            "agent.session.resumed",
            "agent.session.ended",
            "agent.session.stopped",
        }
    ):
        if admitted_hook_session:
            reason = _ensure_hook_session(
                envelope, project_root, workplace_root, core, registry, register=True
            )
            if reason:
                response["routing_status"] = "denied"
                response["diagnostics"]["conversation"] = {
                    "status": "denied",
                    "reason": reason,
                }
                kernel.finish(str(receipt.raw_event_id), response)
                return response
        presence = ledger_session(
            str(envelope.get("source_session_id") or ""), workplace_root, core
        )
        if (
            not admitted_hook_session
            and presence
            and presence.get("agent_id") == policy.provider
            and presence.get("project_id") == core.project_id(project_root)
            and not presence.get("finished_at")
            and presence.get("status") != "checked_out"
        ):
            call_quiet(
                core.command_agent_heartbeat,
                argparse.Namespace(
                    workplace=str(workplace_root),
                    project_root=str(project_root),
                    agent=policy.provider,
                    session=presence["session_id"],
                ),
            )
    if not deferred:
        kernel.finish(str(receipt.raw_event_id), response)
    return response


def command_status(args: argparse.Namespace, core: Any) -> int:
    """Report Runtime host state for the requested projects."""
    project_roots = [
        resolve_project(value, core) for value in getattr(args, "project_root", [])
    ]
    workplace_root = resolve_workplace(
        args, project_roots[0] if project_roots else None, core
    )
    payload = status_payload(workplace_root, project_roots, core)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(
            f"RUNTIME_HOST: projects={len(payload['projects'])} sessions={len(payload['sessions'])} ledger_sessions={payload['ledger_sessions']}"
        )
    return 0


def status_payload(
    workplace_root: Path, project_roots: list[Path], core: Any
) -> dict[str, Any]:
    """Collect workplace and project host status under admission."""
    with registration_admission(workplace_root, project_roots), state_lock():
        state = load_state(workplace_root, prepare=True)
        for project_root in project_roots:
            remember_project(
                state, route_project(str(project_root), workplace_root, core)
            )
        core.update_stale_agent_presence(workplace_root)
        from processforge_core.agents.presence import AgentPresenceReader

        payload = {
            "schema_version": 1,
            "runtime_protocol_version": RUNTIME_PROTOCOL_VERSION,
            "status": "lazy",
            "pid": os.getpid(),
            "workplace_root": str(workplace_root),
            "projects": state.get("projects", []),
            "sessions": host_registry(workplace_root).snapshot(sessions=True)[
                "sessions"
            ],
            "ledger_sessions": len(AgentPresenceReader(workplace_root).records()),
        }
        save_state(workplace_root, state, core)
        return payload


def project_for_session(
    args: argparse.Namespace, workplace_root: Path, core: Any
) -> Path:
    """Resolve the project for an explicit selector or registered session."""
    session_id = getattr(args, "session", None)
    if getattr(args, "project_root", None):
        return resolve_project(getattr(args, "project_root"), core)
    if not session_id:
        raise SystemExit("FAIL: --session or --project-root is required")
    presence = ledger_session(str(session_id), workplace_root, core)
    project_ref = str(presence.get("project_root") or "") if presence else ""
    if not project_ref:
        raise SystemExit(
            f"FAIL: runtime session is not routed by Agent Ledger: {session_id}"
        )
    project_root = resolve_project(project_ref, core)
    if str(presence.get("project_id") or "") != core.project_id(project_root):
        raise SystemExit(f"FAIL: Agent Ledger project binding is invalid: {session_id}")
    return project_root


def command_project_state(args: argparse.Namespace, core: Any) -> int:
    """Report the selected project's state through the host CLI."""
    workplace_root = resolve_workplace(args, None, core)
    payload = project_state_payload(
        workplace_root,
        core,
        session=getattr(args, "session", None),
        project_root_ref=getattr(args, "project_root", None),
    )
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        if getattr(args, "json", False)
        else _canonical_dump_yaml(payload)
    )
    return 0


def project_state_payload(
    workplace_root: Path,
    core: Any,
    *,
    session: str | None = None,
    project_root_ref: str | None = None,
) -> dict[str, Any]:
    """Build the project state response for the caller's session."""
    project_root = project_for_session(
        argparse.Namespace(session=session, project_root=project_root_ref),
        workplace_root,
        core,
    )
    handle = route_project(str(project_root), workplace_root, core)
    context = core.project_context_check_result(
        project_root, explicit_workplace=str(workplace_root)
    )
    return {
        "project": handle,
        "context_status": context.get("status"),
        "policy_action": (context.get("policy") or {}).get("action"),
    }


def active_execution_records(project_root: Path, core: Any) -> list[dict[str, Any]]:
    """Return current execution facts directly from durable assignments and run state."""
    flow_root = core.locate_flow_root(project_root)
    records: list[dict[str, Any]] = []
    process_cache: dict[str, dict[str, Any] | None] = {}
    for assignment_path in sorted((flow_root / "assignments").glob("*.yaml")):
        task = core.load_yaml_document(assignment_path)
        if not isinstance(task, dict) or not task.get("id"):
            continue
        task_status = str(task.get("status") or "")
        if task_status in {"done", "completed", "cancelled", "failed"}:
            continue
        from processforge_core.work.consistency import RunTaskInputReader

        process_id = RunTaskInputReader().task_process_id(task)
        if process_id not in process_cache:
            process_cache[process_id] = (
                resolved_process(project_root, process_id, core) if process_id else None
            )
        process = process_cache[process_id]
        run_id = str(task.get("run_id") or "")
        run_state = (
            core.load_agent_run_state(project_root, run_id, str(task["id"]))
            if run_id
            else {}
        )
        stage_id = execution_stage(task, run_state, process) if process else ""
        worker_status = str(run_state.get("status") or "")
        priority = (
            0
            if worker_status == "running"
            else (
                1
                if task_status in {"in_progress", "debugging", "review", "blocked"}
                else 2
            )
        )
        records.append(
            {
                "process_id": process_id,
                "stage_id": stage_id,
                "run_id": run_id,
                "task_id": str(task["id"]),
                "assignment": core.rel(assignment_path, project_root),
                "task_status": task_status,
                "worker_status": worker_status,
                "priority": priority,
                "stage": next(
                    (
                        item
                        for item in process.get("stages", [])
                        if isinstance(item, dict)
                        and str(item.get("id") or "") == stage_id
                    ),
                    {},
                )
                if process and stage_id
                else {},
            }
        )
    return sorted(
        records, key=lambda item: (item["priority"], item["run_id"], item["task_id"])
    )


def command_work_state(args: argparse.Namespace, core: Any) -> int:
    """Report the selected Work through the host CLI."""
    workplace_root = resolve_workplace(args, None, core)
    payload = work_state_payload(
        workplace_root,
        core,
        session=getattr(args, "session", None),
        project_root_ref=getattr(args, "project_root", None),
    )
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        if getattr(args, "json", False)
        else _canonical_dump_yaml(payload)
    )
    return 0


def work_state_payload(
    workplace_root: Path,
    core: Any,
    *,
    session: str | None = None,
    project_root_ref: str | None = None,
) -> dict[str, Any]:
    """Read the requested Work and its related host state."""
    from processforge_core.agents.presence import AgentPresenceReader
    from processforge_core.composition import build_process_execution_service

    project_root = project_for_session(
        argparse.Namespace(session=session, project_root=project_root_ref),
        workplace_root,
        core,
    )
    handle = route_project(str(project_root), workplace_root, core)
    from processforge_core.runtime.supervisor_inputs import SupervisorStateInputs
    from processforge_core.runtime.work_state import project_current_work_state
    from processforge_core.work.consistency import RunTaskInputReader

    events_path, _outbox = RunTaskInputReader().event_runtime_paths(project_root)
    from processforge_core.common.json_io import json_read

    supervisor = json_read(SupervisorStateInputs().supervisor_state_path(project_root))
    projection = stage_obligations_payload(project_root)
    execution = active_execution_records(project_root, core)
    declarative_state = build_process_execution_service(
        project_root, workplace_root, core
    ).state(session_id=str(session or ""))
    event_rows = journal_events(project_root, core)
    current_work_state = project_current_work_state(
        project_id=handle["project_id"],
        execution=execution,
        declarative_state=declarative_state,
        projection=projection,
        presence_records=AgentPresenceReader(workplace_root).records(),
        latest_event=event_rows[-1] if event_rows else {},
    )
    return {
        "project": handle,
        "current_session": core.read_current_project_session(project_root),
        "agent_presence": [
            item
            for item in AgentPresenceReader(workplace_root).records()
            if str(item.get("project_id") or "") == handle["project_id"]
        ],
        "events_path": core.rel(events_path, project_root),
        "event_count": event_journal(project_root).count(events_path),
        "supervisor": supervisor,
        "projections": {"stage_obligations": projection},
        "current_work_state": current_work_state,
    }


def command_resolve(args: argparse.Namespace, core: Any) -> int:
    """Resolve a resource through the host CLI."""
    workplace_root = resolve_workplace(args, None, core)
    payload = resolve_payload(
        workplace_root,
        core,
        session=getattr(args, "session", None),
        project_root_ref=getattr(args, "project_root", None),
    )
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        if getattr(args, "json", False)
        else _canonical_dump_yaml(payload)
    )
    return 0


def resolve_payload(
    workplace_root: Path,
    core: Any,
    *,
    session: str | None = None,
    project_root_ref: str | None = None,
    resource_id: str | None = None,
) -> dict[str, Any]:
    """Resolve a resource under the caller's selected project scope."""
    from processforge_core.composition import build_resource_resolve_service

    project_root = project_for_session(
        argparse.Namespace(session=session, project_root=project_root_ref),
        workplace_root,
        core,
    )
    handle = route_project(str(project_root), workplace_root, core)
    resolved_payload = build_resource_resolve_service(
        project_root, workplace_root
    ).resolve(resource_id=resource_id)
    payload: dict[str, Any] = {
        "workplace_root": str(workplace_root),
        "project": handle,
        "session": session or "",
    }
    if not resource_id:
        return payload
    return {**payload, "resource": resolved_payload.get("resource", {})}


def workplace_state_payload(workplace_root: Path, core: Any) -> dict[str, Any]:
    """Build workplace host status from registrations and agent presence."""
    core.update_stale_agent_presence(workplace_root)
    from processforge_core.agents.presence import AgentPresenceReader

    presence = AgentPresenceReader(workplace_root).records()
    projects: dict[str, dict[str, Any]] = {}
    for item in presence:
        project_id = str(item.get("project_id") or "")
        if project_id:
            projects.setdefault(
                project_id, {"project_id": project_id, "sessions": 0, "online": 0}
            )["sessions"] += 1
            if item.get("status") == "online":
                projects[project_id]["online"] += 1
    return {
        "workplace_root": str(workplace_root),
        "agent_ledger": presence,
        "projects": sorted(projects.values(), key=lambda item: item["project_id"]),
        "runtime_cache": "derived",
    }


def command_tick(args: argparse.Namespace, core: Any) -> int:
    """Process a host tick for the selected projects."""
    project_roots = [
        resolve_project(value, core) for value in getattr(args, "project_root", [])
    ]
    if not project_roots:
        raise SystemExit("FAIL: runtime-host tick requires at least one --project-root")
    workplace_root = resolve_workplace(args, project_roots[0], core)
    payload, status = tick_payload(
        workplace_root,
        project_roots,
        core,
        director=getattr(args, "director", False),
        inspector=getattr(args, "inspector", False),
        run=getattr(args, "run", None),
        profile=getattr(args, "profile", None),
        driver=getattr(args, "driver", None),
        wait_ttl=getattr(args, "wait_ttl", 3600),
        lease_ttl=getattr(args, "lease_ttl", 3600),
    )
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        if getattr(args, "json", False)
        else _canonical_dump_yaml(payload)
    )
    return status


def _check_dispatch_recovery(
    workplace_root: Path, project_root: Path, check: TickObservation
) -> None:
    """Only the journal that selected the failed delivery can confirm recovery."""
    if check.dispatch is None:
        return
    from processforge_core.work.consistency import RunTaskInputReader

    journal = event_journal(project_root, workplace_root)
    path, _ = RunTaskInputReader().event_runtime_paths(project_root)
    check.dispatch = journal.dispatch_boundary(path, check.dispatch)


def tick_payload(
    workplace_root: Path,
    project_roots: list[Path],
    core: Any,
    *,
    director: bool = False,
    inspector: bool = False,
    projection: bool = True,
    presence: bool = True,
    run: str | None = None,
    profile: str | None = None,
    driver: str | None = None,
    wait_ttl: int = 3600,
    lease_ttl: int = 3600,
    inspector_observations: InspectorObservations | None = None,
    _observation: TickObservation | None = None,
) -> tuple[dict[str, Any], int]:
    """Run one tick of pending host work and produce its results."""
    from contextlib import ExitStack

    from pf_native_control import current_entry

    from processforge_core.agents.process_events import PendingDispatchError
    from processforge_core.maintenance.contracts import MaintenanceError
    from processforge_core.maintenance.diagnostics import observe_workplace_identity
    from processforge_core.maintenance.project_event_maintenance import (
        PROJECT_EVENT_MAINTENANCE_BUSY,
    )
    from processforge_core.operations.result import CommandOutput
    from processforge_core.project.configuration_inputs import configuration_operation
    from processforge_core.runtime.health import TickObservation

    with ExitStack() as operation:
        entry = current_entry()
        if entry is not None:
            operation.enter_context(entry.operation())
        # Admission fences routing publication and commits, not the potentially
        # unbounded Inspector/projection scans between them. The native image
        # lease remains live throughout the pass.
        if presence:
            core.update_stale_agent_presence(workplace_root)
        with registration_admission(workplace_root, project_roots):
            handles = [
                route_project(str(root), workplace_root, core) for root in project_roots
            ]
        results: list[dict[str, Any]] = []
        status = 0
        scheduler_status = 0
        for project_root, handle in zip(project_roots, handles):
            check = _observation if _observation is not None else TickObservation()
            item: dict[str, Any] = {
                "project_id": handle["project_id"],
                "effective_mode": handle["effective_mode"],
                "director": "skipped",
                "inspector": "skipped",
            }
            try:
                with configuration_operation(project_root, workplace_root):
                    if director:
                        if handle["effective_mode"] == "organized":
                            check.current = "director"
                            rc = call_quiet(
                                core.command_agent_director_tick,
                                argparse.Namespace(
                                    workplace=str(workplace_root),
                                    project_root=str(project_root),
                                    project_id=handle["project_id"],
                                    wait_ttl=wait_ttl,
                                    lease_ttl=lease_ttl,
                                    _automatic_tick=True,
                                ),
                            )
                            check.finish("director_tick_failed" if rc else None)
                            item["director"] = "tick"
                            status = status or rc
                            scheduler_status = scheduler_status or rc
                        else:
                            item["director"] = "skipped_simple"
                    if inspector:
                        check.current = "inspector"
                        observation = core.supervisor_tick_result(
                            argparse.Namespace(
                                project_root=str(project_root),
                                run=run,
                                profile=profile,
                                driver=driver,
                                start_allowed=False,
                                _inspector_observations=inspector_observations,
                                _command_output=CommandOutput(None),
                            )
                        )
                        # A failed worker is still a successful observation.
                        check.finish()
                        item["inspector"] = "tick"
                        item["inspector_result"] = observation
                        status = status or (1 if observation["failed"] else 0)
                    with registration_admission(workplace_root, [project_root]):
                        # The snapshot cannot authorize a later mutation after a
                        # concurrent stopping/enrollment change.
                        route_project(str(project_root), workplace_root, core)
                    # Dispatch can scan journals and run hooks. Journal completion
                    # owns its readiness checks; the native operation remains live.
                    check.current = "dispatch"
                    with observe_workplace_identity(check.dispatch_identity):
                        interrupted = None
                        try:
                            core.flush_pending_event_dispatches(project_root)
                        except PendingDispatchError as error:
                            # Keep the original page even if a later row aborted the
                            # pass. Never infer its identity by reopening the path.
                            check.dispatch = error.boundary.with_previous(
                                check.dispatch
                            )
                            interrupted = error.interrupted
                            if _observation is None:
                                item["dispatch_failures"] = error.failures
                            else:
                                item["dispatch_failure_count"] = len(error.failures)
                            status = status or 1
                        else:
                            _check_dispatch_recovery(
                                workplace_root, project_root, check
                            )
                        if interrupted is not None:
                            raise interrupted
                        check.finish(
                            "dispatch_pending" if check.dispatch is not None else None
                        )
                    if projection:
                        check.current = "projection"
                        stage_projection = refresh_stage_obligations(project_root, core)
                        item["projection"] = core.rel(stage_projection, project_root)
                        check.finish()
            except MaintenanceError as error:
                if error.code not in {
                    PROJECT_EVENT_MAINTENANCE_BUSY,
                    "storage_resume_required",
                }:
                    raise
                check.finish(error.code)
                item["storage_error"] = {"code": error.code, "retryable": True}
                status = status or 1
                scheduler_status = scheduler_status or 1
            results.append(item)
        # Refresh and merge only the routing delta under the short memory lock.
        # No interprocess/native/target gate is acquired while it is held.
        with registration_admission(workplace_root, project_roots):
            handles = [
                route_project(str(root), workplace_root, core) for root in project_roots
            ]
            with state_lock():
                state = load_state(workplace_root, prepare=True)
                for handle in handles:
                    remember_project(state, handle)
                save_state(workplace_root, state, core)
        payload = {
            "status": "ok" if status == 0 else "failed",
            "scheduler_status": "ok" if scheduler_status == 0 else "failed",
            "projects": results,
        }
        return payload, status


def command_rebuild_projections(args: argparse.Namespace, core: Any) -> int:
    """Rebuild the host projections for the selected projects."""
    project_roots = [
        resolve_project(value, core) for value in getattr(args, "project_root", [])
    ]
    outputs = [
        {
            "project_id": core.project_id(project_root),
            "projection": core.rel(
                rebuild_projection(project_root, core), project_root
            ),
            "stage_projection": core.rel(
                rebuild_stage_obligations(project_root, core), project_root
            ),
        }
        for project_root in project_roots
    ]
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(
            {"projections": outputs}, ensure_ascii=False, indent=2, sort_keys=True
        )
        if getattr(args, "json", False)
        else _canonical_dump_yaml({"projections": outputs})
    )
    return 0


def command_projection_doctor(args: argparse.Namespace, core: Any) -> int:
    """Check the recorded host projections for the selected projects."""
    project_roots = [
        resolve_project(value, core) for value in getattr(args, "project_root", [])
    ]
    checks: list[Any] = []
    for project_root in project_roots:
        payload = stage_obligations_payload(project_root)
        label = core.project_id(project_root)
        rows = (
            payload["obligations"]
            if isinstance(payload.get("obligations"), list)
            else []
        )
        failed_verification = next(
            (
                row
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get("verification"), dict)
                and str(row["verification"].get("result") or "") != "passed"
            ),
            None,
        )
        if failed_verification is not None:
            checks.append(
                core.check(
                    "FAIL",
                    f"{label} verification obligation is {failed_verification['verification'].get('result')}",
                )
            )
        elif payload["status"] == "current":
            checks.append(
                core.check("PASS", f"{label} stage obligations projection is current")
            )
        elif payload["status"] == "missing":
            checks.append(
                core.check(
                    "FAIL",
                    f"{label} stage obligations projection has missing required output",
                )
            )
        elif payload["status"] == "stale":
            checks.append(
                core.check("FAIL", f"{label} stage obligations projection is stale")
            )
        else:
            checks.append(
                core.check("FAIL", f"{label} stage obligations projection is invalid")
            )
    return core.print_checks(checks)
