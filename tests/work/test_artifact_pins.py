"""Verify the offline projection of immutable Work source records."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.work import context
from processforge_core.work.artifact_pins import artifact_pins
from processforge_core.work.context_documents import ContextContractInputs
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.mutation_model import MutationError

_A = "sha256:" + "a" * 64
_B = "sha256:" + "b" * 64
_SLOT = "/execution_contract/required_sources/"
_LIMITS = context.SOURCE_LIMITS


def _contract(*paths: str) -> dict[str, Any]:
    return {
        "identity": {"assignment_id": "task"},
        "assignment_intent": {"required_sources": list(paths), "context_artifacts": []},
        "source_limits": dict(_LIMITS),
        "required_sources": [
            {
                "path": path,
                "required": True,
                "status": "available",
                "size": 0,
                "checksum": _A,
            }
            for path in paths
        ],
    }


def _optional(reason: str, path: str = "a") -> dict[str, Any]:
    contract = _contract()
    contract["assignment_intent"]["context_artifacts"] = [
        {"path": path, "required": False}
    ]
    contract["required_sources"] = [
        {"path": path, "required": False, "status": "unavailable", "reason": reason}
    ]
    return contract


def _reject(contract: Any) -> None:
    with pytest.raises(MutationError) as error:
        artifact_pins(contract)
    assert error.value.code == "work_import_artifact_invalid"


def test_independent_versions_without_file_access(tmp_path: Path) -> None:
    """Use the writer's normalization, ordering, conflict and change detection."""
    inputs = ContextContractInputs()
    task = inputs.assignment_path(tmp_path, "task")
    metadata = {
        "id": "task",
        "input_artifacts": ["input"],
        "context_artifacts": [
            {"path": "input", "mutable_by_worker": True, "checksum": _A},
            {"path": "scratch", "mutable_by_worker": True},
            {"path": "conflict", "required": False, "checksum": _A},
            {"path": "conflict", "required": False, "checksum": _B},
            {"path": "changed", "required": False, "checksum": _A},
        ],
    }
    intent = context.assignment_intent(tmp_path, task, metadata, inputs)
    (tmp_path / "changed").write_bytes(b"changed")
    for body in (b"old", b"new"):
        source = tmp_path / "input"
        source.write_bytes(body)
        records, blockers = context._capture_sources(tmp_path, task, intent, inputs)
        assert not blockers
        source.unlink()
        records[2]["extra"] = {"path": "unrelated", "checksum": _B}
        contract = _contract()
        contract.update(assignment_intent=intent, required_sources=records)
        before = deepcopy(contract)
        with (
            patch.object(Path, "open", side_effect=AssertionError),
            patch.object(Path, "stat", side_effect=AssertionError),
        ):
            pins = artifact_pins(contract)
        assert contract == before
        assert pins == (
            ArtifactRef(
                _SLOT + "0",
                "changed",
                version="unavailable",
                reason="required_source_changed",
            ),
            ArtifactRef(
                _SLOT + "1",
                "conflict",
                version="unavailable",
                reason="required_source_conflict",
            ),
            ArtifactRef(
                _SLOT + "2",
                "input",
                version="pinned",
                checksum="sha256:" + hashlib.sha256(body).hexdigest(),
                size=len(body),
            ),
        )


def test_mutable_alone_creates_no_pin() -> None:
    """A mutable path cannot justify an extra record in an empty capture."""
    contract = _contract()
    assert artifact_pins(contract) == ()
    contract["assignment_intent"]["context_artifacts"] = [
        {"path": "a", "mutable_by_worker": True}
    ]
    assert artifact_pins(contract) == ()
    contract["required_sources"] = _contract("a")["required_sources"]
    _reject(contract)


@pytest.mark.parametrize("required", [True, False])
def test_duplicate_declarations_keep_checksum_and_strongest_requirement(
    required: bool,
) -> None:
    """A final optional declaration cannot erase either earlier constraint."""
    contract = _contract("a")
    contract["assignment_intent"] = {
        "required_sources": [],
        "context_artifacts": [
            {"path": "a", "required": False, "checksum": _A},
            {"path": "a", "required": required},
            {"path": "a", "required": False},
        ],
    }
    record = contract["required_sources"][0]
    record["required"] = required
    assert artifact_pins(contract) == (
        ArtifactRef(_SLOT + "0", "a", version="pinned", checksum=_A, size=0),
    )
    record["required"] = not required
    _reject(contract)
    record.update(required=required, checksum=_B)
    _reject(contract)


def test_conflict_precedes_observation_and_cannot_hide_a_required_input() -> None:
    """Even a matching digest cannot resolve conflicting declarations."""
    contract = _optional("required_source_changed")
    intent = contract["assignment_intent"]
    intent["context_artifacts"] = [
        {"path": "a", "required": False, "checksum": digest} for digest in (_A, _B)
    ]
    _reject(contract)
    record = contract["required_sources"][0]
    record["reason"] = "required_source_conflict"
    assert artifact_pins(contract)[0].reason == "required_source_conflict"
    available = _contract("a")["required_sources"][0]
    available["required"] = False
    _reject({**contract, "required_sources": [available]})
    intent["required_sources"] = ["a"]
    _reject(contract)
    record["required"] = True
    _reject(contract)
    contract["required_sources"] = _contract("a")["required_sources"]
    _reject(contract)


