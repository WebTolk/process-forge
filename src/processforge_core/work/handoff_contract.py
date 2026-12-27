"""Validate a stored v1 handoff and its return package without resolving links."""

from __future__ import annotations

import re
from typing import Any

from .mutation_model import MutationError
from .start_intent import valid_identifier

_INVALID = "work_import_handoff_invalid"
_STATUSES = (
    "waiting_for_agent",
    "ready",
    "accepted",
    "in_progress",
    "returned",
    "finalized",
    "needs_operator",
    "cancelled",
)
_INVALID_PATH_CHAR = re.compile(r'[\\:*?"<>|\x00-\x1f\x7f\ud800-\udfff]')
_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
}


def _document(value: object) -> dict[str, Any]:
    if (
        type(value) is not dict
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
    ):
        raise MutationError(_INVALID)
    return value


def _nonblank(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def is_portable_artifact_path(value: object) -> bool:
    """Check a canonical relative artifact name without resolving it."""
    if type(value) is not str or _INVALID_PATH_CHAR.search(value):
        return False
    # Inspect the original components before a path parser can collapse them.
    for part in value.split("/"):
        if (
            part in ("", ".", "..")
            or part != part.strip()
            or part.endswith(".")
            or part.partition(".")[0].rstrip(" ").upper() in _DEVICES
        ):
            return False
    return True


def _artifacts(value: object) -> bool:
    return type(value) is list and all(
        is_portable_artifact_path(item) for item in value
    )


def _check_references(handoff: dict[str, Any]) -> None:
    source = handoff.get("from")
    recipient = handoff.get("to")
    destination = handoff.get("return_to")
    if (
        type(source) is not dict
        or not valid_identifier(source.get("run_id"))
        or not _nonblank(source.get("process"))
        or type(recipient) is not dict
        or not _nonblank(recipient.get("process"))
        or type(destination) is not dict
        or ("route_id" in handoff and not _nonblank(handoff["route_id"]))
    ):
        raise MutationError(_INVALID)

    # A route can supply its own return declaration instead of the source Run.
    if "run_id" in destination and not valid_identifier(destination["run_id"]):
        raise MutationError(_INVALID)
    for name in ("process", "to_process"):
        if name in destination and not _nonblank(destination[name]):
            raise MutationError(_INVALID)

    if "target" in handoff:
        target = handoff["target"]
        if (
            type(target) is not dict
            or not valid_identifier(target.get("run_id"))
            or ("process" in target and target["process"] != recipient["process"])
        ):
            raise MutationError(_INVALID)


def _check_return(handoff: dict[str, Any], package: dict[str, Any]) -> None:
    if package.get("status") == "pending":
        if (
            package.get("artifacts") != []
            or "returned_at" in package
            or "returned_at" in handoff
            or "return_artifacts" in handoff
            or handoff["status"] == "returned"
        ):
            raise MutationError(_INVALID)
        return

    # Accept, start and finalize can change status after a recorded return.
    when = handoff.get("returned_at")
    artifacts = handoff.get("return_artifacts")
    if (
        package.get("status") != "returned"
        or not _nonblank(when)
        or when != package.get("returned_at")
        or not _artifacts(artifacts)
        or artifacts != package.get("artifacts")
    ):
        raise MutationError(_INVALID)


def validate_handoff(handoff_id: str, data: dict[str, Any]) -> None:
    """Check the exact pair while preserving all fields and list occurrences."""
    if (
        not valid_identifier(handoff_id)
        or type(data) is not dict
        or data.keys() != {"handoff", "return_package"}
    ):
        raise MutationError(_INVALID)
    handoff = _document(data["handoff"])
    package = _document(data["return_package"])
    if (
        handoff.get("id") != handoff_id
        or package.get("handoff_id") != handoff_id
        or handoff.get("status") not in _STATUSES
        or not _artifacts(handoff.get("input_artifacts"))
        or not _artifacts(handoff.get("expected_results"))
    ):
        raise MutationError(_INVALID)
    _check_references(handoff)
    _check_return(handoff, package)
