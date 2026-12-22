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
from processforge_core.work.start_intent import find_pending, read_record
from processforge_core.work.start_witness import Copies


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


def run_options(root, run_id):
    """Provide a valid compatible run-create request."""
    return Namespace(
        project_root=str(root),
        id=run_id,
        title="Compatible Run",
        process="task-batch-execution",
        objective="Unrelated work",
        status="in_progress",
        dry_run=False,
    )


def check_plan_writers(project, run_id, blocked):
    """Check both the plan's identity and an independent output selection."""
    request = Namespace(
        project_root=str(project),
        run=run_id,
        title="Plan",
        answers=None,
        apply=True,
        dry_run=True,
    )
    assert core.command_orchestrator_plan_create(request) == 0
    request.dry_run = False
    with pytest.raises(SystemExit, match=blocked):
        core.command_orchestrator_plan_create(request)
    review = plan(project, run_id, ["worker"])
    with pytest.raises(SystemExit, match=blocked):
        core.command_orchestrator_plan_validate(review)
    review.write_normalized = ".pf/runs/reviewed/normalized.yaml"
    with pytest.raises(SystemExit, match=blocked):
        core.command_orchestrator_plan_validate(review)
    assert not (project / ".pf/runs/reviewed").exists()
    disjoint = plan(project, "unrelated-plan", ["worker"])
    disjoint.write_normalized = f".pf/runs/{run_id}/normalized.yaml"
    with pytest.raises(SystemExit, match=blocked):
        core.command_orchestrator_plan_validate(disjoint)


def check_prompt_outputs(project, free_task, run_id):
    """Keep independent prompt outputs out of the selected Run and both copies."""
    request = Namespace(
        project_root=str(project),
        task=free_task,
        apply=True,
        dry_run=True,
        output=f".pf/runs/{run_id}/worker-prompts/intruder.md",
    )
    assert core.command_worker_launch_prompt_create(request) == 0
    request.dry_run = False
    with pytest.raises(SystemExit, match="work_start_publication_pending"):
        core.command_worker_launch_prompt_create(request)
    assert not (project / request.output).parent.exists()
    directory = Copies.read(project / ".pf", core.project_id(project)).directory
    for name in ("pending.json", "start-intent.json"):
        request.output = str(directory / name)
        with pytest.raises(SystemExit, match="work_start_index_invalid"):
            core.command_worker_launch_prompt_create(request)


def interrupt_start(cut):
    """Inject a failure after reservation, before the capsule or before projection."""
    replace = Copies.replace

    def interrupt_reservation(copies, entries):
        committed = replace(copies, entries)
        assert committed.synchronized and committed.entries[0].phase == "preparing"
        raise OSError("interrupted")

    if cut == "reservation":
        return patch.object(Copies, "replace", interrupt_reservation)
    target = (
        "processforge_core.work.start_publication.publish_capsule_bytes"
        if cut == "capsule"
        else "processforge_core.process_execution.ProcessExecutionService._write_projection"
    )
    return patch(target, side_effect=OSError("interrupted"))


