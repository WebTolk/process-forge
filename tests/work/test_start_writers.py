"""Exercise Work publication exclusion through real compatibility writers."""

from __future__ import annotations

import hashlib
import threading
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

import processforge as core
import pytest
import yaml
from process_execution_smoke_support import fixture, stage_evidence
from smoke_hook_sqlite_support import events

from processforge_core.process_execution import ProcessExecutionService
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.work.start_access import compatible_write, start_lock
from processforge_core.work.start_intent import find_pending


def plan(project, run_id, task_ids, policy="manual"):
    """Build a bounded, valid plan with one distinct output per worker."""
    workers = []
    for task in task_ids:
        report = f".pf/artifacts/{task}/report.md"
        workers.append(
            {
                "id": task,
                "title": task,
                "role": "worker",
                "execution_mode": "assurance",
                "process": "task-batch-execution",
                "writer": True,
                "allowed_files": [f".pf/artifacts/{task}/**"],
                "allowed_read_files": [".pf/contexts/project-context.snapshot.yaml"],
                "required_sources": [".pf/contexts/project-context.snapshot.yaml"],
                "required_outputs": [
                    {"id": "result", "type": "markdown", "path": report}
                ],
                "expected_report_artifact": report,
            }
        )
    runtime = {"start_policy": policy, "default_driver": "manual"}
    if policy == "prepare":
        runtime.update(default_driver="codex-exec", model="fixture-model")
    proposed = {
        "schema_version": 1,
        "run": {"id": run_id, "title": "Writer exclusion"},
        "runtime": runtime,
        "workers": workers,
        "integration": {"required": False},
    }
    path = project / "example.yaml"
    path.write_text(yaml.safe_dump(proposed), encoding="utf-8")
    return Namespace(
        project_root=str(project),
        plan=str(path),
        run=None,
        apply=True,
        dry_run=False,
        workplace=None,
        shell_plan=policy == "supervisor",
    )


def documents(project):
    """Compare actual primary files and early plan outputs, excluding lock files."""
    return {
        str(path.relative_to(project)): path.read_bytes()
        for folder in (
            "runs",
            "assignments",
            "contexts/assignment-capsules",
            "artifacts",
            "runtime/agent-runs",
        )
        for path in (project / ".pf" / folder).rglob("*")
        if path.is_file() and not path.name.endswith((".lock", ".guard"))
    }


@pytest.mark.parametrize("cut", ["capsule", "projection"])
def test_writers_refuse_either_reserved_identity(cut, capsys):
    """Protect missing and existing YAML, with no partial plan or worker setup."""
    with fixture() as (workplace, project, initial):
        root = str(project)
        from processforge_core.composition import bind_process_events

        service = bind_process_events(
            ProcessExecutionService(project, workplace, core),
            core._process_event_recorder,
        )
        target = (
            "processforge_core.work.start_publication.publish_capsule_bytes"
            if cut == "capsule"
            else "processforge_core.process_execution.ProcessExecutionService._write_projection"
        )
        objective = "Protect interrupted publication"
        with (
            patch(target, side_effect=OSError("interrupted")),
            pytest.raises(OSError, match="interrupted"),
        ):
            service.start(objective=objective)
        flow = project / ".pf"
        intent = find_pending(flow, objective, core.project_id(project))
        assert intent
        run_id, task_id = intent["run"]["id"], intent["assignment"]["id"]
        assert (flow / "assignments" / f"{task_id}.yaml").exists() == (
            cut == "projection"
        )
        alias = project / "alternate.yaml"
        alias.write_text(
            yaml.safe_dump({"id": task_id, "run_id": initial["run_id"]}),
            encoding="utf-8",
        )
        run = Namespace(project_root=root, run=run_id)
        task = Namespace(project_root=root, task=task_id)
        before, previous_events = documents(project), events(project)
        blocked = "work_start_publication_pending"
        for command, args in (
            (core.command_run_create, Namespace(project_root=root, id=run_id)),
            (core.command_run_summary, run),
            (core.command_run_complete, run),
            (core.command_run_doctor, run),
            (
                core.command_task_create,
                Namespace(project_root=root, run=initial["run_id"], id=task_id),
            ),
            (core.command_task_start, task),
            (core.command_task_complete, task),
            (core.command_task_doctor, task),
            (core.command_iteration_add, task),
            (core.command_iteration_complete, task),
            (
                core.command_assignment_capsule,
                Namespace(project_root=root, assignment=str(alias), force=True),
            ),
        ):
            with pytest.raises(SystemExit, match=blocked):
                command(args)
        with pytest.raises(SystemExit, match=blocked):
            core.save_run_locked(project, intent["run"])
        with pytest.raises(SystemExit, match=blocked):
            core.save_task(project, intent["assignment"])
        for owner, tasks in (
            (run_id, [task_id]),
            ("unrelated-plan", ["valid-first", task_id]),
        ):
            with pytest.raises(SystemExit, match=blocked):
                core.command_orchestrator_plan_apply(plan(project, owner, tasks))
        capsys.readouterr()
        for worker in (core.command_worker_run_prepare, core.command_worker_run_start):
            request = Namespace(
                project_root=root,
                task=task_id,
                driver="manual",
                model="different",
                reasoning_effort="high",
            )
            assert worker(request) == 1
            assert blocked in capsys.readouterr().out
        assert documents(project) == before
        assert events(project) == previous_events
        # A disjoint writer can still publish.
        assert (
            core.command_run_summary(
                Namespace(project_root=root, run=initial["run_id"])
            )
            == 0
        )
        recovered = service.start(objective=objective)
        assert recovered["run_id"] == run_id and recovered["assignment_id"] == task_id
        existing_ids = [row.get("event_id") or row["id"] for row in events(project)]
        for kind in (
            "run.created",
            "task.created",
            "assignment.created",
            "process.stage.started",
        ):
            digest = hashlib.sha256((intent["checksum"] + kind).encode()).hexdigest()
            assert existing_ids.count("evt_" + digest[:32]) == 1
        assert service.start(objective=objective)["action"] == "continue_existing"


