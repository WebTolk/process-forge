"""Closed Work metadata verified on both sides of the CJ1 storage boundary."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .compact_model import JsonValue
from .continuation_contract import ContinuationContractPolicy
from .mutation_model import EntityKey, MutationError

_Document = Mapping[str, JsonValue]
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_PROCESS = frozenset(
    (
        "process_id",
        "process_version",
        "process_fingerprint",
        "snapshot_id",
        "snapshot_checksum",
    )
)
_ASSIGNMENT = _PROCESS | {"stage", "stage_status", "capsule_checksum"}
_CONTINUATION = ContinuationContractPolicy(error=lambda: MutationError)


@dataclass(frozen=True, slots=True)
class ProcessPin:
    """Identify a process definition and its project snapshot."""

    process_id: str
    process_version: str
    process_fingerprint: str
    snapshot_id: str
    snapshot_checksum: str


@dataclass(frozen=True, slots=True)
class WorkLink:
    """Bind one exact assignment and capsule without conveying access."""

    project_id: str
    run_id: str
    assignment_id: str
    context_id: str
    capsule_checksum: str


@dataclass(frozen=True, slots=True)
class AssignmentPin:
    """Keep immutable provenance alongside the current stage."""

    process: ProcessPin
    work: WorkLink
    stage: str
    stage_status: str


Pin = ProcessPin | AssignmentPin | WorkLink


def _text(data: _Document, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise MutationError("work_pin_invalid")
    return value


def _checksum(data: _Document, name: str) -> str:
    value = _text(data, name)
    if not _DIGEST.fullmatch(value):
        raise MutationError("work_pin_invalid")
    return value


def _selector(data: _Document, name: str) -> str:
    from ..process_execution import SAFE_ID_RE

    value = _text(data, name)
    if not SAFE_ID_RE.fullmatch(value):
        raise MutationError("work_pin_invalid")
    return value


def _continuation(data: _Document, key: EntityKey, project: str) -> WorkLink:
    work = data.get("work")
    if (
        set(data) != {"id", "status", "schema_version", "work"}
        or data.get("schema_version") != 2
        or not isinstance(work, Mapping)
        or work.get("project_id") != project
    ):
        raise MutationError("continuation_binding_invalid")
    _CONTINUATION.validate_record({**data, "work": dict(work)}, key.entity_id)
    return WorkLink(
        project,
        _selector(work, "run_id"),
        _selector(work, "assignment_id"),
        _selector(work, "context_id"),
        _checksum(work, "capsule_checksum"),
    )


def parse_pin(data: _Document, key: EntityKey, project: str) -> Pin:
    """Validate the closed payload against its actual project and entity key."""
    if _selector(data, "id") != key.entity_id:
        raise MutationError("work_pin_invalid")
    _text(data, "status")
    if key.kind == "continuation":
        return _continuation(data, key, project)

    pin = data.get("pin")
    is_run = key.kind == "run"
    fields = {"id", "status", "process", "pin", "objective", "created_at", "updated_at"}
    if not is_run:
        fields.update(("run_id", "context_id", "session"))
        if "session" in data:
            session = data["session"]
            if (
                not isinstance(session, Mapping)
                or set(session) != {"status", "id"}
                or session["status"] != "bound"
            ):
                raise MutationError("work_pin_invalid")
            _text(session, "id")
    if (
        not set(data) <= fields
        or not isinstance(pin, Mapping)
        or set(pin) != (_PROCESS if is_run else _ASSIGNMENT)
        or data.get("process") != pin.get("process_id")
    ):
        raise MutationError("work_pin_invalid")
    process = ProcessPin(
        _text(pin, "process_id"),
        _text(pin, "process_version"),
        _checksum(pin, "process_fingerprint"),
        _text(pin, "snapshot_id"),
        _checksum(pin, "snapshot_checksum"),
    )
    if is_run:
        return process
    link = WorkLink(
        project,
        _selector(data, "run_id"),
        key.entity_id,
        _selector(data, "context_id"),
        _checksum(pin, "capsule_checksum"),
    )
    return AssignmentPin(process, link, _text(pin, "stage"), _text(pin, "stage_status"))


def check_replacement(previous: Pin, current: Pin | None) -> None:
    """Allow stage and status edits, never a new identity for an existing pin."""
    if isinstance(previous, AssignmentPin) and isinstance(current, AssignmentPin):
        if previous.process == current.process and previous.work == current.work:
            return
    elif previous == current:
        return
    raise MutationError("work_pin_conflict")
