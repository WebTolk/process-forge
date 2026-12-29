"""Typed evidence on both offline import paths for a published Work."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from processforge_core.maintenance.contracts import JsonObject, MaintenanceError
from processforge_core.maintenance.work_import import ProjectWorkImport
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work import start_intent
from processforge_core.work.context import assignment_intent, fingerprint
from processforge_core.work.context_documents import ContextContractInputs
from processforge_core.work.mutation_model import EntityKey
from processforge_core.work.resources import build_resource_bindings
from tests.work.test_catalog_import import _published_copies, _write
from tests.work.test_full_rehearsal import _reopen
from tests.work.test_work_attempt import _attempt, _host, _records

_Publication = tuple[Path, JsonObject]


@pytest.fixture(scope="module")
def published() -> Iterator[tuple[Path, str]]:
    """Publish once. Each case takes its own stopped copy before editing."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService

    with fixture() as (workplace, original, _):
        execution = bind_process_events(
            ProcessExecutionService(original, workplace, core), ProcessEventRecorder()
        )
        started = execution.start(
            objective="Check frozen import evidence",
            scope_intent={
                "schema_version": 1,
                "assignment": {
                    "allowed_actions": ["read", "write_product"],
                    "allowed_files": ["docs/out.md"],
                    "ownership": {"owner_id": "author", "writer": True},
                    "required_outputs": [
                        {"id": "out", "path": "docs/out.md", "required": True}
                    ],
                },
            },
        )
        assert started["action"] == "created_new"
        yield original, started["run_id"]


@pytest.fixture
def publication(tmp_path: Path, published: tuple[Path, str]) -> _Publication:
    original, run_id = published
    project = tmp_path / "source"
    shutil.copytree(original, project)
    run = project / ".pf/runs" / run_id / "run.yaml"
    start = start_intent.read_record(start_intent.intent_path(run))
    assert start_intent.applied(start, run)
    return project, start


def _seal(publication: _Publication, capsule: JsonObject | None = None) -> None:
    """Keep both primary pins, their start records and all local digests valid."""
    root, start = publication
    run, task = start["run"], start["assignment"]
    if capsule is not None:
        contract = capsule["execution_contract"]
        contract.pop("contract_checksum")
        contract["contract_checksum"] = fingerprint(contract)
        start["capsule_text"] = json.dumps(capsule, ensure_ascii=False)
    raw = start["capsule_text"].encode("utf-8")
    checksum = "sha256:" + hashlib.sha256(raw).hexdigest()
    for record in (run, task):
        record["process_execution"]["assignment_capsule_checksum"] = checksum
    start.pop("checksum")
    start["checksum"] = start_intent.fingerprint(start)
    path = root / ".pf/runs" / run["id"] / "run.yaml"
    assignment = root / ".pf/assignments" / f"{task['id']}.yaml"
    (root / task["process_execution"]["assignment_capsule"]).write_bytes(raw)
    _write(path, **run)
    _write(assignment, **task)
    _write(start_intent.intent_path(path), **start)
    receipt = start_intent.applied_path(path)
    _write(receipt, checksum=start["checksum"], status="applied")

    inputs = ContextContractInputs()
    start_intent.validate(start, path, inputs.project_id(root))
    assert start_intent.applied(start, path)
    intent = assignment_intent(root, assignment, task, inputs)
    saved = yaml.safe_load(raw)["execution_contract"]
    declared = saved.pop("contract_checksum")
    assert declared == fingerprint(saved)
    assert fingerprint(intent) == saved["assignment_intent_checksum"]
    assert fingerprint(saved["assignment_intent"]) == fingerprint(intent)


