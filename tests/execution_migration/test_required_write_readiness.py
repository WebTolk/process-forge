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
from types import SimpleNamespace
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
    """Provide a legacy project whose execution storage needs migration."""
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
    """Read the exact bytes of each ordinary project file."""
    return {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}


def forbidden(*_args: Any, **_kwargs: Any) -> Any:
    """Fail if ordinary mutation is reached before SQL readiness."""
    pytest.fail("ordinary mutation reached before SQL readiness")


@pytest.mark.parametrize("project_mode", ["organized", "inherit"])
def test_required_forge_refuses_work_before_storage_or_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_mode: str
) -> None:
    """Refuse Work before touching storage or files when forge mode is required."""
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
    assert all(result["project_write_allowed"] is False for result in results)
    assert files(project) == before


@pytest.mark.parametrize(
    ("director_enabled", "rebind", "expected_reason"),
    [
        (False, False, "forge_runtime_required_but_unavailable"),
        (True, False, "work_coordination_owner_changed"),
        (True, True, "work_coordination_owner_changed"),
    ],
)
@pytest.mark.parametrize(
    "operation",
    [
        "start",
        "publications",
        "transition",
        "continuation-create",
        "continuation-resume",
        "cancel",
    ],
)
def test_work_mutation_rechecks_owner_after_waiting_for_workplace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    director_enabled: bool,
    rebind: bool,
    expected_reason: str,
) -> None:
    """Recheck project ownership after waiting for Workplace admission."""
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
    local = flow / "process-forge.local.yaml"
    if rebind:
        write_yaml_file(
            local, {"workplace": {"manifest": str(workplace / "workplace.yaml")}}
        )
        destination = tmp_path / "other-workplace"
        write_yaml_file(
            destination / "workplace.yaml",
            {
                "coordination": {
                    "default_project_mode": "organized",
                    "director_enabled": True,
                }
            },
        )
        for path in state.director_office_paths(destination).values():
            path.mkdir(parents=True, exist_ok=True)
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
    binding: dict[str, Any] = {
        "run_id": "run",
        "assignment_id": "task",
        "context_id": "task-capsule",
    }
    calls = {
        "start": lambda: service.start(objective="Owner changed during the request"),
        "publications": lambda: service.start_publications(apply=True),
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
            if rebind:
                write_yaml_file(
                    local,
                    {"workplace": {"manifest": str(destination / "workplace.yaml")}},
                )
                before[local] = local.read_bytes()
            else:
                state.update_workplace_coordination(
                    workplace,
                    lambda config: config.update(
                        default_project_mode="organized",
                        director_enabled=director_enabled,
                    ),
                )
        result = requested.result(timeout=10)

    assert result["reason"] == expected_reason
    assert result["project_write_allowed"] is False
    after = files(project)
    assert {path: after[path] for path in before} == before
    assert not [
        path for path in after.keys() - before.keys() if path.parent != flow / "runtime"
    ]


@pytest.mark.parametrize("flow_style", [False, True])
@pytest.mark.parametrize("base", ["absolute", "project", "local_config"])
def test_work_admission_uses_the_declared_project_workplace(
    tmp_path: Path, flow_style: bool, base: str
) -> None:
    """Use the Workplace declared by the project for Work admission."""
    from processforge_core.project.coordination_state import (
        ProjectCoordinationStateService,
    )
    from processforge_core.project.metadata import ProjectMetadataReader
    from processforge_core.project.snapshot_sources import ProjectSnapshotSourcesReader

    project = tmp_path / "project"
    local = project / ".pf/process-forge.local.yaml"
    local.parent.mkdir(parents=True)
    workplace = tmp_path / "workplace"
    manifest = workplace / "workplace.yaml"
    write_yaml_file(manifest, {"coordination": {"default_project_mode": "simple"}})
    write_yaml_file(workplace / "registries/tools.yaml", {"tools": []})
    reference = {
        "absolute": manifest.as_posix(),
        "project": "../workplace/workplace.yaml",
        "local_config": "../../workplace/workplace.yaml",
    }[base]
    if base == "project":
        write_yaml_file(project / "workplace/workplace.yaml", {"id": "other-workplace"})
    if flow_style:
        local.write_text(
            json.dumps({"workplace": {"manifest": reference}}), encoding="utf-8"
        )
    else:
        write_yaml_file(local, {"workplace": {"manifest": reference}})

    state = ProjectCoordinationStateService()
    assert ProjectMetadataReader(project).workplace_manifest() == manifest
    assert state.resolve_project_workplace_manifest(project) == manifest
    fingerprints = {
        item["kind"]: item for item in ProjectSnapshotSourcesReader(project).read()
    }
    assert fingerprints["workplace"]["checksum"] != "missing"
    assert fingerprints["workplace-tool-registry"]["checksum"] != "missing"
    with state.mutation_admission(project, workplace):
        assert state.work_write_route(project, workplace, "garage") == ("garage", None)


@pytest.mark.parametrize(
    "structured", [True, False], ids=["workplace", "raw-reference"]
)
def test_legacy_workplace_command_change_expires_public_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, structured: bool
) -> None:
    """Keep the original registry observable when its command changes after upgrade."""
    from smoke_conversation_completeness import pf, setup_basic_project

    device = str(tmp_path / "device")
    monkeypatch.setenv("XDG_CONFIG_HOME", device)
    monkeypatch.setenv("LOCALAPPDATA", device)
    workplace, project = setup_basic_project(tmp_path, "legacy", garage_hooks=False)
    local = project / ".pf/process-forge.local.yaml"
    configuration = core.load_yaml_document(local)
    reference = {"manifest": "../../legacy-workplace/workplace.yaml"}
    configuration.pop("workplace")
    configuration["workplace" if structured else "legacy"] = reference
    write_yaml_file(local, configuration)
    registry = workplace / "registries/tools.yaml"
    tools: dict[str, Any] = {
        "schema_version": 1,
        "tools": [
            {
                "id": "test-runner",
                "name": "Project tests",
                "capability": "quality.tests",
                "command": "python -m pytest",
                "scope": "workplace",
                "status": "optional",
            }
        ],
    }
    write_yaml_file(registry, tools)
    core.write_project_context_snapshot_outputs(project)
    arguments = ("project-context-check", "--project-root", str(project), "--json")
    assert json.loads(pf(*arguments))["status"] == "fresh"

    tools["tools"][0]["command"] = "python -m pytest --strict-markers"
    write_yaml_file(registry, tools)
    checked = json.loads(pf(*arguments))
    assert checked["status"] == "stale"
    assert checked["policy_action"] == "ask_operator"
    assert {
        "reason": "source changed: workplace-tool-registry-registries-tools-yaml"
    } in checked["stale_resources"]
    assert "workplace manifest is reachable" in pf(
        "doctor-project", "--project-root", str(project)
    )