def test_rebinding_after_plan_documents_blocks_follow_up(monkeypatch):
    """Do not generate a capsule from a substituted task after refreshing context."""
    with fixture() as (_workplace, project, _initial):
        args = plan(project, "safe-plan", ["safe-task"])
        assignment = project / ".pf/assignments/safe-task.yaml"
        original = core.command_project_context_refresh

        def rebind(options):
            result = original(options)
            task = yaml.safe_load(assignment.read_bytes())
            task["run_id"] = "unrelated"
            assignment.write_text(yaml.safe_dump(task), encoding="utf-8")
            return result

        monkeypatch.setattr(core, "command_project_context_refresh", rebind)
        with pytest.raises(SystemExit, match="work_start_concurrent_change"):
            core.command_orchestrator_plan_apply(args)
        assert not core.assignment_capsule_path(project, "safe-task").exists()


@pytest.mark.parametrize("policy", ["prepare", "supervisor"])
def test_external_plan_actions_release_exclusion(monkeypatch, policy):
    """Exercise plan apply and stop at the provider or Supervisor tick boundary."""
    from processforge_core.runtime.codex_catalog import CodexLaunchProfile

    class ExternalCall(Exception):
        pass

    with fixture() as (_workplace, project, _initial):
        args = plan(project, "active-plan", ["worker-task"], policy)

        def compete():
            with compatible_write(project, run_id="disjoint", events=True):
                assert ExecutionAdmission.held(project, None)

        def observe(*_args, **_kwargs):
            assert not ExecutionAdmission.held(project, None)
            assert not ExecutionAdmission.held(None, _workplace)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(compete).result(timeout=5)
            raise ExternalCall

        monkeypatch.setattr(CodexLaunchProfile, "validate", observe)
        monkeypatch.setattr(core, "command_supervisor_tick", observe)
        with pytest.raises(ExternalCall):
            core.command_orchestrator_plan_apply(args)
        assert core.assignment_capsule_path(project, "worker-task").is_file()


def test_worker_lock_owner_does_not_wait_for_cancellation(monkeypatch):
    """Cancel using actual Run and worker keys while a nested save fails fast."""
    from processforge_core.work.continuation import ContinuationService

    with fixture() as (workplace, project, initial):
        assignment_id, run_id = initial["assignment_id"], initial["run_id"]
        document = project / ".pf/assignments" / f"{assignment_id}.yaml"
        before = document.read_bytes()
        task = yaml.safe_load(before)
        capsule = core.assignment_capsule_path(project, assignment_id)
        cancellation = ContinuationService(project, workplace, core)
        waiting = threading.Event()
        lifecycle = core.worker_run_lifecycle_lock

        @contextmanager
        def enter(*args, **kwargs):
            assert ExecutionAdmission.held(project, workplace)
            waiting.set()
            with lifecycle(*args, **kwargs):
                yield

        monkeypatch.setattr(core, "worker_run_lifecycle_lock", enter)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with lifecycle(project, run_id, assignment_id):
                result = pool.submit(
                    cancellation.request,
                    "cancel_work",
                    run_id=run_id,
                    assignment_id=assignment_id,
                    context_id=initial["context"]["id"],
                    capsule_checksum="sha256:"
                    + hashlib.sha256(capsule.read_bytes()).hexdigest(),
                    reason="End test",
                    apply=True,
                )
                assert waiting.wait(8)
                with pytest.raises(SystemExit, match="work_start_busy"):
                    core.save_task(project, task)
                assert document.read_bytes() == before and not result.done()
            assert result.result(timeout=12)["action"] == "cancelled"
        with start_lock(project / ".pf", timeout=0):
            assert yaml.safe_load(document.read_bytes())["status"] == "cancelled"


