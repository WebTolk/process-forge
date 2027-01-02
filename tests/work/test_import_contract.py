"""Typed evidence on both offline import paths for a published Work."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

from processforge_core.maintenance.contracts import JsonObject, MaintenanceError
from processforge_core.maintenance.work_import import ProjectWorkImport
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work import start_intent
from processforge_core.work.context import assignment_intent, fingerprint
from processforge_core.work.context_documents import ContextContractInputs
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.mutation_model import EntityKey
from processforge_core.work.resources import build_resource_bindings
from tests.work.test_catalog_import import _kit, _published_copies, _write
from tests.work.test_full_rehearsal import _reopen
from tests.work.test_work_attempt import _attempt, _host, _records

_Publication = tuple[Path, JsonObject]
_Cancellation = tuple[Path, Path, Path]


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
    _reject_import(
        tmp_path,
        publication[0],
        operation,
        lambda: _seal(publication, capsule),
        "work_import_contract_mismatch",
    )


def _reject_import(
    tmp_path: Path, root: Path, operation: str, change: Callable[[], None], code: str
) -> None:
    if operation == "plan":
        # Even two identical cold copies cannot justify the initial plan.
        change()
    permit = _published_copies(tmp_path, root)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    approved = None
    expected_records: list[tuple[object, ...]] = []
    if operation != "plan":
        # At recheck, require the specific refusal before a stale-plan error.
        approved = project.plan()
        if operation == "recover":
            receipt = attempt.start(approved)
            expected_records = _records(attempt.host)
            (row,) = expected_records
            assert row[-1] == receipt.verification_hash
        change()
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
    with pytest.raises(MaintenanceError, match=f"^{code}$"):
        if approved is None:
            project.plan()
        elif operation == "apply":
            project.apply(approved)
        elif operation == "recover":
            attempt.recover(approved)
        else:
            attempt.start(approved)
    assert stores() == before
    assert _records(_host(office)) == expected_records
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


def _tool_ref_capsule(publication: _Publication) -> JsonObject:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    contract = capsule["execution_contract"]
    intent = contract["assignment_intent"]
    tool = {"id": "reader", "optional": True}
    start["assignment"]["workspace_access"] = {"tool_refs": [tool]}
    for view in (capsule, contract, intent):
        view["workspace_access"]["tools"] = [tool.copy()]
    contract["assignment_intent_checksum"] = fingerprint(intent)
    return capsule


def test_signed_workspace_access_must_match_normalized_intent(
    tmp_path: Path, publication: _Publication
) -> None:
    """A legacy alias normalizes to the same list, including nested types."""
    capsule = _tool_ref_capsule(publication)
    contract = capsule["execution_contract"]
    intent = contract["assignment_intent"]
    for view in (capsule, contract):
        view["workspace_access"]["tools"] = [{"id": "reader", "optional": 1}]
    assert contract["workspace_access"] == intent["workspace_access"]
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("operation", ["plan", "apply", "start", "recover"])
@pytest.mark.parametrize("missing", ["assignment", "id", "run_id"])
def test_capsule_requires_explicit_assignment_identity(
    tmp_path: Path, publication: _Publication, operation: str, missing: str
) -> None:
    capsule = yaml.safe_load(publication[1]["capsule_text"])
    if missing == "assignment":
        del capsule["assignment"]
    else:
        del capsule["assignment"][missing]
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize("operation", ["plan", "apply", "start", "recover"])
@pytest.mark.parametrize("change", ["tools", "nested-type"])
def test_capsule_access_must_match_signed_request(
    tmp_path: Path, publication: _Publication, operation: str, change: str
) -> None:
    if change == "tools":
        capsule = yaml.safe_load(publication[1]["capsule_text"])
        capsule["workspace_access"]["tools"] = ["different"]
    else:
        capsule = _tool_ref_capsule(publication)
        access = capsule["workspace_access"]
        access["tools"][0]["optional"] = 1
        signed = capsule["execution_contract"]["workspace_access"]
        assert access == signed
        assert fingerprint(access) != fingerprint(signed)
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize("change", ["null", "duplicate", "output-type"])
def test_inconsistent_capsule_copies(
    tmp_path: Path, publication: _Publication, change: str
) -> None:
    capsule = _tool_ref_capsule(publication)
    if change == "null":
        capsule["workspace_access"] = None
    elif change == "duplicate":
        capsule["workspace_access"]["tools"] *= 2
    else:
        capsule["outputs"]["required_outputs"][0]["required"] = 1
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("owner", ["assignment", "capsule"])
def test_context_id_must_match_work_state(
    tmp_path: Path, publication: _Publication, owner: str
) -> None:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    if owner == "assignment":
        start["assignment"]["context_id"] = "other-capsule"
    else:
        capsule["capsule"]["id"] = "other-capsule"
        capsule["execution_contract"]["identity"]["context_id"] = "other-capsule"
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("case", ["exact", "exact-alias", "access-missing", "legacy"])
def test_published_capsule_replays_on_host(
    tmp_path: Path, publication: _Publication, case: str
) -> None:
    if case in ("exact-alias", "legacy"):
        capsule = _tool_ref_capsule(publication)
    else:
        capsule = yaml.safe_load(publication[1]["capsule_text"])
    if case == "access-missing":
        del capsule["workspace_access"]
    elif case == "legacy":
        access = publication[1]["assignment"]["workspace_access"]
        access["tools"] = access["tool_refs"]
        publication[1]["assignment"]["context_id"] = capsule["capsule"]["id"]
        del capsule["assignment"]["path"]
        del capsule["outputs"]
    _seal(publication, capsule)
    _replay_publication(tmp_path, publication, via_host=True)


def test_unpinned_worker_capsule_remains_file_only(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/contexts/assignment-capsules/task.capsule.yaml",
            capsule={"assignment_id": "task"},
        )
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    receipt = attempt.start(plan)
    assert attempt.recover(plan) == project.inspect(plan) == receipt
    proof = receipt.proof(EntityKey("assignment", "task"))
    assert "process_execution" not in _reopen(permit).imported_record(proof)


def test_capsule_resource_ids_must_be_strings(
    tmp_path: Path, publication: _Publication
) -> None:
    _, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    capsule["context"]["selected_resource_ids"] = [1]
    capsule["execution_contract"]["resources"]["selected_ids"] = [True]
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("operation", ["plan", "apply", "start"])
def test_run_selection_must_match_capsule(
    tmp_path: Path, publication: _Publication, operation: str
) -> None:
    _, start = publication
    assert "selected_resource_ids" not in start["assignment"]["process_execution"]
    run = start["run"]["process_execution"]
    assert "extra" not in run["selected_resource_ids"]
    run["selected_resource_ids"] = [*run["selected_resource_ids"], "extra"]
    _reject(tmp_path, publication, operation)


def _resource_capsule(
    publication: _Publication, ids: list[str] | None = None
) -> JsonObject:
    root, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    if ids is None:
        ids = ["052", "52"]
    start["run"]["process_execution"]["selected_resource_ids"] = ids
    capsule["process_execution"]["selected_resource_ids"] = ids
    capsule["context"]["selected_resource_ids"] = ids
    bindings = build_resource_bindings(root, None, ContextContractInputs(), ids)
    if len(ids) > 64:
        assert bindings["status"] == "unavailable"
        assert bindings["reason"] == "resource_scope_invalid"
        assert bindings["resources"] == []
    else:
        assert [row["id"] for row in bindings["resources"]] == ids
    capsule["resource_bindings"] = bindings
    capsule["execution_contract"]["resources"].update(
        selected_ids=ids, bindings_checksum=fingerprint(bindings)
    )
    return capsule


@pytest.mark.parametrize("operation", ["plan", "apply", "start", "recover"])
def test_empty_selection_requires_context(
    tmp_path: Path, publication: _Publication, operation: str
) -> None:
    capsule = _resource_capsule(publication, [])
    if operation != "plan":
        # Approve the same empty selection before removing just its context.
        _seal(publication, capsule)
    del capsule["context"]
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize("empty_map", [False, True])
def test_empty_selection_requires_explicit_list(
    tmp_path: Path, publication: _Publication, empty_map: bool
) -> None:
    capsule = _resource_capsule(publication, [])
    if empty_map:
        capsule["context"] = {}
    else:
        del capsule["context"]["selected_resource_ids"]
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("version", [None, True, 1.0, 2])
def test_pinned_capsule_requires_v1_envelope(
    tmp_path: Path, publication: _Publication, version: object
) -> None:
    capsule = _resource_capsule(publication, [])
    if version is None:
        del capsule["schema_version"]
    else:
        capsule["schema_version"] = version
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("status", [None, "unknown", []])
def test_snapshot_requires_creation_status(
    tmp_path: Path, publication: _Publication, status: object
) -> None:
    capsule = _resource_capsule(publication, [])
    snapshot = capsule["context_snapshot"]
    if status is None:
        del snapshot["freshness_at_creation"]
    else:
        snapshot["freshness_at_creation"] = status
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize(
    ("status", "copy_id"),
    [
        ("fresh", True),
        ("fresh", False),
        ("fresh_with_updates", True),
        ("stale", True),
        ("broken", True),
    ],
)
def test_empty_selection_replays_with_recorded_freshness(
    tmp_path: Path, publication: _Publication, status: str, copy_id: bool
) -> None:
    capsule = _resource_capsule(publication, [])
    capsule["context_snapshot"]["freshness_at_creation"] = status
    if not copy_id:
        del capsule["context"]["snapshot_id"]
    _seal(publication, capsule)
    _replay_publication(tmp_path, publication, via_host=True)


@pytest.mark.parametrize("operation", ["plan", "apply", "start"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("snapshot_id", "ctx-other"), ("snapshot_checksum", fingerprint("other"))],
)
def test_capsule_pin_must_identify_the_signed_snapshot(
    tmp_path: Path, publication: _Publication, operation: str, field: str, value: str
) -> None:
    capsule = yaml.safe_load(publication[1]["capsule_text"])
    capsule["process_execution"][field] = value
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("process_execution", "snapshot_id", True),
        ("process_execution", "snapshot_checksum", None),
        ("context", "snapshot_id", "ctx-other"),
        ("capsule", "snapshot_checksum", "0" * 64),
        ("assignment", "run_id", "other-run"),
        ("assignment", "id", "other-task"),
        ("assignment", "path", ".pf/assignments/other-task.yaml"),
    ],
)
def test_inconsistent_capsule_provenance(
    tmp_path: Path, publication: _Publication, section: str, field: str, value: object
) -> None:
    capsule = yaml.safe_load(publication[1]["capsule_text"])
    capsule[section][field] = value
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("operation", ["plan", "apply", "start"])
@pytest.mark.parametrize("version", [99, True, 1.0, "1", None])
def test_signed_bindings_require_a_supported_version(
    tmp_path: Path, publication: _Publication, operation: str, version: object
) -> None:
    capsule = _resource_capsule(publication)
    bindings = capsule["resource_bindings"]
    if version is None:
        del bindings["schema_version"]
    else:
        bindings["schema_version"] = version
    resources = capsule["execution_contract"]["resources"]
    resources["bindings_checksum"] = fingerprint(bindings)
    _reject(tmp_path, publication, operation, capsule)


@pytest.mark.parametrize("count", [64, 65])
def test_archived_selection_survives_the_capture_limit(
    tmp_path: Path, publication: _Publication, count: int
) -> None:
    capsule = _resource_capsule(publication, [f"id-{i:02}" for i in range(count)])
    _seal(publication, capsule)
    _replay_publication(tmp_path, publication, via_host=True)


@pytest.mark.parametrize(
    ("count", "change"),
    [(64, "missing"), (65, "version"), (65, "reason"), (65, "pin"), (65, "duplicate")],
)
def test_unavailable_resources_still_require_exact_evidence(
    tmp_path: Path, publication: _Publication, count: int, change: str
) -> None:
    ids = [f"id-{i:02}" for i in range(count)]
    if change == "duplicate":
        ids[-1] = ids[0]
    capsule = _resource_capsule(publication, ids)
    bindings = capsule["resource_bindings"]
    if change == "missing":
        del capsule["resource_bindings"]
    elif change == "version":
        bindings["schema_version"] = True
    elif change == "reason":
        del bindings["reason"]
    elif change == "pin":
        capsule["process_execution"]["selected_resource_ids"] = ids[:-1]
    resources = capsule["execution_contract"]["resources"]
    resources["bindings_checksum"] = fingerprint(capsule.get("resource_bindings"))
    _reject(tmp_path, publication, "plan", capsule)


def test_previous_snapshot_remains_pinned_after_refresh(
    tmp_path: Path, publication: _Publication
) -> None:
    root, start = publication
    capsule = yaml.safe_load(start["capsule_text"])
    current = root / ".pf/contexts/project-context.snapshot.yaml"
    snapshot = capsule["context_snapshot"]
    archive = current.parent / "project-context.snapshots" / f"{snapshot['id']}.yaml"
    original = archive.read_bytes()
    assert original == current.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    assert snapshot["sha256"] == "sha256:" + digest
    capsule["capsule"]["snapshot_checksum"] = digest
    del capsule["context"]["snapshot_id"]
    _seal(publication, capsule)
    _write(current, snapshot={"id": "new-generation"})
    _replay_publication(tmp_path, publication, via_host=True)
    assert archive.read_bytes() == original


@pytest.mark.parametrize(
    ("owner", "ids"),
    [
        ("run", ["052", "52", "052"]),
        ("capsule", ["052", "52", "52"]),
        ("capsule", ["052", "other"]),
        ("capsule", ["052", 52]),
        ("capsule", None),
    ],
    ids=["run-duplicate", "capsule-duplicate", "different", "non-string", "null"],
)
def test_invalid_resource_pin(
    tmp_path: Path, publication: _Publication, owner: str, ids: object
) -> None:
    capsule = _resource_capsule(publication)
    target = publication[1]["run"] if owner == "run" else capsule
    target["process_execution"]["selected_resource_ids"] = ids
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("change", ["different", "duplicate", "null"])
def test_signed_bindings_must_match_selection(
    tmp_path: Path, publication: _Publication, change: str
) -> None:
    capsule = _resource_capsule(publication)
    bindings = capsule["resource_bindings"]
    rows = bindings["resources"]
    if change == "different":
        rows[0]["id"] = "other"
    elif change == "duplicate":
        rows.append(rows[0].copy())
    else:
        bindings["resources"] = None
    resources = capsule["execution_contract"]["resources"]
    resources["bindings_checksum"] = fingerprint(bindings)
    _reject(tmp_path, publication, "plan", capsule)


@pytest.mark.parametrize("via_host", [False, True])
def test_overlap_diagnostics_and_optional_pin_ids_allow_replay(
    tmp_path: Path, publication: _Publication, via_host: bool
) -> None:
    _, start = publication
    capsule = _resource_capsule(publication)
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
    if via_host:
        task["selected_resource_ids"] = run["selected_resource_ids"]
    else:
        assert "selected_resource_ids" not in task
    _seal(publication, capsule)
    _replay_publication(tmp_path, publication, via_host)


@pytest.mark.parametrize("order", ["declaration", "bindings", "omitted"])
def test_legacy_resource_pins_allow_replay(
    tmp_path: Path, publication: _Publication, order: str
) -> None:
    capsule = _resource_capsule(publication)
    run = publication[1]["run"]["process_execution"]
    if order == "omitted":
        del run["selected_resource_ids"]
        del capsule["process_execution"]["selected_resource_ids"]
    else:
        run["selected_resource_ids"] = ["52", "052"]
        if order == "declaration":
            capsule["process_execution"]["selected_resource_ids"] = ["52", "052"]
        else:
            bindings = capsule["resource_bindings"]
            bindings["resources"].reverse()
            resources = capsule["execution_contract"]["resources"]
            resources["bindings_checksum"] = fingerprint(bindings)
    _seal(publication, capsule)
    _replay_publication(tmp_path, publication, via_host=True)


def _replay_publication(
    tmp_path: Path, publication: _Publication, via_host: bool
) -> None:
    root, start = publication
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


@pytest.fixture(scope="module")
def cancelled() -> Iterator[tuple[Path, str, str]]:
    import processforge as core
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.work.continuation import ContinuationService

    with fixture() as (workplace, original, started):
        for name in ("1", "42", "052", "proof.md"):
            (original / name).write_bytes(name.encode())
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
        yield original, started["run_id"], task


@pytest.fixture
def cancellation(tmp_path: Path, cancelled: tuple[Path, str, str]) -> _Cancellation:
    original, run_id, task = cancelled
    project = tmp_path / "source"
    shutil.copytree(original, project)
    folder = project / ".pf/runs" / run_id
    path = folder / f"cancellation-{task}.yaml"
    assignment = project / ".pf/assignments" / f"{task}.yaml"
    return project, path, assignment


def _cancellation_evidence(
    cancellation: _Cancellation, evidence: str
) -> Callable[[str], None]:
    """Seal the parsed intent and allow changing only the result's YAML list."""
    from processforge_core.process_execution import canonical_fingerprint
    from processforge_core.work.cancellation_replay import cancellation_result

    _, path, assignment = cancellation
    intent = yaml.safe_load(path.read_bytes())
    current = yaml.safe_load(assignment.read_bytes())
    assert current["result"] == cancellation_result(intent)
    intent.pop("checksum")
    intent["evidence"] = yaml.safe_load(evidence)
    intent["checksum"] = canonical_fingerprint(intent)
    # Insert literal YAML into these two slots only. A dump would lose 052.
    intent["evidence"] = current["result"]["artifacts"] = "__paths__"
    raw_intent = json.dumps(intent).replace('"__paths__"', evidence)
    path.write_text(raw_intent, encoding="utf-8")
    path.with_suffix(".applied.json").write_text(
        json.dumps({"status": "applied", "checksum": intent["checksum"]}),
        encoding="utf-8",
    )
    saved = yaml.safe_load(path.read_bytes())
    checksum = saved.pop("checksum")
    assert checksum == canonical_fingerprint(saved)
    expected = cancellation_result(saved)

    def publish(artifacts: str) -> None:
        raw = json.dumps(current).replace('"__paths__"', artifacts)
        assignment.write_text(raw, encoding="utf-8")
        assert yaml.safe_load(assignment.read_bytes())["result"] == expected

    publish(evidence)
    return publish