@pytest.mark.parametrize("cut", ["reservation", "capsule", "projection"])
def test_writers_refuse_either_reserved_identity(cut, capsys):
    """Protect missing and existing YAML, with no partial plan or worker setup."""
    with fixture() as (workplace, project, initial):
        root = str(project)
        from processforge_core.composition import bind_process_events

        service = bind_process_events(
            ProcessExecutionService(project, workplace, core),
            core._process_event_recorder,
        )
        objective = "Protect interrupted publication"
        with interrupt_start(cut), pytest.raises(OSError, match="interrupted"):
            service.start(objective=objective)
        flow = project / ".pf"
        intent = find_pending(flow, objective, core.project_id(project))
        (entry,) = Copies.read(flow, core.project_id(project)).entries
        run_id, task_id = entry.run_id, entry.assignment_id
        primary = flow / "runs" / run_id / "start-intent.json"
        if cut == "reservation":
            assert intent is None and not primary.exists()
        else:
            assert intent and intent["checksum"] == entry.checksum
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
            (core.command_run_create, run_options(project, run_id)),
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
        check_plan_writers(project, run_id, blocked)
        check_prompt_outputs(project, initial["assignment_id"], run_id)
        with pytest.raises(SystemExit, match=blocked):
            core.save_run_locked(project, {"id": run_id})
        with pytest.raises(SystemExit, match=blocked):
            core.save_task(project, {"id": task_id, "run_id": initial["run_id"]})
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
        prompt = Namespace(
            project_root=root,
            task=initial["assignment_id"],
            apply=True,
            output="independent/prompt.md",
        )
        assert core.command_worker_launch_prompt_create(prompt) == 0
        assert (project / prompt.output).read_text(encoding="utf-8")
        free = plan(project, "unrelated-plan", ["independent"])
        free.run = "unrelated-plan"
        free.title = "Free"
        free.answers = free.plan
        assert core.command_orchestrator_plan_create(free) == 0
        free.write_normalized = ".pf/runs/unrelated-plan/normalized.yaml"
        assert core.command_orchestrator_plan_validate(free) == 0
        assert (project / free.write_normalized).is_file()
        assert (
            core.command_run_summary(
                Namespace(project_root=root, run=initial["run_id"])
            )
            == 0
        )
        recovered = service.start(objective=objective)
        assert recovered["run_id"] == run_id and recovered["assignment_id"] == task_id
        current = read_record(primary)
        assert intent is None or current == intent
        existing_ids = [row.get("event_id") or row["id"] for row in events(project)]
        for kind in (
            "run.created",
            "task.created",
            "assignment.created",
            "process.stage.started",
        ):
            digest = hashlib.sha256((current["checksum"] + kind).encode()).hexdigest()
            assert existing_ids.count("evt_" + digest[:32]) == 1
        assert service.start(objective=objective)["action"] == "continue_existing"


def test_generated_collision_keeps_exact_run_for_writes_and_recovery():
    """A truncated seed ending in a hyphen must not select its neighbour."""
    from processforge_core.composition import bind_process_events

    with fixture() as (workplace, project, _initial):
        service = bind_process_events(
            ProcessExecutionService(project, workplace, core),
            core._process_event_recorder,
        )
        stem = "x" * 62
        objective = stem + "-ab"
        runs = project / ".pf/runs"
        (runs / ("garage-" + objective)).mkdir()
        run_id = "garage-" + stem + "--2"
        neighbour = run_id.replace("--", "-")
        assert core.command_run_create(run_options(project, neighbour)) == 0
        with interrupt_start("projection"), pytest.raises(OSError, match="interrupted"):
            service.start(objective=objective)
        intent = find_pending(project / ".pf", objective, core.project_id(project))
        assert intent and intent["run"]["id"] == run_id
        selected = Namespace(project_root=str(project), run=run_id)
        before, original_events = documents(project), events(project)
        for save in (core.save_run, core.save_run_locked):
            with pytest.raises(SystemExit, match="work_start_publication_pending"):
                save(project, dict(intent["run"], title="Must not change"))
        for command in (core.command_run_summary, core.command_run_doctor):
            with pytest.raises(SystemExit, match="work_start_publication_pending"):
                command(selected)
        assert documents(project) == before and events(project) == original_events
        assert (
            core.command_run_summary(
                Namespace(project_root=str(project), run=neighbour)
            )
            == 0
        )
        other = runs / neighbour
        saved = {p: p.read_bytes() for p in other.iterdir() if p.is_file()}
        assert service.start(objective=objective)["run_id"] == run_id
        assert core.command_run_summary(selected) == 0
        assert core.command_run_doctor(selected) == 0
        assert (runs / run_id / "summary.md").is_file()
        assert (project / ".pf/handoffs/runs" / (run_id + "-handoff.md")).is_file()
        assert {p: p.read_bytes() for p in other.iterdir() if p.is_file()} == saved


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