def mcp_work_start(project: Path, workplace: Path) -> dict[str, Any]:
    """Invoke Work start through the real MCP adapter with fixture inputs."""
    from pf_runtime import host, mcp_server

    response = mcp_server.respond(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "pf.work.start",
                "arguments": {
                    "objective": "Require migration",
                    "project_root": str(project),
                },
            },
        },
        workplace,
        "",
        SimpleNamespace(core=core, host=host),
    )
    assert response is not None
    result = response["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize(
    "operation",
    [
        "prepare",
        "start",
        "work-start",
        "publications",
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
    """Refuse legacy storage before any ordinary mutation."""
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
            service.start(
                objective="Require migration",
                process_id="",
                security=None,
                scope_intent=None,
            )
            if operation == "work-start"
            else service.start_publications(apply=True)
            if operation == "publications"
            else service.transition(
                outcome="completed",
                evidence=[],
                notes="",
                run_id="run",
                assignment_id="task",
                context_id="",
                session_id="",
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


@pytest.mark.parametrize(
    "operation", ["prepare", "start", "work-start", "publications", "transition"]
)
def test_actual_cli_refuses_unmigrated_project_without_private_paths(
    old_project: Path, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse an unmigrated project in the CLI without exposing private paths."""
    source = Path(core.__file__).resolve().parents[1]
    before = files(old_project)
    arguments = (
        ["worker-run", operation, "--task", "task"]
        if operation in {"prepare", "start"}
        else ["work-start", "--objective", "Require migration", "--json"]
        if operation == "work-start"
        else ["work-start-publications", "--apply", "--json"]
        if operation == "publications"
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
    if operation in {"work-start", "publications", "transition"}:
        result = json.loads(child.stdout)
        assert result["action"] == "blocked"
        assert result["reason"] == "storage_migration_required"
        remediation = result["remediation"]
        assert remediation["target"] == {"scope": "project", "kind": "executions"}
        assert remediation["next_action"] == {
            "id": "script:tools/migrate-storage.py",
            "kind": "script",
            "read_only": True,
            "entrypoint": "tools/migrate-storage.py",
            "arguments": ["--inspect-checkpoints"],
            "context_arguments": {"--project-root": "project_root"},
            "optional_context_arguments": {"--workplace-root": "workplace_root"},
        }
        assert (
            remediation["operator_action"] == "confirm_writers_stopped_before_migration"
        )
        if operation == "work-start":
            workplace = old_project.parent / "workplace"
            write_yaml_file(workplace / "workplace.yaml", {"workplace": {"id": "test"}})
            for variable in ("LOCALAPPDATA", "XDG_CONFIG_HOME"):
                monkeypatch.setenv(variable, str(old_project.parent / "device"))
            assert mcp_work_start(old_project, workplace) == result
    assert all(path.read_bytes() == content for path, content in before.items())
    assert not (old_project / ".pf/data").exists()


@pytest.mark.parametrize(
    ("reason", "scope", "action_id", "operator_action"),
    [
        (
            "journal_migration_required",
            "project",
            "cli:journal-maintenance inspect",
            "confirm_writers_stopped_before_import",
        ),
        (
            "storage_resume_required",
            "project",
            "script:tools/migrate-storage.py",
            "verify_plan_and_confirm_writers_stopped",
        ),
        (
            "execution_activity_unknown",
            "unknown",
            "cli:runtime status",
            "verify_storage_owner_and_writer_activity",
        ),
    ],
)
def test_typed_storage_refusal_matches_in_cli_and_mcp(
    old_project: Path,
    reason: str,
    scope: str,
    action_id: str,
    operator_action: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Return the same typed storage refusal in the CLI and MCP."""
    from processforge_core.maintenance import first_write

    workplace = old_project.parent / "workplace"
    write_yaml_file(workplace / "workplace.yaml", {"workplace": {"id": "test"}})
    for variable in ("LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(variable, str(old_project.parent / "device"))
    before = files(old_project)

    def refuse(*_args: Any, initialize: bool) -> Any:
        assert initialize is False
        raise MaintenanceError(reason)

    monkeypatch.setattr(first_write, "_ensure_execution_storage_ready", refuse)
    child = core.native_action_result(
        [
            "work-start",
            "--objective",
            "Require migration",
            "--project-root",
            str(old_project),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert child.exit_code == 1 and not (child.stderr or captured.err)
    result = json.loads(captured.out)
    assert result["action"] == "blocked"
    assert result["reason"] == reason
    assert mcp_work_start(old_project, workplace) == result
    remediation = result["remediation"]
    assert remediation["title"] and remediation["description"]
    assert remediation["target"] == {"scope": scope, "kind": "unknown"}
    assert remediation["next_action"]["id"] == action_id
    assert remediation["next_action"]["read_only"] is True
    assert remediation["operator_action"] == operator_action
    assert files(old_project) == before


@pytest.mark.parametrize(
    ("backend_result", "status"), [(False, "error"), (True, "degraded")]
)
def test_index_reports_uncertain_writers_without_changing_error_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    backend_result: bool,
    status: str,
) -> None:
    """Report uncertain writers without altering the public index error code."""
    from pf_cli.commands.search_maintenance import WorkplaceIndexMaintenanceCommand

    from processforge_core.executions.model import ExecutionError
    from processforge_core.resources.catalog_read import WorkplaceSearchCatalogReader
    from processforge_core.resources.index_maintenance import (
        WorkplaceIndexMaintenanceService,
    )

    def unknown_writers(*_args: Any) -> Any:
        if backend_result:
            return SimpleNamespace(
                maintenance_tick=lambda **_: {
                    "action": "failed_refresh",
                    "after": {
                        "status": "degraded",
                        "error": "execution_activity_unknown",
                    },
                }
            )
        raise ExecutionError("execution_activity_unknown")

    monkeypatch.setattr(WorkplaceSearchCatalogReader, "runtime_snapshot", lambda _: {})
    command = WorkplaceIndexMaintenanceCommand(
        maintenance_factory=lambda workplace: WorkplaceIndexMaintenanceService(
            workplace, backend_factory=unknown_writers
        )
    )
    arguments = argparse.Namespace(apply=True, workplace=tmp_path, json=True)
    assert command.execute(arguments) == 1
    row = json.loads(capsys.readouterr().out)["results"][0]
    assert row["status"] == status
    assert row["error"] == "search_maintenance_failed"
    remediation = row["remediation"]
    assert remediation["target"] == {"scope": "unknown", "kind": "unknown"}
    assert remediation["next_action"] == {"id": "cli:runtime status", "read_only": True}
    assert remediation["operator_action"] == "verify_storage_owner_and_writer_activity"


def test_ordinary_write_never_invokes_legacy_migration(
    old_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep ordinary writes from invoking the legacy migration engine."""
    monkeypatch.setattr(
        StorageMigrationService,
        "ensure_ready",
        forbidden,
    )
    before = files(old_project)
    with pytest.raises(MaintenanceError, match="^storage_migration_required$"):
        core._storage_first_write(old_project)
    assert files(old_project) == before


@pytest.mark.parametrize("check_receipt", [False, True])
def test_storage_io_failure_has_typed_path_free_boundary(
    old_project: Path, monkeypatch: pytest.MonkeyPatch, check_receipt: bool
) -> None:
    """Report storage I/O failure through a typed public boundary."""
    from processforge_core.maintenance import first_write, fresh_project

    failure = PermissionError("private storage path")

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    if check_receipt:
        monkeypatch.setattr(fresh_project, "_receipt", unreadable)
    else:
        monkeypatch.setattr(first_write, "select_execution_storage", unreadable)
    with pytest.raises(MaintenanceError, match="^storage_activity_unknown$") as result:
        if check_receipt:
            first_write.preflight_existing_execution_storage(old_project, None)
        else:
            core._storage_first_write(old_project)
    assert result.value.__cause__ is failure
    assert "private" not in str(result.value)


def test_unexpected_storage_failure_propagates_without_retry(
    old_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Propagate unexpected storage failure without retrying the write."""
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
