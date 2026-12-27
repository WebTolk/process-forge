"""Ordered historical references from Work documents, independent of file state."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.work.artifact_references import artifact_references
from processforge_core.work.handoff_contract import validate_handoff
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.mutation_model import MutationError
from tests.work.test_handoff_contract import _returned

_LOG = "reports/work-log.md"
_FIRST = ".pf/artifacts/first-assignment-readiness-note.md"
_HANDOFF = "sha256:" + "1" * 64
_EARLIER = "sha256:" + "ab" * 32
_LATER = "sha256:" + "cd" * 32


def test_run_uses_only_final_artifacts() -> None:
    """Preserve repeated paths without inspecting task or assignment fields."""
    run = {
        "final_artifacts": ["z.md", "a.md", "z.md"],
        "tasks": [{"final_artifacts": ["../opaque"]}],
        "required_outputs": [None],
    }
    assert artifact_references("run", run) == (
        ArtifactRef("/final_artifacts/0", "z.md"),
        ArtifactRef("/final_artifacts/1", "a.md"),
        ArtifactRef("/final_artifacts/2", "z.md"),
    )


def test_assignment_order_and_recorded_versions_without_io() -> None:
    """One path can denote multiple declarations, obligations and observations."""
    task = {
        "result": {"artifacts": [_LOG]},
        "stage_execution": {
            "evidence": [
                {"kind": "input", "input_id": "log", "path": _LOG, "sha256": _LATER}
            ]
        },
        "stage_history": [
            {
                "evidence": [
                    {"kind": "gate", "id": "approval"},
                    {"kind": "artifact", "id": "log", "path": _LOG, "sha256": _EARLIER},
                ]
            },
            {"evidence": [{"path": _LOG}]},
        ],
        "iterations": [{"id": 1, "artifacts": [_LOG]}, {"artifacts": [_LOG]}],
        "coordination_requirements": {
            "scope_predecessor": {"path": "unrelated.md"},
            "scope_handoff": {"path": _LOG, "checksum": _HANDOFF, "size": 20},
        },
        "expected_report": {"artifact": _LOG},
        "required_outputs": [{"id": "report", "path": _LOG}],
        "expected_artifacts": [_FIRST],
        "required_artifacts": ["report.md"],
        "context_artifacts": [
            _LOG,
            {"path": _LOG, "checksum": " legacy ", "mutable_by_worker": True},
            {"path": _LOG, "checksum": _EARLIER},
            {"path": _LOG, "required": False},
        ],
        "input_artifacts": [_LOG],
        "required_sources": [_LOG, _LOG],
        "execution_contract": {"required_sources": [{"path": _LOG, "size": 5}]},
        "future": {"path": "../bad", "evidence": [None]},
    }
    original = deepcopy(task)
    with (
        patch("builtins.open", side_effect=AssertionError),
        patch("io.open", side_effect=AssertionError),
        patch("os.open", side_effect=AssertionError),
        patch("os.stat", side_effect=AssertionError),
    ):
        refs = artifact_references("assignment", task)

    assert task == original
    assert refs == (
        ArtifactRef("/required_sources/0", _LOG),
        ArtifactRef("/required_sources/1", _LOG),
        ArtifactRef("/input_artifacts/0", _LOG),
        ArtifactRef("/context_artifacts/0", _LOG),
        ArtifactRef(
            "/context_artifacts/1", _LOG, version="declared", checksum=" legacy "
        ),
        ArtifactRef(
            "/context_artifacts/2", _LOG, version="declared", checksum=_EARLIER
        ),
        ArtifactRef("/context_artifacts/3", _LOG),
        ArtifactRef("/required_artifacts/0", None, "report.md"),
        ArtifactRef("/expected_artifacts/0", _FIRST),
        ArtifactRef("/required_outputs/0", _LOG, "report"),
        ArtifactRef("/expected_report/artifact", _LOG),
        ArtifactRef(
            "/coordination_requirements/scope_handoff",
            _LOG,
            version="handoff",
            checksum=_HANDOFF,
        ),
        ArtifactRef("/iterations/0/artifacts/0", _LOG),
        ArtifactRef("/iterations/1/artifacts/0", _LOG),
        ArtifactRef("/stage_history/0/evidence/1", _LOG, "log", "evidence", _EARLIER),
        ArtifactRef("/stage_history/1/evidence/0", _LOG),
        ArtifactRef("/stage_execution/evidence/0", _LOG, "log", "evidence", _LATER),
        ArtifactRef("/result/artifacts/0", _LOG),
    )


def test_assignment_keeps_original_relative_spellings() -> None:
    """Use normalized components only for validation, never as slot identity."""
    paths = ["notes/source.md", "./notes/source.md", r"notes\source.md"]
    assert artifact_references("assignment", {"required_sources": paths}) == tuple(
        ArtifactRef(f"/required_sources/{i}", path) for i, path in enumerate(paths)
    )


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_blank_evidence_path_cannot_claim_a_version(blank: str | None) -> None:
    """An unchecked digest without a file cannot promote a logical ID."""
    entries = [
        {"kind": "gate", "path": blank},
        {"kind": "artifact", "id": "log", "path": blank, "sha256": _EARLIER},
    ]
    task = {"stage_execution": {"evidence": entries}}
    assert artifact_references("assignment", task) == (
        ArtifactRef("/stage_execution/evidence/1", None, "log"),
    )


@pytest.mark.parametrize(
    "field", ["required_sources", "input_artifacts", "context_artifacts"]
)
def test_source_checks_trimmed_path_but_preserves_original(field: str) -> None:
    """The owner trims source declarations before checking the file."""
    path = " \tnotes/brief.md \n"
    assert artifact_references("assignment", {field: [path]}) == (
        ArtifactRef(f"/{field}/0", path),
    )
    for invalid in ("  ", " ../secret ", " /absolute ", r" C:\file ", r" \\host\file "):
        _reject("assignment", {field: [invalid]})


@pytest.mark.parametrize("path", [" ../out ", " /out ", r" C:\out ", r" \\host\out "])
def test_legacy_output_checks_trimmed_components(path: str) -> None:
    _reject("assignment", {"required_outputs": [{"id": "report", "path": path}]})
    _reject("assignment", {"expected_report": {"artifact": path}})


def test_empty_output_path_does_not_invent_a_file() -> None:
    task = {
        "required_outputs": ["id=waived,path=", {"name": "log", "path": "  "}],
        "expected_report": {"artifact": ""},
    }
    assert artifact_references("assignment", task) == (
        ArtifactRef("/required_outputs/0", None, "waived"),
        ArtifactRef("/required_outputs/1", None, "log"),
    )


def test_trimming_is_limited_to_declarations() -> None:
    """Trimming a declaration must not relax unrelated paths."""
    _reject("run", {"final_artifacts": ["a\n"]})
    _reject("assignment", {"stage_execution": {"evidence": [{"path": "a\n"}]}})


def test_output_forms_retain_positions_and_logical_ids() -> None:
    """Apply the context rules to each item, including an unnamed legacy file."""
    outputs = [
        "report.md",
        "id=report,path=out.md",
        {"path": "legacy.md"},
        {"name": " note ", "required": False},
        "name=note,required=false",
        {"id": "summary"},
        {"name": "report", "path": "out.md"},
        {"id": "review", "name": "other", "path": "out.md"},
        {"id": "report", "name": {"extra": True}, "path": "out.md"},
        {"id": None, "name": "alias", "path": "out.md"},
    ]
    assert artifact_references("assignment", {"required_outputs": outputs}) == (
        ArtifactRef("/required_outputs/0", None, "report.md"),
        ArtifactRef("/required_outputs/1", "out.md", "report"),
        ArtifactRef("/required_outputs/2", "legacy.md"),
        ArtifactRef("/required_outputs/3", None, "note"),
        ArtifactRef("/required_outputs/4", None, "note"),
        ArtifactRef("/required_outputs/5", None, "summary"),
        ArtifactRef("/required_outputs/6", "out.md", "report"),
        ArtifactRef("/required_outputs/7", "out.md", "review"),
        ArtifactRef("/required_outputs/8", "out.md", "report"),
        ArtifactRef("/required_outputs/9", "out.md", "alias"),
    )


@pytest.mark.parametrize("kind", ["artifact", "input"])
def test_evidence_keeps_all_aliases_but_only_one_version(kind: str) -> None:
    """Identity order is independent of field order and duplicate values."""
    evidence = [
        {
            "kind": kind,
            "id": "alias",
            "artifact_id": "file",
            "input_id": "primary",
            "path": _LOG,
            "sha256": _EARLIER,
        },
        {"kind": kind, "input_id": "", "artifact_id": "same", "id": "same"},
        {"kind": kind, "id": "logical", "sha256": "no file"},
        {"kind": kind, "input_id": "named", "path": _LOG},
        {"kind": kind, "path": _LOG, "checksum": _LATER},
    ]
    task = {"stage_history": [{}, {"evidence": evidence}]}
    base = "/stage_history/1/evidence"
    assert artifact_references("assignment", task) == (
        ArtifactRef(f"{base}/0", _LOG, "primary", "evidence", _EARLIER),
        ArtifactRef(f"{base}/0/artifact_id", None, "file"),
        ArtifactRef(f"{base}/0/id", None, "alias"),
        ArtifactRef(f"{base}/1", None, "same"),
        ArtifactRef(f"{base}/1/id", None, "same"),
        ArtifactRef(f"{base}/2", None, "logical"),
        ArtifactRef(f"{base}/3", _LOG, "named"),
        ArtifactRef(f"{base}/4", _LOG),
    )


@pytest.mark.parametrize("history", [False, True])
def test_null_alias_does_not_hide_an_evidence_version(history: bool) -> None:
    """Collection falls through a missing input ID to the artifact ID."""
    evidence = {
        "kind": "artifact",
        "input_id": None,
        "artifact_id": "report",
        "id": None,
        "path": _LOG,
        "sha256": _EARLIER,
    }
    stage = {"evidence": [evidence]}
    task = {"stage_history": [stage]} if history else {"stage_execution": stage}
    slot = "/stage_history/0" if history else "/stage_execution"
    assert artifact_references("assignment", task) == (
        ArtifactRef(f"{slot}/evidence/0", _LOG, "report", "evidence", _EARLIER),
    )


@pytest.mark.parametrize("kind", ["input", "artifact"])
def test_typed_evidence_preserves_scalar_identity_order(kind: str) -> None:
    """Compare scalars as readiness does and skip falsey aliases."""
    stage = {
        "evidence": [
            {"kind": kind, "input_id": 42, "artifact_id": 0, "id": 3.5},
            {"kind": kind, "input_id": False, "artifact_id": 0, "id": "fallback"},
            {"kind": kind, "artifact_id": "0", "id": True},
        ]
    }
    assert artifact_references("assignment", {"stage_execution": stage}) == (
        ArtifactRef("/stage_execution/evidence/0", None, "42"),
        ArtifactRef("/stage_execution/evidence/0/id", None, "3.5"),
        ArtifactRef("/stage_execution/evidence/1", None, "fallback"),
        ArtifactRef("/stage_execution/evidence/2", None, "0"),
        ArtifactRef("/stage_execution/evidence/2/id", None, "True"),
    )


@pytest.mark.parametrize("value", [[], {}, ["a"], {"id": 42}, " ", "a\x00b"])
def test_evidence_id_must_remain_a_valid_scalar(value: object) -> None:
    evidence = {"kind": "input", "input_id": "primary", "id": value}
    _reject("assignment", {"stage_execution": {"evidence": [evidence]}})


@pytest.mark.parametrize("value", [0, 0.0, False])
def test_unconfirmed_zero_path_cannot_claim_a_version(value: object) -> None:
    evidence = {"kind": "input", "id": "log", "path": value, "sha256": _EARLIER}
    task = {"stage_execution": {"evidence": [evidence]}}
    assert artifact_references("assignment", task) == (
        ArtifactRef("/stage_execution/evidence/0", None, "log"),
    )


@pytest.mark.parametrize(
    "advisory", [{"reason": "no_file"}, {"coverage": "justification_only"}]
)
def test_advisory_cannot_suppress_an_explicit_path(advisory: dict[str, str]) -> None:
    evidence = {
        "kind": "gate",
        "authoring_review": {"producer": "pf.artifact-authoring", **advisory},
        "path": _LOG,
        "sha256": _EARLIER,
    }
    task = {"stage_execution": {"evidence": [evidence]}}
    assert artifact_references("assignment", task) == (
        ArtifactRef("/stage_execution/evidence/0", _LOG, None, "evidence", _EARLIER),
    )
    for path, digest in ((_LOG, "bad"), ("../bad", _EARLIER), ("/bad", _EARLIER)):
        evidence.update(path=path, sha256=digest)
        _reject("assignment", task)


def test_evidence_without_artifact_kind() -> None:
    """Only untyped legacy evidence can supply an explicit artifact ID."""
    evidence = [
        {"kind": "gate", "id": "gate", "artifact_id": "unrelated"},
        {"kind": "attestation", "id": "note", "path": _LOG},
        {"kind": "gate", "id": "gate", "path": _LOG, "sha256": _LATER},
        {"kind": "future", "artifact_id": "other", "path": _LOG},
        {"id": "unknown", "input_id": "other"},
        {"artifact_id": "file", "input_id": "other", "id": "alias", "path": _LOG},
        {"artifact_id": "logical", "sha256": _EARLIER},
    ]
    task = {"stage_execution": {"evidence": evidence}}
    assert artifact_references("assignment", task) == (
        ArtifactRef("/stage_execution/evidence/1", _LOG),
        ArtifactRef("/stage_execution/evidence/2", _LOG, None, "evidence", _LATER),
        ArtifactRef("/stage_execution/evidence/3", _LOG),
        ArtifactRef("/stage_execution/evidence/5", _LOG, "file"),
        ArtifactRef("/stage_execution/evidence/6", None, "logical"),
    )


def test_handoff_preserves_paths_and_skips_mirrored_return() -> None:
    """Use the exact portable spellings admitted by the handoff contract."""
    path = "folder/" * 150 + "План работ [2].md"
    pair = _returned(_LOG, path, _LOG)
    pair["handoff"].update(input_artifacts=[path, path], expected_results=[_LOG])
    pair["return_package"]["extra"] = {"artifacts": ["ignored.md"]}
    validate_handoff("transfer", pair)
    assert artifact_references("handoff", pair) == (
        ArtifactRef("/handoff/input_artifacts/0", path),
        ArtifactRef("/handoff/input_artifacts/1", path),
        ArtifactRef("/handoff/expected_results/0", _LOG),
        ArtifactRef("/return_package/artifacts/0", _LOG),
        ArtifactRef("/return_package/artifacts/1", path),
        ArtifactRef("/return_package/artifacts/2", _LOG),
    )


def test_missing_fields_and_empty_collections() -> None:
    """Ignore unrelated values and allow incomplete historical documents."""
    assert artifact_references("run", {}) == ()
    assert artifact_references("assignment", {}) == ()
    task = {
        "expected_report": {"language": "ru"},
        "coordination_requirements": {"scope_predecessor": {}},
        "iterations": [{"id": 1}, {"artifacts": []}],
        "stage_history": [{"evidence": [{"status": "passed"}]}],
        "stage_execution": {"evidence": []},
        "result": {},
        "final_artifacts": None,
    }
    assert artifact_references("assignment", task) == ()


def _reject(kind: str, data: Any) -> None:
    with pytest.raises(MutationError) as error:
        artifact_references(kind, data)
    assert error.value.code == "work_import_artifact_invalid"


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        ("other", {}),
        ("run", None),
        ("run", {"final_artifacts": "a.md"}),
        ("assignment", {"required_sources": None}),
        ("assignment", {"input_artifacts": [{"path": _LOG}]}),
        ("assignment", {"context_artifacts": [{}]}),
        ("assignment", {"context_artifacts": [{"path": _LOG, "checksum": 1}]}),
        ("assignment", {"context_artifacts": [{"path": _LOG, "checksum": " "}]}),
        ("assignment", {"required_artifacts": [""]}),
        ("assignment", {"expected_artifacts": [1]}),
        ("assignment", {"expected_report": []}),
        ("assignment", {"expected_report": {"artifact": "../report"}}),
        ("assignment", {"coordination_requirements": "bad"}),
        ("assignment", {"iterations": [None]}),
        ("assignment", {"iterations": [{"artifacts": [False]}]}),
        ("assignment", {"stage_history": [{"evidence": {}}]}),
        ("assignment", {"stage_execution": {"evidence": ["text"]}}),
        ("assignment", {"stage_execution": {"evidence": [{"artifact_id": 1}]}}),
        ("assignment", {"stage_execution": {"evidence": [{"path": 42}]}}),
        ("assignment", {"stage_execution": {"evidence": [{"path": True}]}}),
        ("assignment", {"result": {"artifacts": [None]}}),
        ("handoff", {"handoff": []}),
        ("handoff", {"return_package": {"artifacts": ["../file"]}}),
    ],
)
def test_malformed_reference_fields(kind: str, data: Any) -> None:
    """Reject malformed containers and items with one stable error."""
    _reject(kind, data)


@pytest.mark.parametrize(
    "output",
    [
        None,
        1,
        " ",
        "name=,type=report",
        "id=report,path=../out.md",
        {},
        {"name": ""},
        {"id": 1},
        {"name": ["x"]},
        {"id": "report", "path": None},
        {"path": ""},
    ],
)
def test_invalid_output_cannot_disappear(output: object) -> None:
    """An invalid item in the middle must fail the entire projection."""
    _reject("assignment", {"required_outputs": ["before", output, "after"]})


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/file",
        "C:/file",
        r"\\server\share",
        "a/../b",
        r"a\..\b",
        "a\x00b",
        "aux.txt",
        "./../file.md",
        "folder/",
        "folder\\",
        "a\nb",
    ],
)
def test_invalid_portable_path(path: str) -> None:
    """Reject unsafe paths in string and object forms."""
    _reject("run", {"final_artifacts": [_LOG, path]})
    _reject("assignment", {"context_artifacts": [{"path": path}]})
    if path:
        _reject("assignment", {"stage_execution": {"evidence": [{"path": path}]}})


@pytest.mark.parametrize(
    "checksum",
    [None, 42, "", "a" * 64, "sha256:" + "A" * 64, _EARLIER[:-1], _EARLIER + "\n"],
)
def test_invalid_recorded_version(checksum: object) -> None:
    """Require an exact qualified digest whenever a version is asserted."""
    evidence = {"kind": "gate", "path": _LOG, "sha256": checksum}
    _reject("assignment", {"stage_history": [{"evidence": [evidence]}]})
    handoff = {"path": _LOG, "checksum": checksum}
    _reject("assignment", {"coordination_requirements": {"scope_handoff": handoff}})


@pytest.mark.parametrize(
    "value", [None, _LOG, {}, {"path": _LOG}, {"checksum": _HANDOFF}]
)
def test_incomplete_scope_handoff(value: object) -> None:
    """A transfer must carry its own path and recorded checksum."""
    _reject("assignment", {"coordination_requirements": {"scope_handoff": value}})