@pytest.mark.parametrize(
    "reason",
    [
        "required_source_missing",
        "required_source_changed",
        "required_source_unavailable",
        "required_source_budget_exceeded",
        "path_scope_escape",
    ],
)
def test_optional_read_failure_does_not_assert_a_version(reason: str) -> None:
    """The same failure would block a separately required input."""
    contract = _optional(reason)
    assert artifact_pins(contract) == (
        ArtifactRef(_SLOT + "0", "a", version="unavailable", reason=reason),
    )
    contract["assignment_intent"]["required_sources"] = ["a"]
    contract["required_sources"][0]["required"] = True
    _reject(contract)


@pytest.mark.parametrize(
    "path", [".pf/contexts/project-context.snapshot.yaml", ".pf/assignments/task.yaml"]
)
def test_lifecycle_documents_cannot_be_pinned(path: str) -> None:
    """The writer detects its own lifecycle paths before consulting the disk."""
    _reject(_contract(path))
    contract = _optional("mutable_lifecycle_source", path)
    assert artifact_pins(contract)[0].reason == "mutable_lifecycle_source"
    contract["required_sources"][0]["reason"] = "required_source_missing"
    _reject(contract)


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": ""},
        {"reason": None},
        {"reason": ["required_source_missing"]},
        {"reason": "unknown"},
        {"reason": "required_source_conflict"},
        {"reason": "mutable_lifecycle_source"},
        {"checksum": _A},
        {"size": 0},
        {"required": 0},
        {"status": "missing"},
    ],
)
def test_invalid_unavailable_record(changes: dict[str, Any]) -> None:
    """Require the precise cause and reject even a partial version claim."""
    contract = _optional("required_source_missing")
    contract["required_sources"][0].update(changes)
    _reject(contract)


@pytest.mark.parametrize(
    "changes",
    [
        {"size": -1},
        {"size": True},
        {"size": 1.0},
        {"size": _LIMITS["file_bytes"] + 1},
        {"required": 1},
        {"required": False},
        {"status": "pinned"},
        {"reason": "required_source_changed"},
        {"checksum": None},
        {"checksum": "a" * 64},
        {"checksum": "sha256:" + "A" * 64},
        {"checksum": _A[:-1]},
        {"checksum": _A + "\n"},
    ],
)
def test_invalid_pin(changes: dict[str, Any]) -> None:
    """Require an exact flag, a bounded integer and a qualified digest."""
    contract = _contract("a")
    contract["required_sources"][0].update(changes)
    _reject(contract)


@pytest.mark.parametrize("field", ["path", "size", "checksum", "required", "status"])
def test_missing_capture_field(field: str) -> None:
    """Capture writes every field, including the flag for mandatory paths."""
    contract = _contract("a")
    del contract["required_sources"][0][field]
    _reject(contract)


@pytest.mark.parametrize("paths", [("a",), ("b", "a"), ("a", "a"), ("a", "b", "c")])
def test_records_must_match_every_declaration_in_order(paths: tuple[str, ...]) -> None:
    """Reject missing, reordered, duplicated and unexpected slots."""
    contract = _contract("a", "b")
    contract["required_sources"] = _contract(*paths)["required_sources"]
    _reject(contract)


@pytest.mark.parametrize(
    "item",
    [
        "a",
        {},
        {"path": "../a"},
        {"path": "a", "checksum": 1},
        {"path": "a", "required": 1},
        {"path": "a", "mutable_by_worker": "false"},
    ],
)
def test_malformed_context_declaration(item: object) -> None:
    """Another declaration of the same path cannot mask an invalid field."""
    contract = _contract("a")
    contract["assignment_intent"]["context_artifacts"] = [item]
    _reject(contract)


def test_invalid_source_containers_and_paths() -> None:
    """Translate malformed records and path errors to the import refusal."""
    invalid: tuple[object, ...] = (None, {}, [], "a")
    for value in invalid:
        _reject(value)
    for field in ("required_sources", "assignment_intent"):
        _reject({**_contract(), field: None})
    for field in ("required_sources", "context_artifacts"):
        contract = _contract()
        contract["assignment_intent"][field] = {}
        _reject(contract)
    _reject({**_contract("a"), "required_sources": [None]})
    for path in ("", " ", "../a", "a\x00b", "C:/a", "/a", "./a", "a/*", r"a\b"):
        _reject(_contract(path))


def test_file_count_and_total_bytes_at_and_beyond_current_limits() -> None:
    """Use the current budgets even if the contract advertises higher limits."""
    paths = [f"file-{i:03}" for i in range(_LIMITS["files"])]
    contract = _contract(*paths)
    contract["assignment_intent"]["context_artifacts"] = [
        {"path": paths[0], "required": False},
        {"path": "scratch", "mutable_by_worker": True},
    ]
    records = contract["required_sources"]
    full, rest = divmod(_LIMITS["total_bytes"], _LIMITS["file_bytes"])
    for record in records[:full]:
        record["size"] = _LIMITS["file_bytes"]
    records[full]["size"] = rest
    pins = artifact_pins(contract)
    assert len(pins) == _LIMITS["files"]
    assert sum(pin.size or 0 for pin in pins) == _LIMITS["total_bytes"]
    records[full]["size"] += 1
    contract["source_limits"]["total_bytes"] += 1
    _reject(contract)

    too_many = _contract(*paths, "last")
    too_many["source_limits"]["files"] += 1
    _reject(too_many)
