"""Read complete Run and assignment values from an isolated Work rehearsal."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from processforge_core.database import Database
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
)
from processforge_core.work.mutation_codec import encode
from processforge_core.work.mutation_model import EntityKey, MutationError
from processforge_core.work.repository import SqlWorkRepository
from tests.work.test_catalog_import import (
    _TASK,
    _database,
    _disconnect_sources,
    _kit,
    _path,
)
from tests.work.test_work_repository import ObservedDriver

_TASK_KEY = EntityKey("assignment", "task")
_RUN_KEY = EntityKey("run", "closed")
_INSTALLER = EntityKey("assignment", "first-assignment")


def _extend(permit: WorkImportPermit, path: str, **fields: object) -> dict[str, Any]:
    """Update a JSON fixture and its cold copy before the first inventory."""
    data = json.loads((permit.project / path).read_bytes())
    data.update(fields)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    for root in (permit.project, permit.backup):
        (root / path).write_bytes(raw)
    return data


def _reopen(permit: WorkImportPermit) -> SqlWorkRepository:
    return SqlWorkRepository(_database(_path(permit), permit.binding), permit.binding)


def test_full_values_survive_without_either_yaml_tree(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    run_path = ".pf/runs/closed/run.yaml"
    run = _extend(
        permit,
        run_path,
        objective="Проверка переноса",
        parameters={"targets": ["α", "β"], "options": {"retry": False}},
        future_run=[{"note": "résumé\n行", "weight": 0.125}],
    )
    task = _extend(
        permit,
        _TASK,
        objective="Сверить результат",
        scope={
            "allowed_actions": ["read", "write_product"],
            "allowed_files": ["src/**"],
            "allowed_read_files": ["docs/**"],
            "forbidden_files": ["src/private/**"],
            "ownership": {"owner_id": "author", "writer": True},
        },
        dependencies={"blocked_by": ["first-assignment"], "blocks": []},
        iterations=[{"id": 1, "notes": ["начало", "итог"]}],
        stage="review",
        stage_status="in_progress",
        stage_history=[{"stage": "build", "evidence": [{"status": "passed"}]}],
        result={"status": "pending", "artifacts": []},
        future_task={"values": [True, 1, 1.0, None, 2**53 + 1, "001"]},
    )
    paths = {
        _RUN_KEY: run_path,
        EntityKey("run", "empty"): ".pf/runs/empty/run.yaml",
        _TASK_KEY: _TASK,
        _INSTALLER: ".pf/assignments/first-assignment.yaml",
    }
    sources = {key: (permit.project / path).read_bytes() for key, path in paths.items()}
    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    _disconnect_sources(permit)
    repo = _reopen(permit)

    for key, raw in sources.items():
        expected = json.loads(raw)
        proof = receipt.proof(key)
        assert proof.key == key and proof.binding == permit.binding
        assert proof.descriptor == receipt.plan.descriptor
        assert proof.manifest == receipt.plan.manifest
        assert proof.verification_hash == receipt.verification_hash
        restored = repo.imported_record(proof)
        assert isinstance(restored, dict)
        assert restored == expected
        (event,) = repo.history(key).records
        assert json.loads(event.body.body) == {
            "path": paths[key].removeprefix(".pf/"),
            "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "run_id": expected.get("run_id"),
        }

    assignments = {item.key: item for item in repo.active_work().assignments}
    assert assignments[_INSTALLER].memberships == ()
    assert "run_id" not in assignments[_INSTALLER].metadata
    assert "scope" not in assignments[_TASK_KEY].metadata
    members = assignments[_TASK_KEY].memberships
    assert [(m.ordinal, m.payload) for m in members] == list(enumerate(run["tasks"]))
    for missing in (
        EntityKey("run", "project-onboarding-project"),
        EntityKey("run", "task"),
        EntityKey("assignment", "missing"),
    ):
        with pytest.raises(MutationError):
            receipt.proof(missing)

    task_proof = receipt.proof(_TASK_KEY)
    value = repo.imported_record(task_proof)
    flag, count, ratio, *_ = value["future_task"]["values"]
    assert flag is True and type(count) is int and type(ratio) is float
    value["status"] = "done"
    value["scope"]["allowed_files"].append("other/**")
    value["stage_history"].clear()
    assert repo.imported_record(task_proof) == task
    run_proof = receipt.proof(_RUN_KEY)
    repo.imported_record(run_proof)["tasks"][0]["status"] = "open"
    assert repo.imported_record(run_proof) == run


def test_large_extension_stays_out_of_compact_reads(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    extra = "x" * (2 * 1024**2 + 1)
    task = _extend(permit, _TASK, future_text=extra)
    with pytest.raises(MutationError, match="mutation_codec_invalid"):
        encode({"future_text": extra})
    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    _disconnect_sources(permit)
    driver = ObservedDriver()
    target = _database(_path(permit), permit.binding).target
    repo = SqlWorkRepository(Database(driver, target), permit.binding)
    active = {item.key: item.metadata for item in repo.active_work().assignments}
    assert active[_TASK_KEY] == {"id": "task", "run_id": "closed", "status": "open"}
    assert not any("work_records" in sql.lower() for sql in driver.statements)
    driver.statements.clear()
    assert repo.imported_record(receipt.proof(_TASK_KEY)) == task
    assert any("work_records" in sql.lower() for sql in driver.statements)
    assert not any("work_history" in sql.lower() for sql in driver.statements)
    assert driver.write_count == 0


def test_process_declaration_keeps_version_without_granting_a_pin(
    tmp_path: Path,
) -> None:
    permit = _kit(tmp_path)
    process = {"id": "declared-example", "version": "2.3.0", "extra": [1.25]}
    task = _extend(permit, _TASK, process=process)
    job = ProjectWorkImport(lambda: permit)
    receipt = job.apply(job.plan())
    _disconnect_sources(permit)
    repo = _reopen(permit)
    active = {item.key: item for item in repo.active_work().assignments}
    assert active[_TASK_KEY].metadata["process"] == process["id"]
    assert active[_TASK_KEY].pin is None
    assert repo.imported_record(receipt.proof(_TASK_KEY)) == task


@pytest.mark.parametrize(
    "process",
    [{"id": "missing-version"}, {"id": 42, "version": "1"}, {"id": "p", "version": 1}],
)
def test_invalid_process_declaration_stops_planning(
    tmp_path: Path, process: dict[str, object]
) -> None:
    permit = _kit(tmp_path)
    _extend(permit, _TASK, process=process)
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        ProjectWorkImport(lambda: permit).plan()


@pytest.mark.parametrize("large", [False, True])
def test_membership_extension_must_also_fit_compact_index(
    tmp_path: Path, large: bool
) -> None:
    """Decline the entire import instead of dropping a field from a membership."""
    permit = _kit(tmp_path)
    path = ".pf/runs/closed/run.yaml"
    tasks = json.loads((permit.project / path).read_bytes())["tasks"]
    tasks[0]["weight"] = "x" * (2 * 1024**2 + 1) if large else 0.125
    _extend(permit, path, tasks=tasks)
    before = _path(permit).read_bytes()
    with pytest.raises(MaintenanceError, match="mutation_codec_invalid"):
        ProjectWorkImport(lambda: permit).plan()
    assert _path(permit).read_bytes() == before


def test_unsupported_extension_stops_planning_before_writes(tmp_path: Path) -> None:
    permit = _kit(tmp_path)
    task = json.loads((permit.project / _TASK).read_bytes())
    job = ProjectWorkImport(lambda: permit)
    before = _path(permit).read_bytes()

    def set_extension(value: str | bytes) -> None:
        raw = yaml.safe_dump({**task, "future": {"data": value}}).encode("utf-8")
        for root in (permit.project, permit.backup):
            (root / _TASK).write_bytes(raw)

    set_extension("private-value")
    assert job.plan().entities == 4
    set_extension(b"private-value")
    with pytest.raises(MaintenanceError) as failure:
        job.plan()
    assert "private-value" not in str(failure.value)
    assert str(tmp_path) not in str(failure.value)
    assert _path(permit).read_bytes() == before
