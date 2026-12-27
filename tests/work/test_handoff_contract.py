"""Domain boundaries for the two documents of an archived handoff."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from processforge_core.work.handoff_contract import validate_handoff
from processforge_core.work.mutation_model import MutationError

_WHEN = "2026-12-27T10:00:00Z"


def _pair() -> dict[str, Any]:
    return {
        "handoff": {
            "schema_version": 1,
            "id": "transfer",
            "status": "waiting_for_agent",
            "route_id": "review",
            "from": {"run_id": "origin", "process": "source"},
            "to": {"process": "target"},
            "input_artifacts": [".pf/artifacts/a.md"],
            "expected_results": ["report.md"],
            "return_to": {"process": "source", "run_id": "origin"},
        },
        "return_package": {
            "schema_version": 1,
            "handoff_id": "transfer",
            "status": "pending",
            "artifacts": [],
        },
    }


def _returned(*paths: str) -> dict[str, Any]:
    data = _pair()
    data["handoff"].update(
        status="returned", returned_at=_WHEN, return_artifacts=list(paths)
    )
    data["return_package"].update(
        status="returned", returned_at=_WHEN, artifacts=list(paths)
    )
    return data


def _reject(data: Any, handoff_id: str = "transfer") -> None:
    with pytest.raises(MutationError) as error:
        validate_handoff(handoff_id, data)
    assert error.value.code == "work_import_handoff_invalid"


@pytest.mark.parametrize(
    "status",
    [
        "waiting_for_agent",
        "ready",
        "accepted",
        "in_progress",
        "finalized",
        "needs_operator",
        "cancelled",
    ],
)
def test_pending_without_return(status: str) -> None:
    """Keep the stored status, including a finalization without a return."""
    data = _pair()
    data["handoff"]["status"] = status
    if status == "in_progress":
        data["handoff"]["target"] = {"run_id": "other-run"}
    validate_handoff("transfer", data)
    assert data["handoff"]["status"] == status


def test_route_declaration_and_extra_fields() -> None:
    """Keep the route's return declaration and opaque Director data intact."""
    data = _pair()
    data["handoff"].update(
        return_to={"to_process": "source", "to_stage": "check", "continue_run": True},
        assigned_agent={"agent_id": "agent", "lease_id": "lease"},
        input_artifacts=["план работ.md", "a.md", "план работ.md"],
        expected_results=[],
    )
    data["return_package"]["extra"] = [True, None, {"future": 1}]
    original = deepcopy(data)
    validate_handoff("transfer", data)
    assert data == original


@pytest.mark.parametrize("status", ["returned", "accepted", "in_progress", "finalized"])
@pytest.mark.parametrize("paths", [(), ("b.md", "a.md", "b.md")])
def test_complete_return_survives_later_status(
    status: str, paths: tuple[str, ...]
) -> None:
    """An empty return and repeated paths both survive later commands."""
    data = _returned(*paths)
    data["handoff"].update(
        status=status,
        target={"run_id": "other-run", "process": "target"},
        accepted_by={"agent_id": "agent", "session_id": ""},
    )
    original = deepcopy(data)
    validate_handoff("transfer", data)
    assert data == original


def test_closed_pair_and_exact_identifiers() -> None:
    """Require both documents and agreement with the external identifier."""
    data = _pair()
    _reject(None)
    _reject({"handoff": data["handoff"]})
    _reject({"return_package": data["return_package"]})
    _reject({**data, "extra": {}})
    _reject(data, "other")
    data["handoff"]["id"] = data["return_package"]["handoff_id"] = "Bad/Id"
    _reject(data, "Bad/Id")


def test_interrupted_return_without_target() -> None:
    """Finalization cannot hide a missed package write, even for an empty return."""
    data = _returned()
    validate_handoff("transfer", data)
    data["handoff"]["status"] = "finalized"
    data["return_package"] = _pair()["return_package"]
    _reject(data)


@pytest.mark.parametrize("document", ["handoff", "return_package"])
@pytest.mark.parametrize("version", [True, 1.0, "1", 0, 2, None])
def test_exact_v1(document: str, version: object) -> None:
    """Reject alternate versions and values equal to integer one."""
    data = _pair()
    data[document]["schema_version"] = version
    _reject(data)


