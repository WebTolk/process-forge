"""Project historical Work references without resolving their targets."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from ..evidence.readiness import evidence_contract
from .context_documents import ContextContractInputs
from .handoff_contract import is_portable_artifact_path
from .import_artifacts import ArtifactRef
from .mutation_model import MutationError, text

_NumberText = dict[tuple[str, ...], str]
_INVALID = "work_import_artifact_invalid"
_INPUT_EVIDENCE = evidence_contract("input")


def _record(value: object) -> dict[str, Any]:
    if type(value) is not dict:
        raise MutationError(_INVALID)
    return value


def _nonblank(value: object) -> str:
    try:
        result = text(value)
    except MutationError as exc:
        raise MutationError(_INVALID) from exc
    if not result.strip():
        raise MutationError(_INVALID)
    return result


def _spelling(value: object, slot: str, numbers: _NumberText | None) -> object:
    # Plain YAML names like 42 and 052 can both decode to the integer 42.
    # Only use the spelling at this exact position in the frozen document.
    if type(value) in (int, float) and numbers is not None:
        return numbers.get(tuple(slot[1:].split("/")), value)
    return value


def _path(
    value: object, slot: str, numbers: _NumberText | None, *, declared: bool = False
) -> str:
    value = _spelling(value, slot, numbers)
    if type(value) is not str:
        raise MutationError(_INVALID)
    # Work trims declarations. Check the normalized components while keeping
    # the original text. PurePosixPath removes "." but leaves ".." visible.
    path = (value.strip() if declared else value).replace("\\", "/")
    if path.endswith(("/", "/.")) or not is_portable_artifact_path(
        PurePosixPath(path).as_posix()
    ):
        raise MutationError(_INVALID)
    return value


def _sha256(value: object) -> str:
    if type(value) is not str or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise MutationError(_INVALID)
    return value


def _items(
    data: dict[str, Any], field: str, parent: str = ""
) -> Iterator[tuple[str, Any]]:
    values = data.get(field, [])
    if type(values) is not list:
        raise MutationError(_INVALID)
    for index, value in enumerate(values):
        yield f"{parent}/{field}/{index}", value


def _output_path(value: object, slot: str, numbers: _NumberText | None) -> str | None:
    # A waived output can have an ID but no file. Never infer a default.
    if type(value) is str and not value.strip():
        return None
    return _path(value, slot, numbers, declared=True)


def _paths(
    data: dict[str, Any],
    field: str,
    parent: str = "",
    numbers: _NumberText | None = None,
) -> Iterator[ArtifactRef]:
    for slot, value in _items(data, field, parent):
        yield ArtifactRef(slot, _path(value, slot, numbers))


def _context_artifact(
    slot: str, value: object, numbers: _NumberText | None
) -> ArtifactRef:
    if type(value) is not dict:
        return ArtifactRef(slot, _path(value, slot, numbers, declared=True))
    path = _path(value.get("path"), f"{slot}/path", numbers, declared=True)
    if value.get("checksum") in (None, ""):
        return ArtifactRef(slot, path)
    checksum = _spelling(value["checksum"], f"{slot}/checksum", numbers)
    return ArtifactRef(slot, path, version="declared", checksum=_nonblank(checksum))


def _required_outputs(
    data: dict[str, Any], numbers: _NumberText | None
) -> Iterator[ArtifactRef]:
    inputs = ContextContractInputs()
    for slot, raw in _items(data, "required_outputs"):
        value = _spelling(raw, slot, numbers)
        if type(value) is dict:
            # Only the selected ID participates. Preserve unrelated metadata
            # and never modify the original assignment during normalization.
            key = "id"
            identifier = _spelling(value.get(key), f"{slot}/{key}", numbers)
            if not identifier and "name" in value:
                key = "name"
                identifier = _spelling(value[key], f"{slot}/{key}", numbers)
            if identifier is not None and type(identifier) is not str:
                raise MutationError(_INVALID)
            if key in value:
                value = {**value, key: identifier}
        elif type(value) is not str:
            raise MutationError(_INVALID)

        outputs = inputs.normalize_required_outputs([value])
        if outputs:
            output = outputs[0]
            path = _output_path(output.get("path", ""), f"{slot}/path", numbers)
            yield ArtifactRef(slot, path, _nonblank(output["id"]))
        elif type(value) is dict and "path" in value:
            # Older output objects can identify just a file.
            path = _path(value["path"], f"{slot}/path", numbers, declared=True)
            yield ArtifactRef(slot, path)
        else:
            raise MutationError(_INVALID)


def _evidence_ids(
    item: dict[str, Any], slot: str, numbers: _NumberText | None
) -> list[tuple[str, str]]:
    if "kind" not in item:
        value = item.get("artifact_id")
        if value is None or value == "":
            return []
        identifier = _spelling(value, f"{slot}/artifact_id", numbers)
        return [("artifact_id", _nonblank(identifier))]
    if _nonblank(item["kind"]) not in _INPUT_EVIDENCE["kinds"]:
        return []

    # Collection and readiness compare the text of truthy scalar IDs. YAML
    # can read a numeric spelling as a number even if the writer saw a string.
    identifiers = []
    for key in _INPUT_EVIDENCE["id_keys"]:
        value = item.get(key)
        if value is None:
            continue
        if type(value) not in (str, int, float, bool):
            raise MutationError(_INVALID)
        if value:
            identifiers.append((key, _nonblank(str(value))))
    return identifiers


def _evidence_path(
    item: dict[str, Any], slot: str, numbers: _NumberText | None
) -> str | None:
    raw = item.get("path")
    if raw is None or raw is False or (type(raw) is str and not raw.strip()):
        return None

    # Validation skips numeric zero, leaving even a submitted digest intact.
    # A real file named "0" also parses as zero, but the writer records that
    # its extension was unsupported. Only consult this marker for zero.
    if type(raw) in (int, float) and not raw:
        review = item.get("authoring_review")
        if (
            type(review) is not dict
            or review.get("producer") != "pf.artifact-authoring"
            or review.get("status") != "skipped"
            or review.get("coverage") != "not_inspected"
            or review.get("reason") != "unsupported_format"
        ):
            return None
    return _path(raw, f"{slot}/path", numbers)


def _evidence(
    stage: dict[str, Any], parent: str, numbers: _NumberText | None
) -> Iterator[ArtifactRef]:
    for slot, value in _items(stage, "evidence", parent):
        item = _record(value)
        identifiers = _evidence_ids(item, slot, numbers)
        primary = identifiers[0][1] if identifiers else None
        path = _evidence_path(item, slot, numbers)
        if path is not None and "sha256" in item:
            yield ArtifactRef(
                slot,
                path,
                primary,
                version="evidence",
                checksum=_sha256(item["sha256"]),
            )
        elif path is not None or primary is not None:
            yield ArtifactRef(slot, path, primary)
        for key, alias in identifiers[1:]:
            yield ArtifactRef(f"{slot}/{key}", None, alias)


def _assignment(
    data: dict[str, Any], numbers: _NumberText | None
) -> Iterator[ArtifactRef]:
    for field in ("required_sources", "input_artifacts"):
        for slot, value in _items(data, field):
            yield ArtifactRef(slot, _path(value, slot, numbers, declared=True))
    for slot, value in _items(data, "context_artifacts"):
        yield _context_artifact(slot, value, numbers)
    for slot, value in _items(data, "required_artifacts"):
        yield ArtifactRef(slot, None, _nonblank(_spelling(value, slot, numbers)))
    yield from _paths(data, "expected_artifacts", numbers=numbers)
    yield from _required_outputs(data, numbers)

    report = _record(data.get("expected_report", {}))
    report_slot = "/expected_report/artifact"
    report_path = _output_path(report.get("artifact", ""), report_slot, numbers)
    if report_path is not None:
        yield ArtifactRef(report_slot, report_path)
    requirements = _record(data.get("coordination_requirements", {}))
    if "scope_handoff" in requirements:
        handoff = _record(requirements["scope_handoff"])
        slot = "/coordination_requirements/scope_handoff"
        yield ArtifactRef(
            slot,
            _path(handoff.get("path"), f"{slot}/path", numbers),
            version="handoff",
            checksum=_sha256(handoff.get("checksum")),
        )

    for slot, iteration in _items(data, "iterations"):
        yield from _paths(_record(iteration), "artifacts", slot, numbers)
    for slot, stage in _items(data, "stage_history"):
        yield from _evidence(_record(stage), slot, numbers)
    yield from _evidence(
        _record(data.get("stage_execution", {})), "/stage_execution", numbers
    )
    yield from _paths(_record(data.get("result", {})), "artifacts", "/result", numbers)


def artifact_references(
    kind: str, data: dict[str, Any], *, number_text: _NumberText | None = None
) -> tuple[ArtifactRef, ...]:
    """Keep ordered occurrences from a Run, assignment or validated handoff pair."""
    _record(data)
    if kind == "run":
        return tuple(_paths(data, "final_artifacts", numbers=number_text))
    if kind == "assignment":
        return tuple(_assignment(data, number_text))
    if kind == "handoff":
        handoff = _record(data.get("handoff", {}))
        package = _record(data.get("return_package", {}))
        return (
            *_paths(handoff, "input_artifacts", "/handoff"),
            *_paths(handoff, "expected_results", "/handoff"),
            *_paths(package, "artifacts", "/return_package"),
        )
    raise MutationError(_INVALID)
