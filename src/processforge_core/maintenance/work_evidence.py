"""Verify the stored identity shared by Work imports and Director evidence."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from ..work.context import fingerprint, validate_execution_contract
from ..work.context_documents import ContextContractInputs
from ..work.start_intent import valid_identifier
from .contracts import JsonObject

_PIN_LISTS = ("active_specializations", "selected_resource_ids", "allowed_processes")


def _string_ids(value: object) -> bool:
    return type(value) is list and all(type(item) is str for item in value)


def _matches_intent(contract: JsonObject) -> bool:
    """Compare the typed declarations against the already verified intent."""
    intent = contract["assignment_intent"]
    # As in assignment_intent, only the signed overlap diagnostic is advisory.
    scope = deepcopy(contract["scope"])
    scope["non_overlap"].pop("overlap_check", None)
    return fingerprint(scope) == fingerprint(intent["scope"]) and all(
        fingerprint(contract[field]) == fingerprint(intent[field])
        for field in ("outputs", "workspace_access")
    )


def frozen_contract(
    project: Path,
    project_id: str,
    run: JsonObject,
    assignment: JsonObject,
    capsule: JsonObject,
    checksum: str,
) -> JsonObject | None:
    """Check pins and original documents, without claiming readiness or access.

    Callers establish path isolation and freeze the files before this check.
    The original Work owner still verifies mutable resources on actual use.
    """
    task = assignment["id"]
    if not valid_identifier(task) or not valid_identifier(run["id"]):
        return None
    process = assignment["process"]
    assignment_path = project / ".pf/assignments" / f"{task}.yaml"
    context = f".pf/contexts/assignment-capsules/{task}.capsule.yaml"
    pin = assignment["process_execution"]
    run_pin = run["process_execution"]
    identity = capsule["capsule"]
    if (
        assignment["run_id"] != run["id"]
        or pin["process_id"] != process
        or pin["assignment_capsule"] != context
        or checksum != pin["assignment_capsule_checksum"]
        or fingerprint({key: run_pin[key] for key in pin}) != fingerprint(pin)
        or run_pin["process_fingerprint"] != fingerprint(run_pin["definition"])
        or identity["assignment_id"] != task
        or identity["assignment_path"]
        != assignment_path.relative_to(project).as_posix()
        or identity["immutable"] is not True
        or identity["worker_may_rebuild_context"] is not False
    ):
        return None
    # The assignment may omit optional Run fields. Even matching lists must
    # contain strings, including when a list is only present on the Run.
    for field in _PIN_LISTS:
        if field in run_pin and not _string_ids(run_pin[field]):
            return None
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
        or fingerprint(capsule["scope"]) != fingerprint(contract["scope"])
        or not _matches_intent(contract)
        or not _string_ids(contract["resources"]["selected_ids"])
    ):
        return None
    return contract