def _reject(
    tmp_path: Path,
    publication: _Publication,
    operation: str,
    capsule: JsonObject | None = None,
) -> None:
    root, _ = publication
    if operation == "plan":
        # Even two identical cold copies cannot justify the initial plan.
        _seal(publication, capsule)
    permit = _published_copies(tmp_path, root)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    approved = None
    if operation != "plan":
        # At recheck, require a contract error before a stale-plan error.
        approved = project.plan()
        _seal(publication, capsule)
        shutil.copytree(root, permit.backup, dirs_exist_ok=True)
    source = inventory(root)
    assert source == inventory(permit.backup)
    office = attempt.host.target.path.parent

    def stores() -> dict[Path, bytes]:
        # Include SQLite sidecars so an uncheckpointed write is visible too.
        return {
            path: path.read_bytes()
            for folder in (permit.restore, office)
            for path in folder.iterdir()
        }

    before = stores()
    with pytest.raises(MaintenanceError, match="^work_import_contract_mismatch$"):
        if approved is None:
            project.plan()
        elif operation == "apply":
            project.apply(approved)
        else:
            attempt.start(approved)
    assert stores() == before
    assert _records(_host(office)) == []
    assert inventory(root) == inventory(permit.backup) == source


@pytest.mark.parametrize("operation", ["plan", "apply", "start"])
def test_signed_writer_must_match_assignment_intent(
    tmp_path: Path, publication: _Publication, operation: str
) -> None:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    contract = capsule["execution_contract"]
    intent = contract["assignment_intent"]
    assert start["assignment"]["ownership"]["writer"] is True
    assert intent["scope"]["ownership"]["writer"] is True
    for view in (capsule, contract):
        view["scope"]["ownership"]["writer"] = 1
    assert fingerprint(capsule["scope"]) == fingerprint(contract["scope"])
    assert contract["scope"]["ownership"] == intent["scope"]["ownership"]
    assert fingerprint(contract["scope"]["ownership"]) != fingerprint(
        intent["scope"]["ownership"]
    )
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize("operation", ["plan", "apply", "start"])
def test_published_resource_ids_must_match_by_type(
    tmp_path: Path, publication: _Publication, operation: str
) -> None:
    _, start = publication
    run = start["run"]["process_execution"]
    task = start["assignment"]["process_execution"]
    run["selected_resource_ids"] = [1]
    task["selected_resource_ids"] = [True]
    assert run["selected_resource_ids"] == task["selected_resource_ids"]
    assert fingerprint(run["selected_resource_ids"]) != fingerprint(
        task["selected_resource_ids"]
    )
    _reject(tmp_path, publication, operation)


@pytest.mark.parametrize(
    "field", ["active_specializations", "selected_resource_ids", "allowed_processes"]
)
def test_equal_non_string_pin_ids_are_invalid(
    tmp_path: Path, publication: _Publication, field: str
) -> None:
    _, start = publication
    for key in ("run", "assignment"):
        start[key]["process_execution"][field] = [1]
    _reject(tmp_path, publication, "plan")


def test_signed_output_flag_must_match_assignment_intent(
    tmp_path: Path, publication: _Publication
) -> None:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    intent = capsule["execution_contract"]["assignment_intent"]
    assert intent["outputs"]["required_outputs"][0]["required"] is True
    for view in (capsule, capsule["execution_contract"]):
        view["outputs"]["required_outputs"][0]["required"] = 1
    _reject(tmp_path, publication, "plan", capsule)


def test_signed_workspace_access_must_match_normalized_intent(
    tmp_path: Path, publication: _Publication
) -> None:
    """A legacy alias normalizes to the same list, including nested types."""
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    contract = capsule["execution_contract"]
    intent = contract["assignment_intent"]
    tools = [{"id": "reader", "optional": True}]
    start["assignment"]["workspace_access"] = {"tool_refs": tools}
    intent["workspace_access"]["tools"] = tools
    contract["assignment_intent_checksum"] = fingerprint(intent)
    for view in (capsule, contract):
        view["workspace_access"]["tools"] = [{"id": "reader", "optional": 1}]
    assert contract["workspace_access"] == intent["workspace_access"]
    _reject(tmp_path, publication, "plan", capsule)


