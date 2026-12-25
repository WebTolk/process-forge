"""Check host-authorized v1 Workplace and project evidence during offline import."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from ..agents.director_leases import lease_key
from ..agents.presence_repository import PRESENCE_OWNER
from ..common.ids import safe_id
from ..history.store import History
from ..runtime.execution_admission import ExecutionAdmission
from ..runtime.state_contracts import Key, Source
from ..work import start_witness
from ..work.context import fingerprint, validate_execution_contract
from ..work.context_documents import ContextContractInputs
from ..work.permissions import permission_readiness
from ..work.start_intent import (
    MAX_START_BYTES,
    applied_path,
    intent_path,
    valid_identifier,
)
from .contracts import JsonObject, MaintenanceError, MigrationSafety
from .execution_migration import _digest, _hash
from .lease_archive import ClosedLease
from .workplace_inventory import CURRENT, Origin, isolated_bytes

if TYPE_CHECKING:
    from .workplace_import import ImportPlan


@dataclass(frozen=True)
class LeasePermit:
    """Confirm a particular lease scope, holder and immutable Work independently."""

    key: Key
    agent_id: str
    session_id: str
    capsule_checksum: str


@dataclass(frozen=True)
class WorkplacePermit:
    """Authenticated host input, never inferred from the documents being moved.

    The host authorizes all roots before access and keeps other writers
    stopped through return. For an in-place cutover, documents and workplace
    are the same root. Recheck the permit even on a committed retry.
    """

    safety: MigrationSafety
    documents: Path
    store_id: str
    backup: Path
    workplace: Path
    source: Source
    observed_at: int
    projects: tuple[tuple[str, Path], ...]
    leases: tuple[LeasePermit, ...] = ()
    workplace_sessions: frozenset[tuple[str, str]] = frozenset()
    closed_leases: tuple[ClosedLease, ...] = ()


def mapping(raw: bytes) -> JsonObject:
    """Read one unambiguous YAML mapping without aliases, merges or duplicate keys."""
    loader = yaml.SafeLoader(raw.decode("utf-8-sig"))
    try:
        root = loader.get_single_node()
        if not isinstance(root, yaml.MappingNode):
            raise ValueError("expected a mapping")
        pending: list[yaml.Node] = [root]
        seen: set[int] = set()
        while pending:
            node = pending.pop()
            if id(node) in seen:
                raise ValueError("unexpected alias")
            seen.add(id(node))
            if isinstance(node, yaml.MappingNode):
                names: set[str] = set()
                for key, value in node.value:
                    if (
                        key.tag != "tag:yaml.org,2002:str"
                        or key.value in names
                        or key.value == "<<"
                    ):
                        raise ValueError("ambiguous key")
                    names.add(key.value)
                    pending.extend((key, value))
            elif isinstance(node, yaml.SequenceNode):
                pending.extend(node.value)
        data = loader.construct_document(root)
        if not isinstance(data, dict):
            raise ValueError("expected a dictionary")
        return data
    finally:
        loader.dispose()


def _document(path: Path) -> tuple[JsonObject, str]:
    raw = isolated_bytes(path, 2 * 1024 * 1024)
    if raw is None:
        raise MaintenanceError("workplace_import_evidence_invalid")
    return mapping(raw), _digest(raw)


def _evidence_path(path: Path, plan: ImportPlan) -> str:
    """Keep rehearsal IDs stable. Pin the actual spelling for an in-place retry."""
    # A Windows Host stores its owner ID in normalized case. A fresh process
    # can recover the same authorized directory through that spelling.
    if plan.documents == plan.workplace:
        return str(path.resolve(strict=True))
    return str(path)


def _project(
    project_id: str, root: Path, plan: ImportPlan, archive: dict[str, str]
) -> tuple[str, ...]:
    flow = root / ".pf"
    manifest, declaration = _document(flow / "process-forge.yaml")
    local, binding = _document(flow / "process-forge.local.yaml")
    if (
        manifest["project"]["id"] != project_id
        or Path(local["workplace"]["manifest"]) != plan.documents / "workplace.yaml"
    ):
        raise MaintenanceError("workplace_import_project_mismatch")
    evidence: tuple[str, ...] = (
        project_id,
        _evidence_path(root, plan),
        declaration,
        binding,
    )
    if plan.source.owner == PRESENCE_OWNER:
        raw = isolated_bytes(flow / "runtime/current-session.json", 65536)
        reference = _digest(raw) if raw is not None else None
        if reference != archive.get((CURRENT / f"{project_id}.json").as_posix()):
            raise MaintenanceError("workplace_import_reference_mismatch")
        evidence += (reference or "",)
    return evidence


def _start_evidence(run_path: Path) -> tuple[str, ...]:
    """Guard all indirect start reads before the Work owner validates publication."""
    witnesses = run_path.parents[1] / start_witness.DIRECTORY
    paths = (
        intent_path(run_path),
        applied_path(run_path),
        *(witnesses / name for name in start_witness.FILENAMES),
    )
    values = []
    for path in paths:
        raw = isolated_bytes(path, MAX_START_BYTES)
        values.append(_digest(raw) if raw is not None else "")
    return tuple(values)


def _work(
    project: Path, binding: tuple[str, ...], rows: list[JsonObject]
) -> tuple[str, ...]:
    """Validate one frozen Work pin and every lease referring to it."""
    project_id, process, run_id, task, expected_checksum = binding
    if not valid_identifier(task) or not valid_identifier(run_id):
        raise MaintenanceError("workplace_import_lease_mismatch")
    flow = project / ".pf"
    assignment_path = flow / "assignments" / f"{task}.yaml"
    run_path = flow / "runs" / run_id / "run.yaml"
    context = f".pf/contexts/assignment-capsules/{task}.capsule.yaml"
    if any(row["access"]["capsule"] != context for row in rows):
        raise MaintenanceError("workplace_import_lease_mismatch")
    assignment, selected = _document(assignment_path)
    run, execution = _document(run_path)
    capsule, checksum = _document(project / context)
    pin = assignment["process_execution"]
    run_pin = run["process_execution"]
    identity = capsule["capsule"]
    if (
        assignment["id"] != task
        or assignment["run_id"] != run_id
        or assignment["process"] != process
        or pin["process_id"] != process
        or pin["assignment_capsule"] != context
        or checksum != pin["assignment_capsule_checksum"]
        or checksum != expected_checksum
        or any(run_pin[field] != value for field, value in pin.items())
        or run_pin["process_fingerprint"] != fingerprint(run_pin["definition"])
        or identity["assignment_id"] != task
        or identity["assignment_path"]
        != assignment_path.relative_to(project).as_posix()
        or identity["immutable"] is not True
        or identity["worker_may_rebuild_context"] is not False
    ):
        raise MaintenanceError("workplace_import_work_mismatch")
    start = _start_evidence(run_path)
    validation = validate_execution_contract(
        project,
        assignment_path,
        assignment,
        capsule,
        ContextContractInputs(),
        check_sources=False,
    )
    contract = capsule["execution_contract"]
    if (
        validation.get("status") != "valid"
        or validation.get("readiness") != {"status": "ready", "blockers": []}
        or contract["identity"]["kind"] != "work"
        or contract["identity"]["project_id"] != project_id
        or contract["process"]
        != {
            "id": process,
            "version": pin["process_version"],
            "fingerprint": pin["process_fingerprint"],
        }
        or contract["snapshot"]
        != {"id": pin["snapshot_id"], "checksum": pin["snapshot_checksum"]}
        or not capsule["process_execution"]
        or capsule["scope"] != contract["scope"]
    ):
        raise MaintenanceError("workplace_import_work_mismatch")
    scope = contract["scope"]
    if any(row["status"] == "active" for row in rows):
        if (
            assignment["status"] != "in_progress"
            or run["status"] != "in_progress"
            or not any(
                t["id"] == task and t["status"] == "in_progress" for t in run["tasks"]
            )
        ):
            raise MaintenanceError("workplace_import_work_inactive")
        mode = contract["assignment_intent"]["execution_mode"]
        if permission_readiness(scope, mode)["status"] != "ready":
            raise MaintenanceError("workplace_import_access_mismatch")
    actions = scope["allowed_actions"]
    fields = ("allowed_files", "allowed_read_files", "forbidden_files")
    expected_access = {"capsule": context, **{k: scope[k] for k in fields}}
    if (
        any(row["access"] != expected_access for row in rows)
        or (not scope["allowed_files"] and not scope["allowed_read_files"])
        or (scope["allowed_files"] and scope["ownership"]["writer"] is not True)
        or (scope["allowed_read_files"] and "read" not in actions)
        or (
            scope["allowed_files"]
            and "write_product" not in actions
            and (
                "write_artifact" not in actions
                or any(
                    not name.startswith(".pf/artifacts/")
                    for name in scope["allowed_files"]
                )
            )
        )
    ):
        raise MaintenanceError("workplace_import_access_mismatch")
    return (selected, execution, checksum, *start)


def _unbound(row: JsonObject) -> bool:
    """Require the explicit empty scope emitted by v1.4.0 agent-checkin."""
    fields = (
        "project_id",
        "project_root",
        "project_root_ref",
        "process_id",
        "run_id",
        "task_id",
    )
    return all(row.get(field) == "" for field in fields)


def _check_ins(
    root: Path, selected: dict[tuple[str, str], JsonObject]
) -> list[tuple[str, ...]]:
    """Verify all approved pairs in a single ordered pass over the frozen ledger."""
    if not selected:
        return []
    confirmed: set[tuple[str, str]] = set()
    for event in History(root, "workplace").entries("ledger"):
        action = event.get("event")
        if action not in ("agent.checked_in", "agent.checked_out"):
            continue
        key = (event.get("agent_id", ""), event.get("session_id", ""))
        row = selected.get(key)
        if row is None:
            continue
        if type(event.get("schema_version")) is not int or event["schema_version"] != 1:
            raise MaintenanceError("workplace_import_session_mismatch")
        if action == "agent.checked_in":
            if _unbound(event) and event.get("started_at") == row["started_at"]:
                confirmed.add(key)
            else:
                confirmed.discard(key)
        elif row["status"] != "checked_out":
            confirmed.discard(key)
    if confirmed != selected.keys():
        raise MaintenanceError("workplace_import_session_mismatch")
    return [(*key, selected[key]["started_at"]) for key in sorted(confirmed)]


def _presence_evidence(
    permit: WorkplacePermit,
    projects: dict[str, Path],
    rows: dict[str, JsonObject],
    plan: ImportPlan,
) -> list[tuple[str, ...]]:
    """Check every copy against the same grant, including shadowed v1 files."""
    if permit.leases:
        raise MaintenanceError("workplace_import_lease_mismatch")
    selected = {}
    for item in plan.manifest:
        agent, session = item.state.key.parts
        if (agent, session) in permit.workplace_sessions:
            selected[agent, session] = rows[item.name]
    if selected.keys() != permit.workplace_sessions:
        raise MaintenanceError("workplace_import_project_mismatch")
    for row in rows.values():
        current = selected.get((row["agent_id"], row["session_id"]))
        if current is not None:
            if not _unbound(row) or row["started_at"] != current["started_at"]:
                raise MaintenanceError("workplace_import_project_mismatch")
            continue
        root = projects.get(row["project_id"])
        if (
            root is None
            or ("project_root" in row and Path(row["project_root"]) != root)
            or ("project_root_ref" in row and row["project_root_ref"] != "project-root")
        ):
            raise MaintenanceError("workplace_import_project_mismatch")
    return _check_ins(permit.documents, selected)


def _lease_evidence(
    permit: WorkplacePermit,
    projects: dict[str, Path],
    rows: dict[str, JsonObject],
) -> list[tuple[str, ...]]:
    """Match the full set of leases to independently approved Work grants."""
    if permit.workplace_sessions:
        raise MaintenanceError("workplace_import_lease_mismatch")
    groups: dict[tuple[str, ...], list[JsonObject]] = {}
    order = []
    grants = {item.key: item for item in permit.leases}
    if len(grants) != len(permit.leases):
        raise MaintenanceError("workplace_import_lease_mismatch")
    for row in rows.values():
        scope = row["scope"]
        key = lease_key(
            scope["project_id"],
            scope["process_id"],
            scope["run_id"],
            scope["task_id"],
            row["id"],
        )
        grant = grants.pop(key, None)
        if (
            grant is None
            or grant.agent_id != row["agent_id"]
            or grant.session_id != row["session_id"]
            or len(scope) != 4
        ):
            raise MaintenanceError("workplace_import_lease_mismatch")
        binding = (*key.parts[:4], grant.capsule_checksum)
        groups.setdefault(binding, []).append(row)
        order.append(binding)
    if grants:
        raise MaintenanceError("workplace_import_lease_mismatch")
    # One admission only. Preserve v1 evidence order even for interleaved pins.
    verified = {
        binding: _work(projects[binding[0]], binding, leases)
        for binding, leases in groups.items()
    }
    return [verified[binding] for binding in order]


def admitted_generation(
    permit: WorkplacePermit,
    plan: ImportPlan,
    origin: Origin,
    rows: dict[str, JsonObject],
) -> str:
    """Bind the host's approval and every project witness to plan, apply and retry."""
    if (
        permit.documents != plan.documents
        or permit.store_id != origin.store_id
        or permit.backup != plan.backup
        or permit.workplace != plan.workplace
        or permit.source != plan.source
        or not isinstance(permit.workplace_sessions, frozenset)
        or type(permit.observed_at) is not int
        or permit.observed_at != plan.observed_at
        or not ExecutionAdmission.held(None, plan.documents)
        or not ExecutionAdmission.held(None, plan.workplace)
    ):
        raise MaintenanceError("workplace_import_not_admitted")
    try:
        if (
            not isinstance(permit.closed_leases, tuple)
            or len(permit.closed_leases) != len(plan.lease_history)
            or set(permit.closed_leases) != {item.proof for item in plan.lease_history}
        ):
            raise MaintenanceError("workplace_import_archive_mismatch")
        # Validate the entire published routing set before touching any project.
        projects = dict(permit.projects)
        if (
            len(projects) != len(permit.projects)
            or len(projects) != len(origin.routes)
            or {(root, key) for key, root in projects.items()} != set(origin.routes)
            or any(
                safe_id(key, "project") != key
                or not root.is_absolute()
                or ".." in root.parts
                or root in (plan.documents, plan.backup, plan.workplace)
                for key, root in projects.items()
            )
        ):
            raise MaintenanceError("workplace_import_project_mismatch")
        archive = dict(plan.archive)
        bindings = [
            _project(key, root, plan, archive) for key, root in sorted(projects.items())
        ]
        evidence = (
            _presence_evidence(permit, projects, rows, plan)
            if permit.source.owner == PRESENCE_OWNER
            else _lease_evidence(permit, projects, rows)
        )
        return _hash(
            [
                permit.safety.generation,
                permit.safety.evidence,
                origin.store_id,
                _evidence_path(plan.documents, plan),
                _evidence_path(plan.backup, plan),
                _evidence_path(plan.workplace, plan),
                bindings,
                evidence,
            ]
        )
    except MaintenanceError:
        raise
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        OverflowError,
        RecursionError,
        yaml.YAMLError,
    ) as error:
        raise MaintenanceError("workplace_import_evidence_invalid") from error
