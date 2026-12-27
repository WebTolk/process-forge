"""Project source versions from a verified Work capsule without reading files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .context import SOURCE_LIMITS, ContextContractError, portable_path
from .context_documents import ContextContractInputs
from .import_artifacts import ArtifactRef
from .mutation_model import MutationError

_INVALID = "work_import_artifact_invalid"
_READ_FAILURES = (
    "path_scope_escape",
    "required_source_missing",
    "required_source_unavailable",
    "required_source_changed",
    "required_source_budget_exceeded",
)


@dataclass(slots=True)
class _Source:
    """Keep distinct declarations for one path until its capture is checked."""

    required: bool = False
    checksums: set[str] = field(default_factory=set)


def _path(value: object) -> str:
    try:
        path = portable_path(value)
    except ContextContractError as exc:
        raise MutationError(_INVALID) from exc
    if type(value) is not str or "\\" in value or not path.strip():
        raise MutationError(_INVALID)
    # Keep the intent key intact for ordering and lifecycle checks. An
    # available capture applies portable_path once more inside context._source.
    return value


def _declarations(intent: object) -> dict[str, _Source]:
    """Merge immutable declarations as in context._capture_sources."""
    if type(intent) is not dict:
        raise MutationError(_INVALID)
    required_paths = intent.get("required_sources")
    artifacts = intent.get("context_artifacts")
    if type(required_paths) is not list or type(artifacts) is not list:
        raise MutationError(_INVALID)
    sources = {_path(path): _Source(required=True) for path in required_paths}
    for item in artifacts:
        if type(item) is not dict:
            raise MutationError(_INVALID)
        mutable = item.get("mutable_by_worker", False)
        required = item.get("required", True)
        if type(mutable) is not bool or type(required) is not bool:
            raise MutationError(_INVALID)
        path = _path(item.get("path"))
        if mutable:
            continue
        source = sources.setdefault(path, _Source())
        source.required = source.required or required
        if "checksum" in item:
            checksum = item["checksum"]
            if type(checksum) is not str or not checksum:
                raise MutationError(_INVALID)
            source.checksums.add(checksum)
    return sources


def _lifecycle_paths(contract: dict[str, Any]) -> set[str]:
    """Use only the lexical paths of the two documents excluded by capture."""
    inputs = ContextContractInputs()
    root = Path()
    paths = {inputs.project_context_snapshot_paths(root)[0].as_posix()}
    identity = contract.get("identity", {})
    if type(identity) is not dict:
        raise MutationError(_INVALID)
    if "assignment_id" in identity:
        try:
            assignment = inputs.assignment_path(root, identity["assignment_id"])
        except ValueError as exc:
            raise MutationError(_INVALID) from exc
        paths.add(assignment.as_posix())
    return paths


def _pin(
    slot: str, path: str, source: _Source, record: object, lifecycle: set[str]
) -> ArtifactRef:
    if type(record) is not dict or record.get("required") is not source.required:
        raise MutationError(_INVALID)

    # Capture resolves conflicts before lifecycle exclusions and any file reads.
    blocked = None
    if len(source.checksums) > 1:
        blocked = "required_source_conflict"
    elif path in lifecycle:
        blocked = "mutable_lifecycle_source"

    if record.get("status") == "unavailable":
        reason = record.get("reason")
        allowed = (blocked,) if blocked else _READ_FAILURES
        if (
            source.required
            or record.get("path") != path
            or "checksum" in record
            or "size" in record
            or reason not in allowed
        ):
            raise MutationError(_INVALID)
        return ArtifactRef(slot, path, version="unavailable", reason=reason)

    captured = portable_path(path)
    size = record.get("size")
    checksum = record.get("checksum")
    if (
        blocked
        or record.get("status") != "available"
        or record.get("path") != captured
        or "reason" in record
        or type(size) is not int
        or not 0 <= size <= SOURCE_LIMITS["file_bytes"]
        or type(checksum) is not str
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", checksum)
        or (source.checksums and checksum not in source.checksums)
    ):
        raise MutationError(_INVALID)
    return ArtifactRef(slot, captured, version="pinned", checksum=checksum, size=size)


def artifact_pins(contract: dict[str, Any]) -> tuple[ArtifactRef, ...]:
    """Check capture order and provenance after work_evidence.frozen_contract."""
    if type(contract) is not dict:
        raise MutationError(_INVALID)
    records = contract.get("required_sources")
    if type(records) is not list or len(records) > SOURCE_LIMITS["files"]:
        raise MutationError(_INVALID)
    sources = _declarations(contract.get("assignment_intent"))
    if len(records) != len(sources):
        raise MutationError(_INVALID)
    if not sources:
        return ()

    lifecycle = _lifecycle_paths(contract)
    pins = []
    total = 0
    for index, path in enumerate(sorted(sources)):
        slot = f"/execution_contract/required_sources/{index}"
        pin = _pin(slot, path, sources[path], records[index], lifecycle)
        total += pin.size or 0
        if total > SOURCE_LIMITS["total_bytes"]:
            raise MutationError(_INVALID)
        pins.append(pin)
    return tuple(pins)
