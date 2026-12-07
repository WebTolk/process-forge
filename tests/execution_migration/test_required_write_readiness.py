"""Ordinary entrypoints refuse legacy writes before cleanup, locks or spawn."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import processforge as core
import pytest

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.database import SQLiteDriver
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.storage_migration import StorageMigrationService

from .test_automatic import legacy_root as legacy_root


@pytest.fixture
def old_project(legacy_root: Path) -> Path:
    project = legacy_root / "project"
    flow = project / ".pf"
    write_yaml_file(flow / "process-forge.yaml", {"project": {"id": "old-project"}})
    write_yaml_file(
        flow / "assignments/task.yaml",
        {"id": "task", "run_id": "run", "status": "running"},
    )
    status = flow / "runtime/agent-runs/run/task/status.json"
    status.parent.mkdir(parents=True)
    status.write_text(
        json.dumps({"status": "prepared", "attempt": 1, "pid": None}),
        encoding="utf-8",
    )
    scratch = flow / "tmp/old-attempt/evidence.txt"
    scratch.parent.mkdir(parents=True)
    scratch.write_text("Keep original attempt evidence.\n", encoding="utf-8")
    return project


def files(project: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}


def forbidden(*_args: Any, **_kwargs: Any) -> Any:
    pytest.fail("ordinary mutation reached before SQL readiness")


@pytest.mark.parametrize("project_mode", ["organized", "inherit"])
def test_required_forge_refuses_work_before_storage_or_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_mode: str
) -> None:
    from processforge_core.maintenance import first_write
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )
    from processforge_core.work.continuation import ContinuationService

    project = tmp_path / "project"
    workplace = tmp_path / "workplace"
    write_yaml_file(
        project / ".pf/process-forge.yaml",
        {"project": {"id": "owner-test"}, "coordination": {"mode": project_mode}},
    )
    write_yaml_file(
        workplace / "workplace.yaml",
        {
            "coordination": {
                "default_project_mode": "organized",
                "director_enabled": False,
            }
        },
    )
    state = ProjectCoordinationStateService()
    for path in state.director_office_paths(workplace).values():
        path.mkdir(parents=True, exist_ok=True)
    assert state.effective_project_coordination(project, str(workplace))[
        "director_office_exists"
    ]
    before = files(project)
    monkeypatch.setattr(first_write, "ensure_execution_storage_ready", forbidden)
    service = ProcessExecutionService(project, workplace, core)
    continuation = ContinuationService(project, workplace, core)
    results = [
        service.start(objective="Require the project's Forge"),
        service.transition(outcome="completed", run_id="run", assignment_id="task"),
        continuation.request("resume", continuation_id="previous"),
        continuation.request(
            "cancel_work",
            run_id="run",
            assignment_id="task",
            context_id="task-capsule",
            capsule_checksum="sha256:" + "a" * 64,
            reason="test",
            apply=True,
        ),
    ]
    assert all(
        result["reason"] == "forge_runtime_required_but_unavailable"
        for result in results
    )
    assert files(project) == before


@pytest.mark.parametrize(
    "operation",
    ["start", "transition", "continuation-create", "continuation-resume", "cancel"],
)
def test_work_mutation_rechecks_owner_after_waiting_for_workplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from processforge_core.maintenance import first_write, fresh_project
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )
    from processforge_core.runtime.execution_admission import ExecutionAdmission
    from processforge_core.work.continuation import ContinuationService

    project = tmp_path / "project"
    project.mkdir()
    assert fresh_project.create_project_storage_root(project)
    write_yaml_file(
        project / ".pf/process-forge.yaml",
        {"project": {"id": "owner-test"}, "coordination": {"mode": "inherit"}},
    )
    workplace = tmp_path / "workplace"
    write_yaml_file(
        workplace / "workplace.yaml",
        {"coordination": {"default_project_mode": "simple", "director_enabled": False}},
    )
    state = ProjectCoordinationStateService()
    for path in state.director_office_paths(workplace).values():
        path.mkdir(parents=True, exist_ok=True)
    assert (
        state.effective_project_coordination(project, str(workplace))["effective_mode"]
        == "simple"
    )
    flow = project / ".pf"
    for relative in (
        "runs/run/run.yaml",
        "runs/run/completion-intent.yaml",
        "assignments/task.yaml",
        "contexts/continuations/previous.yaml",
    ):
        write_yaml_file(flow / relative, {"untouched": relative})
    before = files(project)
    monkeypatch.setattr(first_write, "ensure_execution_storage_ready", forbidden)

    service = ProcessExecutionService(project, workplace, core)
    continuation = ContinuationService(project, workplace, core)
    binding = {"run_id": "run", "assignment_id": "task", "context_id": "task-capsule"}
    calls = {
        "start": lambda: service.start(objective="Owner changed during the request"),
        "transition": lambda: service.transition(outcome="completed", **binding),
        "continuation-create": lambda: continuation.request(
            "create", continuation_id="new", **binding, apply=True
        ),
        "continuation-resume": lambda: continuation.request(
            "resume", continuation_id="previous"
        ),
        "cancel": lambda: continuation.request(
            "cancel_work",
            **binding,
            capsule_checksum="sha256:" + "a" * 64,
            reason="test",
            apply=True,
        ),
    }

    waiting = threading.Event()
    owner_thread = threading.get_ident()
    gate_path = workplace / "runtime/pf-runtime/execution-admission"
    real_gate = ExecutionAdmission._gate

    def observe_gate(admission, path, deadline):
        if path == gate_path and threading.get_ident() != owner_thread:
            waiting.set()
        return real_gate(admission, path, deadline)

    monkeypatch.setattr(ExecutionAdmission, "_gate", observe_gate)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ExecutionAdmission().workplace(workplace):
            requested = pool.submit(calls[operation])
            assert waiting.wait(5)
            state.update_workplace_coordination(
                workplace,
                lambda config: config.update(default_project_mode="organized"),
            )
        result = requested.result(timeout=10)

    assert result["reason"] == "forge_runtime_required_but_unavailable"
    after = files(project)
    assert {path: after[path] for path in before} == before
    assert not [
        path for path in after.keys() - before.keys() if path.parent != flow / "runtime"
    ]


@pytest.mark.parametrize(
    "operation",
    [
        "prepare",
        "start",
        "work-start",
        "transition",
        "continuation-create",
        "continuation-resume",
    ],
)
def test_legacy_refusal_precedes_all_ordinary_mutation(
    old_project: Path,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = files(old_project)
    for name in (
        "_retry_pending",
        "_retry_refuse_pending",
        "_finalize_worker_scratch",
        "prepare_worker_run",
        "_legacy_worker_run_start",
        "registry_file_lock",
    ):
        monkeypatch.setattr(core, name, forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(SQLiteDriver, "_connect", forbidden)
    if operation in {"prepare", "start"}:
        args = argparse.Namespace(project_root=str(old_project), task="task")
        assert getattr(core, "command_worker_run_" + operation)(args) == 1
        assert capsys.readouterr().out.strip() == "FAIL: storage_migration_required"
    elif operation.startswith("continuation-"):
        from processforge_core.work.continuation import ContinuationService

        arguments: dict[str, Any] = {"continuation_id": "old-work"}
        if operation == "continuation-create":
            arguments.update(
                run_id="run",
                assignment_id="task",
                context_id="task-capsule",
                apply=True,
            )
        result = ContinuationService(old_project, None, core).request(
            operation.removeprefix("continuation-"), **arguments
        )
        assert result["action"] == "blocked"
        assert result["reason"] == "storage_migration_required"
    else:
        service = core.process_execution_service(old_project)
        result = (
            service.start(objective="Require migration")
            if operation == "work-start"
            else service.transition(
                outcome="completed", run_id="run", assignment_id="task"
            )
        )
        assert result["action"] == "blocked"
        assert result["reason"] == "storage_migration_required"
    assert all(path.read_bytes() == content for path, content in before.items())
    after = files(old_project)
    # Physical admission may establish its persistent lock inode; it conveys no
    # storage identity, no migration approval and no permission to launch.
    assert set(after) - set(before) <= {
        old_project / ".pf/runtime/.execution-admission.lock.guard",
        old_project / ".pf/runtime/.storage-identity.lock.guard",
    }
    assert not (old_project / ".pf/data").exists()


@pytest.mark.parametrize("operation", ["prepare", "start", "work-start", "transition"])
def test_actual_cli_refuses_unmigrated_project_without_private_paths(
    old_project: Path, operation: str
) -> None:
    source = Path(core.__file__).resolve().parents[1]
    before = files(old_project)
    arguments = (
        ["worker-run", operation, "--task", "task"]
        if operation in {"prepare", "start"}
        else ["work-start", "--objective", "Require migration", "--json"]
        if operation == "work-start"
        else [
            "work-transition",
            "--run",
            "run",
            "--assignment",
            "task",
            "--outcome",
            "completed",
            "--json",
        ]
    )
    child = subprocess.run(
        [
            sys.executable,
            "-B",
            str(source / "tools/processforge.py"),
            *arguments,
            "--project-root",
            str(old_project),
        ],
        cwd=source,
        env={
            **os.environ,
            "LOCALAPPDATA": str(old_project.parent / "device"),
            "XDG_CONFIG_HOME": str(old_project.parent / "device"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert child.returncode == 1, child.stdout + child.stderr
    assert not child.stderr
    assert "storage_migration_required" in child.stdout
    assert str(old_project) not in child.stdout
    assert all(path.read_bytes() == content for path, content in before.items())
    assert not (old_project / ".pf/data").exists()


def test_ordinary_write_never_invokes_legacy_migration(
    old_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        StorageMigrationService,
        "ensure_ready",
        forbidden,
    )
    before = files(old_project)
    with pytest.raises(MaintenanceError, match="^storage_migration_required$"):
        core._storage_first_write(old_project)
    assert files(old_project) == before


def test_storage_io_failure_has_typed_path_free_boundary(
    old_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from processforge_core.maintenance import first_write

    failure = PermissionError("private storage path")

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    monkeypatch.setattr(first_write, "select_execution_storage", unreadable)
    with pytest.raises(MaintenanceError, match="^storage_activity_unknown$") as result:
        core._storage_first_write(old_project)
    assert result.value.__cause__ is failure
    assert "private" not in str(result.value)


def test_unexpected_storage_failure_propagates_without_retry(
    old_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from processforge_core.maintenance import first_write

    failure = RuntimeError("programming defect")
    calls = []

    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        calls.append(1)
        raise failure

    monkeypatch.setattr(first_write, "select_execution_storage", unexpected)
    with pytest.raises(RuntimeError) as result:
        core._storage_first_write(old_project)
    assert result.value is failure and calls == [1]