def test_cancellation_result_keeps_evidence_types(
    tmp_path: Path, cancellation: _Cancellation
) -> None:
    """A plain numeric artifact path cannot also stand for a boolean."""
    project, _, _ = cancellation
    publish = _cancellation_evidence(cancellation, "[true]")
    publish("[1]")
    permit = _published_copies(tmp_path, project)
    with pytest.raises(MaintenanceError, match="^work_import_invalid_catalog$"):
        ProjectWorkImport(lambda: permit).plan()


@pytest.mark.parametrize(
    ("operation", "evidence", "artifacts"),
    [
        ("plan", "[42]", "[052]"),
        ("plan", "[052]", "[42]"),
        ("apply", "[42, 052]", "[052, 42]"),
        ("start", "[42, 052]", "[42, 42]"),
    ],
    ids=["decimal", "octal", "swap-on-apply", "second-on-start"],
)
def test_cancellation_rejects_another_numeric_path(
    tmp_path: Path,
    cancellation: _Cancellation,
    operation: str,
    evidence: str,
    artifacts: str,
) -> None:
    parsed = yaml.safe_load(evidence)
    assert fingerprint(parsed) == fingerprint(yaml.safe_load(artifacts))
    publish = _cancellation_evidence(cancellation, evidence)
    _reject_import(
        tmp_path,
        cancellation[0],
        operation,
        lambda: publish(artifacts),
        "work_import_invalid_catalog",
    )


