"""Read historical artifact occurrences from a reopened Work rehearsal."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from textwrap import dedent
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.database import SchemaManager
from processforge_core.evidence.validation import EvidenceValidationService
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
    WorkImportReceipt,
)
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.import_store import SCHEMAS
from processforge_core.work.mutation_model import EntityKey, MutationError, StoreBinding
from processforge_core.work.repository import SqlWorkRepository
from tests.work.test_catalog_import import (
    _STORE,
    _TASK,
    _copies,
    _database,
    _disconnect_sources,
    _kit,
    _write,
)
from tests.work.test_full_rehearsal import _extend, _reopen
from tests.work.test_handoff_rehearsal import _publish

_LOG = "reports/work-log.md"
_NOTE = ".pf/artifacts/first-assignment-readiness-note.md"
_BRIEF = "notes/brief.md"
_CONFLICT = "notes/conflict.md"
_MISSING = "notes/missing.md"
_ORIGINAL = b"before"
_EARLY = "sha256:" + "a" * 64
_LATE = "sha256:" + "b" * 64
_TRANSFER = "sha256:" + "c" * 64


def _rehearse(permit: WorkImportPermit) -> tuple[WorkImportReceipt, SqlWorkRepository]:
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert type(plan.artifacts) is int
    receipt = job.apply(plan)
    assert receipt.plan == plan
    assert ProjectWorkImport(lambda: permit).apply(plan) == receipt
    _disconnect_sources(permit)
    return receipt, _reopen(permit)


def test_assignment_keeps_versions_and_logical_outputs(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    first = _extend(
        permit, ".pf/assignments/first-assignment.yaml", expected_artifacts=[_NOTE]
    )
    task = _extend(
        permit,
        _TASK,
        required_sources=[_LOG],
        input_artifacts=[_LOG],
        context_artifacts=[{"path": _LOG, "checksum": "declared-v1"}],
        required_artifacts=["brief"],
        required_outputs=[
            "summary",
            f"id=report,path={_LOG}",
            "id=review,required=false",
            {"id": "decision"},
            {"name": "legacy"},
            {"path": "out.md"},
        ],
        expected_report={"artifact": _LOG, "language": "ru"},
        coordination_requirements={
            "scope_handoff": {"path": _LOG, "checksum": _TRANSFER}
        },
        iterations=[{"artifacts": [_LOG]}, {"artifacts": [_LOG]}],
        stage_history=[
            {
                "stage": "build",
                "evidence": [
                    {"kind": "gate", "id": "ready", "status": "passed"},
                    {
                        "kind": "artifact",
                        "id": "draft",
                        "path": _LOG,
                        "sha256": _EARLY,
                        "status": "accepted",
                    },
                ],
            }
        ],
        stage_execution={
            "evidence": [
                {"kind": "input", "input_id": "brief"},
                {
                    "kind": "input",
                    "input_id": "primary",
                    "artifact_id": "alias",
                    "id": "other",
                    "path": _LOG,
                    "sha256": _LATE,
                    "status": "submitted",
                },
            ]
        },
        result={"status": "pending", "artifacts": [_LOG]},
        future={"artifacts": ["ignored.md"], "values": [None, "итог", 0.125]},
    )
    for root in (permit.project, permit.backup):
        assert not (root / _LOG).exists()
        assert not (root / _NOTE).exists()

    receipt, repo = _rehearse(permit)
    expected = (
        ArtifactRef("/required_sources/0", _LOG),
        ArtifactRef("/input_artifacts/0", _LOG),
        ArtifactRef(
            "/context_artifacts/0", _LOG, version="declared", checksum="declared-v1"
        ),
        ArtifactRef("/required_artifacts/0", None, "brief"),
        ArtifactRef("/required_outputs/0", None, "summary"),
        ArtifactRef("/required_outputs/1", _LOG, "report"),
        ArtifactRef("/required_outputs/2", None, "review"),
        ArtifactRef("/required_outputs/3", None, "decision"),
        ArtifactRef("/required_outputs/4", None, "legacy"),
        ArtifactRef("/required_outputs/5", "out.md"),
        ArtifactRef("/expected_report/artifact", _LOG),
        ArtifactRef(
            "/coordination_requirements/scope_handoff",
            _LOG,
            version="handoff",
            checksum=_TRANSFER,
        ),
        ArtifactRef("/iterations/0/artifacts/0", _LOG),
        ArtifactRef("/iterations/1/artifacts/0", _LOG),
        ArtifactRef(
            "/stage_history/0/evidence/1",
            _LOG,
            "draft",
            version="evidence",
            checksum=_EARLY,
        ),
        ArtifactRef("/stage_execution/evidence/0", None, "brief"),
        ArtifactRef(
            "/stage_execution/evidence/1",
            _LOG,
            "primary",
            version="evidence",
            checksum=_LATE,
        ),
        ArtifactRef("/stage_execution/evidence/1/artifact_id", None, "alias"),
        ArtifactRef("/stage_execution/evidence/1/id", None, "other"),
        ArtifactRef("/result/artifacts/0", _LOG),
    )
    assert receipt.plan.artifacts == len(expected) + 1
    proof = receipt.artifact_proof("assignment", "task")
    assert repo.imported_artifacts(proof) == expected
    installer = receipt.artifact_proof("assignment", "first-assignment")
    assert repo.imported_artifacts(installer) == (
        ArtifactRef("/expected_artifacts/0", _NOTE),
    )
    for record in (task, first):
        key = EntityKey("assignment", record["id"])
        assert repo.imported_record(receipt.proof(key)) == record
    assert repo.imported_artifacts(receipt.artifact_proof("run", "closed")) == ()


def test_same_id_separates_run_assignment_and_handoff(tmp_path: Path) -> None:
    permit = _kit(tmp_path, empty=True)
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/runs/transfer/run.yaml",
            id="transfer",
            status="completed",
            tasks=[{"id": "transfer", "status": "done"}],
            final_artifacts=[_LOG, "a.md", _LOG],
            future={"artifacts": ["unrelated.md"]},
        )
        _write(
            root / ".pf/assignments/transfer.yaml",
            id="transfer",
            run_id="transfer",
            status="done",
            result={"status": "done", "artifacts": [_LOG]},
        )
    pair = _publish(
        permit,
        "returned",
        [_LOG, "a.md", _LOG],
        input_artifacts=["in.md", "in.md"],
        expected_results=[_LOG],
        future={"path": "ignored.md"},
    )
    receipt, repo = _rehearse(permit)
    run = (
        ArtifactRef("/final_artifacts/0", _LOG),
        ArtifactRef("/final_artifacts/1", "a.md"),
        ArtifactRef("/final_artifacts/2", _LOG),
    )
    task = (ArtifactRef("/result/artifacts/0", _LOG),)
    handoff = (
        ArtifactRef("/handoff/input_artifacts/0", "in.md"),
        ArtifactRef("/handoff/input_artifacts/1", "in.md"),
        ArtifactRef("/handoff/expected_results/0", _LOG),
        ArtifactRef("/return_package/artifacts/0", _LOG),
        ArtifactRef("/return_package/artifacts/1", "a.md"),
        ArtifactRef("/return_package/artifacts/2", _LOG),
    )
    assert receipt.plan.artifacts == len(run) + len(task) + len(handoff)
    for kind, expected in (("run", run), ("assignment", task), ("handoff", handoff)):
        proof = receipt.artifact_proof(kind, "transfer")
        assert repo.imported_artifacts(proof) == expected
    assert repo.imported_handoff(receipt.handoff_proof("transfer")) == pair
    record = repo.imported_record(receipt.proof(EntityKey("run", "transfer")))
    assert record["future"] == {"artifacts": ["unrelated.md"]}


@pytest.mark.parametrize("empty", [False, True])
def test_empty_group_or_missing_owner(tmp_path: Path, empty: bool) -> None:
    permit = _kit(tmp_path, empty=empty)
    if not empty:
        _extend(permit, ".pf/assignments/first-assignment.yaml", expected_artifacts=[])
        _publish(permit, "ready", None, input_artifacts=[], expected_results=[])
    receipt, repo = _rehearse(permit)
    assert receipt.plan.artifacts == 0
    owners = (("run", "closed"), ("assignment", "task"), ("handoff", "transfer"))
    if not empty:
        for kind, owner in owners:
            assert repo.imported_artifacts(receipt.artifact_proof(kind, owner)) == ()
        missing = (("run", "task"), ("assignment", "closed"), ("handoff", "closed"))
    else:
        missing = owners
    for kind, owner in (*missing, ("unknown", "task")):
        with pytest.raises(MutationError, match="^work_import_artifact_missing$"):
            receipt.artifact_proof(kind, owner)


def _published_sources(
    base: Path, required: tuple[str, ...] = ()
) -> tuple[WorkImportPermit, str]:
    """Publish a fixture Work with optional inputs before freezing the kit."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.start_documents import WorkStartDocumentBuilder

    build = WorkStartDocumentBuilder.build

    # scope_intent cannot declare optional inputs. Supply them on the initial
    # assignment, leaving capture, publication and import verification intact.
    def with_inputs(
        builder: WorkStartDocumentBuilder, **fields: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        run, task = build(builder, **fields)
        task["context_artifacts"] = [
            {"path": _MISSING, "required": False},
            {"path": _BRIEF, "required": False, "checksum": ""},
            {"path": _CONFLICT, "required": False, "checksum": _EARLY},
            {"path": _CONFLICT, "required": False, "checksum": _LATE},
        ]
        return run, task

    project = base / "source"
    with fixture() as (workplace, original, _):
        brief = original / _BRIEF
        brief.parent.mkdir(exist_ok=True)
        brief.write_bytes(_ORIGINAL)
        execution = bind_process_events(
            ProcessExecutionService(original, workplace, core), ProcessEventRecorder()
        )
        with patch.object(WorkStartDocumentBuilder, "build", with_inputs):
            started = execution.start(
                objective="Archive historical inputs",
                session_id="archive-session",
                scope_intent={
                    "schema_version": 1,
                    "assignment": {
                        "execution_mode": "read_only",
                        "allowed_actions": ["read"],
                        "allowed_read_files": ["notes/**"],
                        "required_sources": list(required),
                    },
                },
            )
        assert started["action"] == "created_new"
        # A same-size edit and a late arrival must not rewrite either observation.
        brief.write_bytes(b"after!")
        (original / _MISSING).write_bytes(b"arrived")
        shutil.copytree(original, project)

    source = json.loads((project / ".pf/data/execution-storage.json").read_bytes())
    owner = source["project_id"]
    binding = StoreBinding(owner, source["store_id"], owner, 2)
    SchemaManager().apply(_database(project / _STORE, binding), SCHEMAS)
    return _copies(base, project, binding), started["assignment_id"]


def test_capsule_observations_follow_assignment_declarations(tmp_path: Path) -> None:
    permit, task_id = _published_sources(tmp_path)
    receipt, repo = _rehearse(permit)
    expected = (
        ArtifactRef("/context_artifacts/0", _MISSING),
        ArtifactRef("/context_artifacts/1", _BRIEF),
        ArtifactRef(
            "/context_artifacts/2", _CONFLICT, version="declared", checksum=_EARLY
        ),
        ArtifactRef(
            "/context_artifacts/3", _CONFLICT, version="declared", checksum=_LATE
        ),
        ArtifactRef(
            "/execution_contract/required_sources/0",
            _BRIEF,
            version="pinned",
            checksum="sha256:" + hashlib.sha256(_ORIGINAL).hexdigest(),
            size=len(_ORIGINAL),
        ),
        ArtifactRef(
            "/execution_contract/required_sources/1",
            _CONFLICT,
            version="unavailable",
            reason="required_source_conflict",
        ),
        ArtifactRef(
            "/execution_contract/required_sources/2",
            _MISSING,
            version="unavailable",
            reason="required_source_missing",
        ),
    )
    proof = receipt.artifact_proof("assignment", task_id)
    assert repo.imported_artifacts(proof) == expected
    installer = receipt.artifact_proof("assignment", "first-assignment")
    assert repo.imported_artifacts(installer) == (
        ArtifactRef("/expected_artifacts/0", _NOTE),
    )
    assert receipt.plan.artifacts == len(expected) + 1


def _write_legacy_task(permit: WorkImportPermit, fields: str) -> None:
    """Keep historical plain YAML scalars independent of the current writer."""
    header = "schema_version: 1\nid: task\nrun_id: closed\nstatus: open\n"
    raw = (header + dedent(fields)).encode("utf-8")
    for root in (permit.project, permit.backup):
        (root / _TASK).write_bytes(raw)


def test_empty_fallback_never_erases_output_zero(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    _write_legacy_task(
        permit,
        """\
        required_outputs:
          - {id: 0, path: out.md}
          - {id: 0, name: "", path: out.md}
          - {id: 0, name: null, path: out.md}
          - {id: 0, name: other, path: out.md}
          - {name: 0, path: out.md}
        """,
    )
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", "task"))
    assert refs == tuple(
        ArtifactRef(f"/required_outputs/{i}", "out.md", "0") for i in range(5)
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    outputs = body["required_outputs"]
    assert outputs == [
        {"id": 0, "path": "out.md"},
        {"id": 0, "name": "", "path": "out.md"},
        {"id": 0, "name": None, "path": "out.md"},
        {"id": 0, "name": "other", "path": "out.md"},
        {"name": 0, "path": "out.md"},
    ]
    assert all(type(item["id"]) is int for item in outputs[:4])
    assert type(outputs[4]["name"]) is int


def test_legacy_task_paths_outputs_and_waiver(tmp_path: Path) -> None:
    """Read task-create declarations and the earlier logical output form."""
    permit = _kit(tmp_path)
    _write_legacy_task(
        permit,
        """\
        required_sources: [42]
        input_artifacts: [052]
        context_artifacts: [{path: 42}, 052]
        required_artifacts: [42]
        expected_artifacts: [052]
        required_outputs:
          - {id: report, path: 42}
          - {id: 42, path: out.md}
          - id=waived,path=
          - {name: other, path: ' out.md '}
          - {path: 052}
        expected_report: {artifact: 42}
        result:
          waivers: {waived: accepted}
        """,
    )
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", "task"))
    assert refs == (
        ArtifactRef("/required_sources/0", "42"),
        ArtifactRef("/input_artifacts/0", "052"),
        ArtifactRef("/context_artifacts/0", "42"),
        ArtifactRef("/context_artifacts/1", "052"),
        ArtifactRef("/required_artifacts/0", None, "42"),
        ArtifactRef("/expected_artifacts/0", "052"),
        ArtifactRef("/required_outputs/0", "42", "report"),
        ArtifactRef("/required_outputs/1", "out.md", "42"),
        ArtifactRef("/required_outputs/2", None, "waived"),
        ArtifactRef("/required_outputs/3", " out.md ", "other"),
        ArtifactRef("/required_outputs/4", "052"),
        ArtifactRef("/expected_report/artifact", "42"),
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    assert body["required_sources"] == [42]
    assert body["input_artifacts"] == [42]
    assert body["required_outputs"][1]["id"] == 42
    assert body["required_outputs"][2] == "id=waived,path="
    assert body["result"] == {"waivers": {"waived": "accepted"}}
    assert body["expected_report"] == {"artifact": 42}


def test_legacy_report_and_output_keep_outer_spaces(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    path = " out.md "
    task = _extend(
        permit,
        _TASK,
        required_outputs=[{"id": "report", "path": path}],
        expected_report={"artifact": path},
    )
    receipt, repo = _rehearse(permit)
    assert repo.imported_artifacts(receipt.artifact_proof("assignment", "task")) == (
        ArtifactRef("/required_outputs/0", path, "report"),
        ArtifactRef("/expected_report/artifact", path),
    )
    assert repo.imported_record(receipt.proof(EntityKey("assignment", "task"))) == task


def test_yaml_zero_requires_an_observed_file(tmp_path: Path) -> None:
    """A submitted checksum and a numeric zero cannot create a file version."""
    permit = _kit(tmp_path)
    root = permit.project
    validation = EvidenceValidationService(
        root,
        lambda: "2026-01-02T03:04:05Z",
        lambda path: path.relative_to(root).as_posix(),
        lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    empty = {"kind": "artifact", "artifact_id": "absent", "path": 0, "sha256": _EARLY}
    omitted, blockers = validation.normalize([empty, {**empty, "authoring": {}}])
    assert not blockers
    assert omitted[1]["authoring_review"]["reason"] == "no_file"
    artifact = root / "0"
    artifact.write_bytes(_ORIGINAL)
    actual, blockers = validation.normalize(
        {"kind": "artifact", "artifact_id": "present", "path": "0"}
    )
    assert not blockers
    artifact.unlink()
    (present,) = actual
    assert present["path"] == "0"
    # The old YAML writer left the observed filename unquoted too.
    evidence = [*omitted, {**present, "path": 0}]
    _write_legacy_task(
        permit,
        f"""\
        stage_history:
          - evidence: {json.dumps(evidence)}
        stage_execution:
          evidence:
            - artifact_id: 42
              path: out.md
        required_outputs:
          - id: ""
            name: null
            path: out.md
        """,
    )
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", "task"))
    assert refs == (
        ArtifactRef("/required_outputs/0", "out.md"),
        ArtifactRef("/stage_history/0/evidence/0", None, "absent"),
        ArtifactRef("/stage_history/0/evidence/1", None, "absent"),
        ArtifactRef(
            "/stage_history/0/evidence/2",
            "0",
            "present",
            "evidence",
            "sha256:" + hashlib.sha256(_ORIGINAL).hexdigest(),
        ),
        ArtifactRef("/stage_execution/evidence/0", "out.md", "42"),
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    assert body["stage_execution"]["evidence"][0]["artifact_id"] == 42
    assert body["required_outputs"] == [{"id": "", "name": None, "path": "out.md"}]
    history = body["stage_history"][0]["evidence"]
    assert [entry["path"] for entry in history] == [0, 0, 0]
    assert all(type(entry["path"]) is int for entry in history)
    assert history[0]["sha256"] == history[1]["sha256"] == _EARLY


def test_yaml_numeric_paths_keep_distinct_spellings(tmp_path: Path) -> None:
    """Path spelling comes from the source slot, not the parsed number."""
    permit = _kit(tmp_path)
    names = ["42", "052", "0x2a", "42.00"]
    _write_legacy_task(
        permit,
        f"""\
        stage_history:
          - evidence: [{{kind: artifact, path: 42, sha256: '{_EARLY}'}}]
          - evidence: [{{kind: artifact, path: 052, sha256: '{_EARLY}'}}]
          - evidence: [{{kind: artifact, path: 0x2a, sha256: '{_EARLY}'}}]
          - evidence: [{{kind: artifact, path: 42.00, sha256: '{_EARLY}'}}]
        stage_execution:
          evidence: [{{kind: artifact, path: 052, sha256: '{_EARLY}'}}]
        result:
          artifacts: [42, 052, 0x2a, 42.00]
        stage_execution/evidence/0/path: 0x2a
        """,
    )
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", "task"))
    assert refs == (
        *(
            ArtifactRef(
                f"/stage_history/{i}/evidence/0",
                name,
                version="evidence",
                checksum=_EARLY,
            )
            for i, name in enumerate(names)
        ),
        ArtifactRef(
            "/stage_execution/evidence/0", "052", version="evidence", checksum=_EARLY
        ),
        *(ArtifactRef(f"/result/artifacts/{i}", name) for i, name in enumerate(names)),
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    paths = body["result"]["artifacts"]
    assert paths == [42, 42, 42, 42.0]
    assert [type(path) for path in paths] == [int, int, int, float]
    assert body["stage_execution"]["evidence"][0]["path"] == 42


def test_yaml_scalar_ids_survive_offline_readback(tmp_path: Path) -> None:
    """Keep the parsed body and project IDs as the evidence owner sees them."""
    permit = _kit(tmp_path)
    _write_legacy_task(
        permit,
        f"""\
        stage_history:
          - evidence:
              - kind: artifact
                artifact_id: brief
                id: 42
                path: {_LOG}
                sha256: '{_EARLY}'
        stage_execution:
          evidence:
            - kind: input
              artifact_id: 0
              id: fallback
        """,
    )
    receipt, repo = _rehearse(permit)
    proof = receipt.artifact_proof("assignment", "task")
    assert repo.imported_artifacts(proof) == (
        ArtifactRef("/stage_history/0/evidence/0", _LOG, "brief", "evidence", _EARLY),
        ArtifactRef("/stage_history/0/evidence/0/id", None, "42"),
        ArtifactRef("/stage_execution/evidence/0", None, "fallback"),
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    assert body["stage_history"][0]["evidence"][0]["id"] == 42
    assert body["stage_execution"]["evidence"] == [
        {"kind": "input", "artifact_id": 0, "id": "fallback"}
    ]
    assert type(body["stage_execution"]["evidence"][0]["artifact_id"]) is int


def test_source_whitespace_keeps_both_declarations_and_one_pin(tmp_path: Path) -> None:
    paths = (" notes/brief.md ", _BRIEF)
    permit, task_id = _published_sources(tmp_path, paths)
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", task_id))
    assert refs[:2] == (
        ArtifactRef("/required_sources/0", paths[0]),
        ArtifactRef("/required_sources/1", paths[1]),
    )
    assert [ref.path for ref in refs if ref.version == "pinned"] == [_BRIEF]


def test_output_keeps_extra_metadata_without_using_it_as_an_id(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    output = {"id": "report", "path": "out.md", "name": None}
    _extend(permit, _TASK, required_outputs=[output])
    receipt, repo = _rehearse(permit)
    proof = receipt.artifact_proof("assignment", "task")
    assert repo.imported_artifacts(proof) == (
        ArtifactRef("/required_outputs/0", "out.md", "report"),
    )
    body = repo.imported_record(receipt.proof(EntityKey("assignment", "task")))
    assert body["required_outputs"] == [output]


def test_capsule_preserves_relative_variants_and_capture_order(tmp_path: Path) -> None:
    """Two distinct declarations can produce the same captured path."""
    paths = (
        "notes/./brief.md",
        "././notes/brief.md",
        r"notes\brief.md",
        "./notes/brief.md",
    )
    permit, task_id = _published_sources(tmp_path, paths)
    receipt, repo = _rehearse(permit)
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", task_id))
    assert refs[: len(paths)] == tuple(
        ArtifactRef(f"/required_sources/{i}", path) for i, path in enumerate(paths)
    )
    pins = tuple(ref for ref in refs if ref.version == "pinned")
    assert pins == tuple(
        ArtifactRef(
            f"/execution_contract/required_sources/{i}",
            path,
            version="pinned",
            checksum="sha256:" + hashlib.sha256(_ORIGINAL).hexdigest(),
            size=len(_ORIGINAL),
        )
        for i, path in enumerate((_BRIEF, "notes/./brief.md", _BRIEF))
    )