@pytest.mark.parametrize("document", ["handoff", "return_package"])
def test_missing_or_malformed_document_fields(document: str) -> None:
    """Missing required fields and non-mappings raise the same domain error."""
    data = _pair()
    _reject({**data, document: []})
    for key in data[document]:
        if key != "route_id":
            partial = deepcopy(data)
            del partial[document][key]
            _reject(partial)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "other"),
        ("status", "pending"),
        ("status", []),
        ("route_id", {}),
        ("from", None),
        ("from", {"process": "source"}),
        ("from", {"process": "source", "run_id": "bad/id"}),
        ("from", {"process": " ", "run_id": "origin"}),
        ("to", []),
        ("to", {"process": False}),
        ("target", None),
        ("target", {}),
        ("target", {"run_id": ""}),
        ("target", {"run_id": "bad/id"}),
        ("target", {"run_id": "run", "process": "different"}),
        ("return_to", "origin"),
        ("return_to", {"run_id": []}),
        ("return_to", {"to_process": ""}),
        ("input_artifacts", "a.md"),
        ("expected_results", {}),
    ],
)
def test_malformed_handoff(field: str, value: object) -> None:
    """Reject incomplete references without guessing any missing values."""
    data = _pair()
    data["handoff"][field] = value
    _reject(data)


@pytest.mark.parametrize(
    ("document", "field", "value"),
    [
        ("handoff", "status", "returned"),
        ("handoff", "return_artifacts", []),
        ("handoff", "returned_at", None),
        ("return_package", "returned_at", ""),
        ("return_package", "artifacts", ["report.md"]),
        ("return_package", "artifacts", None),
        ("return_package", "handoff_id", "other"),
        ("return_package", "status", {}),
        ("return_package", "status", "finalized"),
    ],
)
def test_invalid_pending_pair(document: str, field: str, value: object) -> None:
    """Even a finalized handoff must have no return markers with a pending package."""
    data = _pair()
    data["handoff"]["status"] = "finalized"
    data[document][field] = value
    _reject(data)


@pytest.mark.parametrize(
    ("document", "field"),
    [
        ("handoff", "returned_at"),
        ("return_package", "returned_at"),
        ("handoff", "return_artifacts"),
        ("return_package", "artifacts"),
    ],
)
def test_incomplete_empty_return(document: str, field: str) -> None:
    """An empty list is still required on both sides of a return."""
    data = _returned()
    del data[document][field]
    _reject(data)


@pytest.mark.parametrize("value", [None, 1, [], "", "  "])
def test_matching_invalid_timestamps(value: object) -> None:
    """Equality alone cannot establish that the return time is present."""
    data = _returned()
    data["handoff"]["returned_at"] = data["return_package"]["returned_at"] = value
    _reject(data)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "accepted"},
        {"returned_at": _WHEN + " "},
        {"artifacts": ["a.md", "a.md", "b.md"]},
        {"artifacts": ["a.md", "b.md"]},
        {"artifacts": ["a.md", "B.md", "a.md"]},
    ],
)
def test_stale_return_package(changes: dict[str, Any]) -> None:
    """Detect stale order, count and spelling even when the clock did not advance."""
    data = _returned("a.md", "b.md", "a.md")
    data["return_package"].update(changes)
    _reject(data)


@pytest.mark.parametrize(
    "path",
    [
        None,
        1,
        {},
        "",
        " ",
        "/abs",
        "//server/share",
        r"dir\file",
        "C:/file",
        "C:file",
        "../file",
        "a/../file",
        "./file",
        "a/./file",
        "a//file",
        "file/",
        "file:stream",
        "a\x00b",
        "a\nb",
        "a/*.md",
        "dir./file",
        "dir /file",
        "aux/report.md",
        "report/CoM1.txt",
        "NUL .txt",
        "LPT²",
        "CONOUT$",
    ],
)
def test_nonportable_artifacts(path: Any) -> None:
    """Check all lists, including identical bad paths in both return documents."""
    for field in ("input_artifacts", "expected_results"):
        data = _pair()
        data["handoff"][field] = ["ok.md", path]
        _reject(data)
    _reject(_returned("ok.md", path))