@pytest.mark.parametrize("with_neighbour", [False, True])
def test_shell_plan_selects_exact_work_through_tick_and_drain(with_neighbour):
    """Run the actual Supervisor, intercepting only the manual driver's preparation."""
    with fixture() as (_workplace, project, _initial):
        run_id, neighbour = "selected--2", "selected-2"
        worker, other = "selected-worker", "other-worker"
        if with_neighbour:
            assert (
                core.command_orchestrator_plan_apply(plan(project, neighbour, [other]))
                == 0
            )
        runs = project / ".pf/runs"
        before = documents(project)
        args = plan(project, run_id, [worker], "supervisor")
        with (
            patch.object(core, "prepare_worker_run") as prepare,
            patch.object(
                core,
                "supervisor_pending_drain_task_ids",
                wraps=core.supervisor_pending_drain_task_ids,
            ) as drain,
            patch.object(
                core, "command_run_doctor", wraps=core.command_run_doctor
            ) as doctor,
        ):
            assert core.command_orchestrator_plan_apply(args) == 0
        assert prepare.called and all(
            call.args[1] == worker for call in prepare.call_args_list
        )
        assert drain.called and all(
            call.args[1] == [run_id] for call in drain.call_args_list
        )
        assert doctor.call_args.args[0].run == run_id
        assert (runs / run_id / "worker-prompts" / f"{worker}.md").is_file()
        assert (runs / neighbour).exists() == with_neighbour
        after = documents(project)
        for key in before.keys() | after.keys():
            path = key.replace("\\", "/")
            if (
                path.startswith((f".pf/runs/{neighbour}/", ".pf/runtime/agent-runs/"))
                or other in path
            ):
                assert before.get(key) == after.get(key)


def test_suffixed_work_shell_launch_receipts_and_capture():
    """Run a real shell target with exact Work pins and compatible SQL receipts."""
    import json

    from prepared_executor import (
        ExecutionReceipts,
        ExecutorError,
        load_and_validate_manifest,
    )

    with fixture() as (_workplace, project, _initial):
        run_id, worker = "selected--2", "selected-worker"
        request = plan(project, run_id, [worker])
        path = project / "example.yaml"
        shell_plan = yaml.safe_load(path.read_bytes())
        shell_plan["runtime"]["default_driver"] = "test-shell-agent"
        shell_plan["workers"][0].update(
            runtime_driver="test-shell-agent",
            required_sources=["example.yaml"],
            allowed_read_files=["example.yaml"],
        )
        path.write_text(yaml.safe_dump(shell_plan), encoding="utf-8")
        assert core.command_orchestrator_plan_apply(request) == 0
        from processforge_core.work.context import validate_execution_contract

        assignment = core._work_paths.assignment_document(project, worker)
        validation = validate_execution_contract(
            project,
            assignment,
            core.extract_assignment_front_matter(assignment),
            core.load_yaml_document(core.assignment_capsule_path(project, worker)),
            core,
            require_ready=True,
        )
        assert validation["status"] == "valid", validation
        args = Namespace(
            project_root=str(project), task=worker, driver="test-shell-agent"
        )
        assert core.command_worker_run_prepare(args) == 0
        repository = core._execution_storage(project).repository
        assert repository is not None
        prepared = repository.load_latest("selected-2", worker)
        assert prepared is not None
        assert prepared.key.attempt == 1 and prepared.phase == "prepared"
        directory = project / ".pf/runtime/agent-runs/selected-2" / worker
        attempt = directory / "attempts/1"
        command = json.loads((directory / "command.json").read_bytes())
        environment = command["command"]["environment"]
        manifest = Namespace(
            prepared_input=str(attempt / "prepared-input.json"),
            prepared_sha256=command["prepared_input"]["checksum"],
        )
        with pytest.raises(ExecutorError, match="prepared_input_identity_mismatch"):
            load_and_validate_manifest(
                manifest, dict(environment, PF_WORKER_RUN_ID="selected-2")
            )
        document = json.loads((attempt / "prepared-input.json").read_bytes())
        assert document["identity"]["run_id"] == run_id
        with pytest.raises(ExecutorError, match="execution_identity_conflict"):
            ExecutionReceipts(
                {
                    "PF_EXECUTION_PROJECT_ID": prepared.key.project_id,
                    "PF_EXECUTION_RUN_ID": "selected-2",
                    "PF_EXECUTION_TASK_ID": worker,
                    "PF_EXECUTION_ATTEMPT": "1",
                    "PF_EXECUTION_LAUNCH_TOKEN": "f" * 32,
                },
                document,
                attempt / "heartbeat.json",
                attempt / "exit.json",
            )
        assert core.command_worker_run_start(args) == 0
        finished = repository.load_latest("selected-2", worker)
        assert finished is not None
        assert finished.key == prepared.key and finished.outcome == "completed"
        assert environment["PF_WORKER_RUN_ID"] == environment["PF_RUN_ID"] == run_id
        report = (project / ".pf/artifacts" / worker / "report.md").read_text(
            encoding="utf-8"
        )
        assert "- run_id: `selected--2`" in report
        assert "- worker_prompt_exists: `true`" in report
        for kind in ("process", "heartbeat", "exit"):
            receipt = json.loads((attempt / f"{kind}.json").read_bytes())
            assert receipt["run_id"] == "selected-2"
            assert receipt["task_id"] == worker and receipt["attempt"] == 1
            assert receipt["launch_token"] == finished.launch_token
        assert core.command_worker_run_collect(args) == 0
        assert core.command_worker_run_collect(args) == 0
        collected = repository.load_latest("selected-2", worker)
        assert collected is not None and collected.collection == "collected"
        assert repository.load_latest(run_id, worker) is None
        assert core.historical_worker_capture(project, run_id, worker)
        assert not core.historical_worker_capture(project, "selected-2", worker)
        assert not (project / ".pf/runs/selected-2").exists()