def test_summary_opens_separate_journal_under_admission_before_transition(monkeypatch):
    """Prove ordering where the event writer itself takes execution admission."""
    import shutil

    from processforge_core.composition import (
        bind_process_events,
        build_storage_migration_host,
    )
    from processforge_core.configuration import ConfigurationProvider, PFConfig
    from processforge_core.executions.composition import (
        _initialize_fresh_execution_storage,
    )
    from processforge_core.maintenance.storage_migration import StorageMigrationService
    from processforge_core.process_event_journal import ProcessEventJournal
    from processforge_core.project_journals import unified_layout

    with fixture() as (workplace, source, started):
        # Create an independent old-layout project from only logical documents.
        # Initialize SQL executions without a unified journal ownership receipt.
        project = source.with_name("separate")
        shutil.copytree(
            source,
            project,
            ignore=shutil.ignore_patterns(
                "data", "maintenance", "runtime", "tmp", "*.guard"
            ),
        )
        with ExecutionAdmission().maintenance(project, workplace):
            _initialize_fresh_execution_storage(
                project,
                workplace,
                configuration=ConfigurationProvider.pinned(PFConfig()),
            )
        assert not unified_layout(project)
        # Initialize the separate store under explicit offline authority in
        # this disposable fixture. Ordinary summary must only open a ready one.
        journal = ProcessEventJournal(
            storage_host=build_storage_migration_host(
                project_root=project,
                workplace_root=workplace,
                device_config_path=None,
                configuration=ConfigurationProvider.pinned(PFConfig()),
                offline_confirmed=True,
            )
        )
        assert journal.append(
            project / ".pf/runtime/events/events.sqlite3",
            {"event_id": "initial", "event_type": "log", "data": {}},
        )
        summary = Namespace(project_root=str(project), run=started["run_id"])
        assert core.command_run_summary(summary) == 0
        assert (project / ".pf/runtime/events/events.sqlite3").is_file()
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core),
            core._process_event_recorder,
        )
        opening, waiting = threading.Event(), threading.Event()
        real_ready = StorageMigrationService.ensure_ready
        real_gate = ExecutionAdmission._gate
        callers = {}

        def writer():
            callers["summary"] = threading.get_ident()
            return core.command_run_summary(summary)

        def transition():
            callers["transition"] = threading.get_ident()
            return service.transition(
                outcome="completed",
                run_id=started["run_id"],
                assignment_id=started["assignment_id"],
                evidence=stage_evidence("brief", "prepare-ready"),
            )

        def observe_ready(owner, context, **options):
            if (
                threading.get_ident() == callers.get("summary")
                and not opening.is_set()
                and any(target.kind == "events" for target in context.targets)
            ):
                assert ExecutionAdmission.held(project, workplace)
                opening.set()
                assert waiting.wait(8)
            return real_ready(owner, context, **options)

        def observe_gate(admission, path, deadline):
            if threading.get_ident() == callers.get("transition"):
                waiting.set()
            return real_gate(admission, path, deadline)

        monkeypatch.setattr(ExecutionAdmission, "_gate", observe_gate)
        monkeypatch.setattr(StorageMigrationService, "ensure_ready", observe_ready)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(writer)
            assert opening.wait(8)
            second = pool.submit(transition)
            assert first.result(timeout=12) == 0
            result = second.result(timeout=12)
        assert result["action"] == "stage_transitioned", result
        assert result["stage"]["id"] == "build"
        task = core._worker_assignment_service.load(project, started["assignment_id"])
        assert task["stage"] == "build"
        assert core.load_run(project, started["run_id"])["final_artifacts"]
        assert any(
            row["event_type"] == "run.summary.created" for row in events(project)
        )
        with compatible_write(project, run_id=started["run_id"], events=True):
            assert ExecutionAdmission.held(project, workplace)