@pytest.mark.parametrize(
    ("evidence", "paths"),
    [
        ("[42, 052, 42]", ["42", "052", "42"]),
        ('["052", "proof.md"]', ["052", "proof.md"]),
        ("[]", []),
    ],
    ids=["numeric", "strings", "empty"],
)
def test_cancellation_replays_exact_paths(
    tmp_path: Path, cancellation: _Cancellation, evidence: str, paths: list[str]
) -> None:
    _cancellation_evidence(cancellation, evidence)
    root, _, assignment = cancellation
    permit = _published_copies(tmp_path, root)
    attempt = _attempt(tmp_path, permit)
    project = ProjectWorkImport(attempt.verify)
    plan = project.plan()
    receipt = attempt.start(plan)
    assert attempt.recover(plan) == project.inspect(plan) == receipt
    repo = _reopen(permit)
    task = assignment.stem
    refs = repo.imported_artifacts(receipt.artifact_proof("assignment", task))
    assert [ref for ref in refs if ref.slot.startswith("/result/artifacts/")] == [
        ArtifactRef(f"/result/artifacts/{i}", path) for i, path in enumerate(paths)
    ]
    body = repo.imported_record(receipt.proof(EntityKey("assignment", task)))
    parsed = yaml.safe_load(evidence)
    assert fingerprint(body["result"]["artifacts"]) == fingerprint(parsed)