def test_preparation_uses_exact_work_paths_and_existing_attempt_storage(capsys):
    """Read Work status, cancellation and prompt using the Run named by the assignment."""
    with fixture() as (_workplace, project, _initial):
        run_id, worker = "selected--2", "selected-worker"
        assert (
            core.command_orchestrator_plan_apply(plan(project, run_id, [worker])) == 0
        )
        task = core._worker_assignment_service.load(project, worker)
        assert task["run_id"] == run_id
        driver = {
            "id": "manual",
            "kind": "manual",
            "command": {"args": ["{worker_prompt_path}"]},
        }
        command, paths = core._worker_command_builder.build(project, task, driver)
        folder = project / ".pf/runs" / run_id
        prompt = folder / "worker-prompts" / f"{worker}.md"
        assert command["command"]["args"] == [str(prompt)]
        payload = core._agent_run_payload(project, task, driver, "planned", paths, 1)
        assert payload["worker_prompt_path"] == prompt.relative_to(project).as_posix()
        assert paths["root"] == project / ".pf/runtime/agent-runs/selected-2" / worker
        assert payload["run_id"] == command["run_id"] == "selected-2"
        cancellation = folder / "cancellation-worker.yaml"
        cancellation.write_text("status: pending\n", encoding="utf-8")
        capsys.readouterr()
        request = Namespace(project_root=str(project), task=worker, driver="manual")
        with patch.object(
            core, "_storage_first_write", side_effect=AssertionError("too late")
        ):
            for operation in (
                core.command_worker_run_prepare,
                core.command_worker_run_start,
            ):
                assert operation(request) == 1
                assert "cancellation_recovery_pending" in capsys.readouterr().out
        run = core.load_run(project, run_id)
        run["status"] = "completed"
        (folder / "run.yaml").write_text(yaml.safe_dump(run), encoding="utf-8")
        assert core._worker_observation_inputs.worker_run_work_is_terminal(
            project, dict(task, process_execution={})
        )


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