def test_capsule_resource_ids_must_be_strings(
    tmp_path: Path, publication: _Publication
) -> None:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    capsule["context"]["selected_resource_ids"] = [1]
    capsule["execution_contract"]["resources"]["selected_ids"] = [True]
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("via_host", [False, True])
def test_overlap_diagnostics_and_optional_pin_ids_allow_replay(
    tmp_path: Path, publication: _Publication, via_host: bool
) -> None:
    root, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    contract = capsule["execution_contract"]
    assert "overlap_check" not in contract["assignment_intent"]["scope"]["non_overlap"]
    for view in (capsule, contract):
        view["scope"]["non_overlap"]["overlap_check"] = {
            "status": "pass",
            "conflicts": [],
        }
    run = start["run"]["process_execution"]
    task = start["assignment"]["process_execution"]
    assert run["process_id"] in run["allowed_processes"]
    task["allowed_processes"] = run["allowed_processes"]
    start["assignment"].setdefault("parameters", {})["diagnostics"] = True
    ids = ["052", "52"]
    run["selected_resource_ids"] = ids
    capsule["process_execution"]["selected_resource_ids"] = ids
    capsule["context"]["selected_resource_ids"] = ids
    bindings = build_resource_bindings(root, None, ContextContractInputs(), ids)
    capsule["resource_bindings"] = bindings
    contract["resources"].update(
        selected_ids=ids, bindings_checksum=fingerprint(bindings)
    )
    if via_host:
        task["selected_resource_ids"] = ids
    else:
        assert "selected_resource_ids" not in task
    _seal(publication, capsule)

    permit = _published_copies(tmp_path, root)
    project = ProjectWorkImport(lambda: permit)
    plan = project.plan()
    if via_host:
        attempt = _attempt(tmp_path, permit)
        receipt = attempt.start(plan)
        assert attempt.recover(plan) == attempt.recover(plan) == receipt
        (row,) = _records(attempt.host)
        assert row[-1] == receipt.verification_hash
    else:
        receipt = project.apply(plan)
        assert project.apply(plan) == receipt
    assert project.inspect(plan) == receipt
    repo = _reopen(permit)
    for key in (
        EntityKey("run", start["run"]["id"]),
        EntityKey("assignment", start["assignment"]["id"]),
    ):
        stored = repo.imported_record(receipt.proof(key))
        assert fingerprint(stored) == fingerprint(start[key.kind])


def test_cancellation_result_keeps_evidence_types(tmp_path: Path) -> None:
    """A plain numeric artifact path cannot also stand for a boolean."""
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.process_execution import canonical_fingerprint
    from processforge_core.work.cancellation_replay import cancellation_result
    from processforge_core.work.continuation import ContinuationService

    project = tmp_path / "source"
    with fixture() as (workplace, original, started):
        (original / "1").write_bytes(b"evidence")
        service = ContinuationService(
            original, workplace, core, events=ProcessEventRecorder()
        )
        task = started["assignment_id"]
        result = service.cancel_work(
            run_id=started["run_id"],
            assignment_id=task,
            context_id=started["context"]["id"],
            capsule_checksum=started["context"]["checksum"],
            reason="End the isolated example",
            evidence=["1"],
            apply=True,
        )
        assert result["action"] == "cancelled"
        shutil.copytree(original, project)

    folder = project / ".pf/runs" / started["run_id"]
    path = folder / f"cancellation-{task}.yaml"
    assignment = project / ".pf/assignments" / f"{task}.yaml"
    intent = yaml.safe_load(path.read_bytes())
    current = yaml.safe_load(assignment.read_bytes())
    assert current["result"] == cancellation_result(intent)
    intent.pop("checksum")
    intent["evidence"] = [True]
    intent["checksum"] = canonical_fingerprint(intent)
    current["result"]["artifacts"] = [1]
    assert current["result"] == cancellation_result(intent)
    _write(assignment, **current)
    _write(path, **intent)
    path.with_suffix(".applied.json").write_text(
        json.dumps({"status": "applied", "checksum": intent["checksum"]}),
        encoding="utf-8",
    )
    permit = _published_copies(tmp_path, project)
    with pytest.raises(MaintenanceError, match="^work_import_invalid_catalog$"):
        ProjectWorkImport(lambda: permit).plan()
