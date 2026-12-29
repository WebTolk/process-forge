"""Verify the stored identity shared by Work imports and Director evidence."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from ..work.context import _strings, fingerprint, validate_execution_contract
from ..work.context_documents import ContextContractInputs
from ..work.resource_declarations import ResourceDeclarationPolicy
from ..work.start_intent import valid_identifier
from .contracts import JsonObject

_PIN_LISTS = ("active_specializations", "allowed_processes")
_DECLARATIONS = ResourceDeclarationPolicy(error=lambda: ValueError)


def _string_ids(value: object) -> bool:
    return type(value) is list and all(type(item) is str for item in value)


def _matches_pin(run_pin: JsonObject, capsule: JsonObject) -> bool:
    """Check the provenance copied at publication, without opening today's snapshot."""
    pin = capsule.get("process_execution")
    if not isinstance(pin, dict):
        return False
    for field in (
        "process_id",
        "process_version",
        "process_fingerprint",
        "snapshot_id",
        "snapshot_checksum",
    ):
        value = run_pin.get(field)
        if not isinstance(value, str) or not value or pin.get(field) != value:
            return False
    snapshot_id = pin["snapshot_id"]
    if capsule.get("context", {}).get("snapshot_id", snapshot_id) != snapshot_id:
        return False
    # The separate capsule writer also records the raw (unqualified) digest.
    checksum = pin["snapshot_checksum"]
    recorded = capsule["capsule"].get("snapshot_checksum", checksum)
    return recorded in (checksum, checksum.removeprefix("sha256:"))


def _matches_resources(run_pin: JsonObject, capsule: JsonObject) -> bool:
    """Compare frozen membership without resolving resources or granting access."""
    bindings = capsule.get("resource_bindings")
    if (
        not isinstance(bindings, dict)
        or type(bindings.get("schema_version")) is not int
        or bindings["schema_version"] != 1
    ):
        return False
    rows = bindings.get("resources")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return False

    selected = capsule["execution_contract"]["resources"]["selected_ids"]
    try:
        if (
            not rows
            and bindings.get("status") == "unavailable"
            and bindings.get("reason") == "resource_scope_invalid"
        ):
            # ResourceBindingBuilder can fail before the first row, including
            # when the published selection exceeds the material read budget.
            expected = set(_strings(selected))
        else:
            ids = [row.get("id") for row in rows]
            expected = set(_DECLARATIONS.identifiers(ids, "resource_binding_invalid"))
    except ValueError:
        return False

    # The contract binds the context list. Older pins may omit their list or
    # retain declaration order. Check length as well so duplicates cannot hide.
    selections = [
        pin["selected_resource_ids"]
        for pin in (run_pin, capsule["process_execution"])
        if "selected_resource_ids" in pin
    ]
    return all(
        _string_ids(items) and len(items) == len(expected) and set(items) == expected
        for items in (selected, *selections)
    )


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
    subject = capsule.get("assignment", {})
    if (
        assignment["run_id"] != run["id"]
        or pin["process_id"] != process
        or pin["assignment_capsule"] != context
        or checksum != pin["assignment_capsule_checksum"]
        or fingerprint({key: run_pin[key] for key in pin}) != fingerprint(pin)
        or run_pin["process_fingerprint"] != fingerprint(run_pin["definition"])
        or not isinstance(subject, dict)
        or subject.get("id", task) != task
        or subject.get("run_id", run["id"]) != run["id"]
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
        or not _matches_pin(run_pin, capsule)
        or capsule["scope"] != contract["scope"]
        or fingerprint(capsule["scope"]) != fingerprint(contract["scope"])
        or not _matches_intent(contract)
        or not _matches_resources(run_pin, capsule)
    ):
        return None
    return contract
