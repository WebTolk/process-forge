"""SQL startup and explicit legacy recovery keep long reads outside admission."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import processforge as core
import pytest
from pf_runtime import host

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.executions.composition import ExecutionStorage
from processforge_core.executions.model import ExecutionError
from processforge_core.prepared import input as prepared_input
from processforge_core.runtime.drivers import RuntimeDriverDefinitionPolicy
from processforge_core.runtime.execution_admission import ExecutionAdmission

from .test_lifecycle import _forbid_legacy_effects
from .test_lifecycle import sql_cli_fixture as sql_cli_fixture
from .test_repository import isolated_path as isolated_path


@pytest.fixture
def legacy_manual(sql_cli_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    root, _repository, args, driver_path = sql_cli_fixture
    monkeypatch.setattr(
        core, "_execution_storage", lambda *_args, **_kwargs: ExecutionStorage("legacy")
    )
    driver = RuntimeDriverDefinitionPolicy().default_documents()["manual"]
    driver["id"] = "fixture-manual"
    write_yaml_file(driver_path, driver)
    # Seed a historical attempt through the private compatibility mechanism.
    # Ordinary public prepare/start must require migration first.
    core.prepare_worker_run(root, "task", args.driver)
    paths = core._work_paths.worker_run(root, "run", "task")
    task = core._worker_assignment_service.load(root, "task")
    state = core.load_agent_run_state(root, "run", "task")
    document = prepared_input.load(root, task, state, core)
    assert "managed_scratch" not in document
    return root, args, paths, task, state


def test_legacy_recovery_reconciles_unknown_tree_without_managed_scratch(
    legacy_manual: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, args, paths, _task, state = legacy_manual
    state.update(status="running", pid=None)
    core._core_common_json_io.json_write(paths["status"], state)
    before_attempts = set((paths["root"] / "attempts").iterdir())
    before_task = core._worker_assignment_service.load(root, "task")
    _forbid_legacy_effects(monkeypatch)
    with pytest.raises(ExecutionError, match="^execution_activity_unknown$"):
        core.existing_running_worker_run(root, before_task, args.driver)
    assert core._worker_assignment_service.load(root, "task") == before_task
    current = core.load_agent_run_state(root, "run", "task")
    assert current["attempt"] == state["attempt"] and current["status"] == "running"
    assert current["pid"] is None
    assert current["failure_reason"] == "execution activity unknown"
    assert set((paths["root"] / "attempts").iterdir()) == before_attempts
    assert not ExecutionAdmission.held(root, None)
    assert not core._WORKER_LIFECYCLE_GATES.get()
    independent_admission(root, root)


def independent_admission(project: Path, workplace: Path) -> None:
    candidate = Path(__file__).resolve().parents[2]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(candidate / "src"), str(candidate / "tools")]
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys,time
from pathlib import Path
from processforge_core.runtime.execution_admission import ExecutionAdmission
with ExecutionAdmission().start(Path(sys.argv[1]),Path(sys.argv[2]),deadline=time.monotonic()+0.5):
    print('admitted-during-collection-proof')
""",
            str(project),
            str(workplace),
        ],
        env=environment,
        cwd=candidate,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "admitted-during-collection-proof"


@pytest.mark.parametrize("drift", [False, True])
def test_real_collection_proof_releases_global_gate_and_revalidates_commit(
    legacy_manual: Any, monkeypatch: pytest.MonkeyPatch, drift: bool
) -> None:
    root, args, paths, task, state = legacy_manual
    workplace = root / "fixture-workplace"
    write_yaml_file(workplace / "workplace.yaml", {"id": "fixture-workplace"})
    write_yaml_file(
        root / ".pf/process-forge.local.yaml",
        {"workplace": {"manifest": (workplace / "workplace.yaml").as_posix()}},
    )
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("verified report body\n" * 4096, encoding="utf-8")
    proof_started, release_proof = threading.Event(), threading.Event()
    results: list[int] = []
    failures: list[BaseException] = []
    captures: list[dict[str, Any]] = []
    output_checks: list[list[dict[str, Any]]] = []
    original_outputs = prepared_input.output_records
    original_commit = core._worker_phase_commit
    expected_new: dict[Path, bytes | None] = {}

    def delayed_output_proof(*proof_args: Any, **proof_kwargs: Any) -> Any:
        assert not ExecutionAdmission.held(root, workplace)
        proof_started.set()
        assert release_proof.wait(timeout=10), "test never released real output proof"
        records = original_outputs(*proof_args, **proof_kwargs)
        output_checks.append(records)
        return records

    @contextmanager
    def current_commit(*commit_args: Any, **commit_kwargs: Any) -> Iterator[None]:
        assert not core._WORKER_LIFECYCLE_GATES.get(), (
            "planning lock was not released before admission"
        )
        assert not ExecutionAdmission.held(root, workplace)
        if drift:
            with (
                core._worker_observation_admission(root),
                core.worker_run_lifecycle_lock(root, "run", "task"),
            ):
                core.write_agent_run_state(
                    root,
                    task,
                    {"id": "fixture-manual"},
                    "running",
                    attempt=2,
                    pid=os.getpid(),
                    command={"attempt": 2, "argv": ["new-worker"]},
                )
                expected_new.update(
                    {
                        paths[name]: core._observation_bytes(paths[name])
                        for name in ("status", "command", "exit", "process")
                    }
                )
        with original_commit(*commit_args, **commit_kwargs):
            yield

    def capture(envelope: dict[str, Any], *_args: Any) -> dict[str, Any]:
        captures.append(envelope)
        return {"accepted": True, "chat_message_ids": ["fixture-message"]}

    monkeypatch.setattr(prepared_input, "output_records", delayed_output_proof)
    monkeypatch.setattr(core, "_worker_phase_commit", current_commit)
    monkeypatch.setattr(host, "ingest_event", capture)

    def collect() -> None:
        try:
            results.append(core.command_worker_run_collect(args))
        except BaseException as error:
            failures.append(error)

    collector = threading.Thread(target=collect)
    collector.start()
    try:
        assert proof_started.wait(timeout=10), failures
        independent_admission(root, workplace)
    finally:
        release_proof.set()
        collector.join(timeout=15)
    assert not collector.is_alive() and not failures, failures
    assert output_checks, "the real collection output hashing did not run"
    assert output_checks[0][0]["checksum"] == prepared_input.digest(report.read_bytes())
    completion = root / state["prepared_input"]["path"]
    completion = completion.with_name("collection-complete.json")
    if drift:
        assert results == [1] and not captures
        assert not completion.exists()
        assert not completion.with_name("collection-receipt.json").exists()
        assert {
            path: core._observation_bytes(path) for path in expected_new
        } == expected_new
        current = core.load_agent_run_state(root, "run", "task")
        assert current["attempt"] == 2 and current["status"] == "running"
    else:
        assert results == [0] and len(captures) == 1
        assert captures[0]["raw_payload"]["report_content"] == report.read_text(
            encoding="utf-8"
        )
        assert json.loads(completion.read_text(encoding="utf-8"))["receipt_id"]


@pytest.fixture
def sql_manual(sql_cli_fixture: Any) -> Any:
    root, _repository, args, driver_path = sql_cli_fixture
    driver = RuntimeDriverDefinitionPolicy().default_documents()["manual"]
    driver["id"] = "fixture-manual"
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    paths = core._work_paths.worker_run(root, "run", "task")
    task = core._worker_assignment_service.load(root, "task")
    state = core.load_agent_run_state(root, "run", "task")
    return root, args, paths, task, state


def test_accepted_collection_replay_preserves_history(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, args, paths, _task, state = sql_manual
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("accepted fixture body\n", encoding="utf-8")
    monkeypatch.setattr(
        host,
        "ingest_event",
        lambda *_args: {"accepted": True, "chat_message_ids": ["one"]},
    )
    assert core.command_worker_run_collect(args) == 0
    receipt = (root / state["prepared_input"]["path"]).with_name(
        "collection-receipt.json"
    )
    history = {
        path: path.read_bytes()
        for path in (
            receipt,
            receipt.with_name("collection-complete.json"),
            paths["collection"],
        )
    }
    repository = core._execution_storage(root).repository
    accepted = repository.load_latest("run", "task")
    assert accepted.collection == "collected"

    def finished_checks(*_args: Any) -> Any:
        pytest.fail("validated replay repeated the original subagent-directory check")

    monkeypatch.setattr(
        core._worker_plan_validation_service, "subagent_outputs", finished_checks
    )
    assert core.command_worker_run_collect(args) == 0
    report.write_text("changed fixture body\n", encoding="utf-8")
    assert core.command_worker_run_collect(args) == 1
    assert repository.load_latest("run", "task") == accepted
    assert {path: path.read_bytes() for path in history} == history

    # Older collectors could downgrade an accepted manual attempt during replay.
    repository._collect_manual(
        accepted, "failed", failure_reason="historical directory check"
    )
    assert core.command_worker_run_collect(args) == 1
    assert repository.load_latest("run", "task").collection == "failed"
    report.write_text("accepted fixture body\n", encoding="utf-8")
    assert core.command_worker_run_collect(args) == 0
    restored = repository.load_latest("run", "task")
    assert restored.collection == "collected" and restored.phase == accepted.phase
    assert {path: path.read_bytes() for path in history} == history


@pytest.mark.parametrize(
    "observation",
    [
        "late-member",
        "early-run",
        "early-failed",
        "cancelled-prepare",
        "cancelled-start",
        "allocate",
        "collect",
        "iteration",
    ],
)
def test_refused_repeat_start_preserves_first_receipt_and_attempt_number(
    sql_manual: Any,
    monkeypatch: pytest.MonkeyPatch,
    observation: str,
) -> None:
    from processforge_core.work.history_catalog import WorkHistoryCatalog
    from processforge_core.work.start_intent import StartIntentError
    from processforge_core.work.start_store import StartStore

    root, args, _paths, task, state = sql_manual
    run_path = core._work_paths.run_document(root, "run")
    task_path = core._work_paths.assignment_document(root, "task")
    run = {
        "id": "run",
        "status": "in_progress",
        "tasks": [{"id": "task", "status": "in_progress"}],
    }
    task["status"] = "in_progress"
    write_yaml_file(run_path, run)
    write_yaml_file(task_path, task)
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    store = StartStore.open(root)
    store.initialize()
    WorkHistoryCatalog(store.database, store.flow).synchronize()
    store.resume_standalone(task)
    repository = core._execution_storage(root).repository
    first = repository.load_latest("run", "task")
    assert first.key.attempt == 1
    receipt = (root / state["prepared_input"]["path"]).with_name(
        "collection-receipt.json"
    )

    if observation.startswith("cancelled-"):
        write_yaml_file(task_path, {**task, "status": "cancelled"})
    elif observation == "early-run":
        write_yaml_file(
            run_path,
            {
                **run,
                "status": "completed",
                "tasks": [{"id": "task", "status": "in_progress", "blocking": False}],
            },
        )
    else:
        closed = "failed" if observation == "early-failed" else "done"
        write_yaml_file(run_path, {**run, "tasks": [{"id": "task", "status": closed}]})
        if observation == "early-failed":
            write_yaml_file(task_path, {**task, "status": closed})
    if observation.startswith("cancelled-"):
        command = (
            core.command_worker_run_prepare
            if observation == "cancelled-prepare"
            else core.command_worker_run_start
        )
        code, output = core.run_command_capture(command, args)
        assert code == 1 and "work_is_terminal" in output
    elif observation.startswith("early"):
        monkeypatch.setattr(
            core, "require_official_process_active", lambda *_args: None
        )
        with pytest.raises(SystemExit, match="work_is_terminal"):
            core.command_task_start(args)
    elif observation == "allocate":
        with pytest.raises(ExecutionError, match="work_write_scope_released"):
            repository.allocate_attempt(
                "run", "task", first.payload_json, generation=first.generation
            )
    elif observation == "collect":
        code, output = core.run_command_capture(core.command_worker_run_collect, args)
        assert code == 1 and "work_write_scope_released" in output
    elif observation == "iteration":
        iteration = Namespace(
            project_root=str(root),
            task="task",
            id=None,
            kind="work",
            status="in_progress",
            summary="continued work",
        )
        with pytest.raises(SystemExit, match="work_write_scope_released"):
            core.command_iteration_add(iteration)
    else:
        with pytest.raises(StartIntentError, match="work_write_scope_released"):
            store.resume_standalone(task)
    write_yaml_file(task_path, task)
    write_yaml_file(run_path, run)
    WorkHistoryCatalog(store.database, store.flow).synchronize()
    for member_status in ("done", "in_progress"):
        write_yaml_file(
            run_path, {**run, "tasks": [{"id": "task", "status": member_status}]}
        )
        code, output = core.run_command_capture(core.command_worker_run_collect, args)
        assert code == 1 and "work_write_scope_released" in output
        assert not receipt.exists()
        with pytest.raises(ExecutionError, match="work_write_scope_released"):
            repository.allocate_attempt(
                "run", "task", first.payload_json, generation=first.generation
            )
        assert repository.load_latest("run", "task") == first
    store.resume_standalone(task)
    second = repository.allocate_attempt(
        "run", "task", first.payload_json, generation=first.generation
    )
    assert second.key.attempt == 2


@pytest.mark.parametrize(
    "transition",
    [
        "early-run",
        "early-omitted",
        "late-run",
        "only-peer",
        "worker-prepare",
        "worker-start",
    ],
)
def test_closed_run_refusal_retires_every_affected_assignment(
    sql_manual: Any,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    from processforge_core.work.history_catalog import WorkHistoryCatalog
    from processforge_core.work.start_intent import StartIntentError
    from processforge_core.work.start_store import StartStore

    from .test_repository import payload

    root, args, _paths, task, state = sql_manual
    task["status"] = "in_progress"
    peer = {"id": "peer", "status": "in_progress", "run_id": "run"}
    run_path = core._work_paths.run_document(root, "run")
    members = [{"id": owner["id"], "status": "in_progress"} for owner in (task, peer)]
    run = {"id": "run", "status": "in_progress", "tasks": members}
    for owner in (task, peer):
        write_yaml_file(core._work_paths.assignment_document(root, owner["id"]), owner)
    write_yaml_file(run_path, run)
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    store = StartStore.open(root)
    store.initialize()
    catalog = WorkHistoryCatalog(store.database, store.flow)
    catalog.synchronize()
    for owner in (task, peer):
        store.resume_standalone(owner)
    repository = core._execution_storage(root).repository
    first = repository.load_latest("run", "task")
    peer_first = repository.allocate_attempt(
        "run", "peer", payload("peer"), generation=first.generation
    )
    assert first.key.attempt == peer_first.key.attempt == 1

    whole_run = transition != "only-peer"
    closed_members = [
        dict(member, status="done") if whole_run or member["id"] == "peer" else member
        for member in members
    ]
    closed_run: dict[str, Any] = {
        **run,
        "status": "completed" if whole_run else "in_progress",
        "tasks": [] if transition == "early-omitted" else closed_members,
    }
    if transition.startswith("worker-"):
        closed_run["process_execution"] = {"process_id": "fixture"}
    if transition != "late-run":
        write_yaml_file(run_path, closed_run)
    if transition.startswith("worker-"):
        command = (
            core.command_worker_run_prepare
            if transition == "worker-prepare"
            else core.command_worker_run_start
        )
        code, output = core.run_command_capture(command, args)
        assert code == 1 and "work_is_terminal" in output
    elif transition.startswith("early"):
        monkeypatch.setattr(
            core, "require_official_process_active", lambda *_args: None
        )
        with pytest.raises(SystemExit, match="work_is_terminal"):
            core.command_task_start(Namespace(project_root=str(root), task="peer"))
    elif transition == "late-run":

        def finish_during_start(
            _project: Path, event_type: str, **_fields: Any
        ) -> None:
            if event_type == "assignment.started":
                write_yaml_file(run_path, closed_run)

        monkeypatch.setattr(
            core, "require_official_process_active", lambda *_args: None
        )
        monkeypatch.setattr(
            core._process_event_recorder, "emit_process_event", finish_during_start
        )
        with pytest.raises(StartIntentError, match="work_write_scope_released"):
            core.command_task_start(Namespace(project_root=str(root), task="peer"))
        peer = core._worker_assignment_service.load(root, "peer")
    else:
        with pytest.raises(StartIntentError, match="work_write_scope_released"):
            store.resume_standalone(peer)
    write_yaml_file(run_path, run)
    catalog.synchronize()
    with pytest.raises(ExecutionError, match="work_write_scope_released"):
        repository.allocate_attempt(
            "run", "peer", peer_first.payload_json, generation=first.generation
        )
    store.resume_standalone(peer)
    assert (
        repository.allocate_attempt(
            "run", "peer", peer_first.payload_json, generation=first.generation
        ).key.attempt
        == 2
    )
    if whole_run:
        code, output = core.run_command_capture(core.command_worker_run_collect, args)
        assert code == 1 and "work_write_scope_released" in output
        assert (
            not (root / state["prepared_input"]["path"])
            .with_name("collection-receipt.json")
            .exists()
        )
        with pytest.raises(ExecutionError, match="work_write_scope_released"):
            repository.allocate_attempt(
                "run", "task", first.payload_json, generation=first.generation
            )
        store.resume_standalone(task)
    assert (
        repository.allocate_attempt(
            "run", "task", first.payload_json, generation=first.generation
        ).key.attempt
        == 2
    )


@pytest.mark.parametrize("failure", ["current-attempt", "partial-write"])
def test_refused_allocation_retains_other_assignment_completion(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from processforge_core.database import DatabaseError
    from processforge_core.work.history_catalog import WorkHistoryCatalog
    from processforge_core.work.start_store import StartStore

    from .test_repository import TOKEN, payload

    root, args, _, task, state = sql_manual
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    run_path = core._work_paths.run_document(root, "run")
    task = {**task, "status": "in_progress"}
    peer = {"id": "peer", "status": "in_progress", "run_id": "run"}
    members = [{"id": owner["id"], "status": "in_progress"} for owner in (task, peer)]
    run = {"id": "run", "status": "in_progress", "tasks": members}
    for owner in (task, peer):
        write_yaml_file(core._work_paths.assignment_document(root, owner["id"]), owner)
    write_yaml_file(run_path, run)
    store = StartStore.open(root)
    store.initialize()
    catalog = WorkHistoryCatalog(store.database, store.flow)
    catalog.synchronize()
    for owner in (task, peer):
        store.resume_standalone(owner)
    repository = core._execution_storage(root).repository
    first = repository.load_latest("run", "task")
    peer_first = repository.allocate_attempt(
        "run", "peer", payload("peer"), generation=first.generation
    )
    with monkeypatch.context() as during_allocation:
        if failure == "current-attempt":
            peer_first = repository.reserve_start(
                peer_first.key,
                expected_revision=peer_first.revision,
                generation=first.generation,
                launch_token=TOKEN,
            )
            error, reason = ExecutionError, "execution_activity_unknown"
        else:
            with store.database.read() as sql:
                session_type = type(sql)
            execute = session_type.execute

            def interrupt_after_head(session: Any, statement: Any) -> Any:
                result = execute(session, statement)
                if statement.text.startswith("INSERT INTO execution_heads"):
                    raise DatabaseError("database_constraint_failed")
                return result

            during_allocation.setattr(session_type, "execute", interrupt_after_head)
            error, reason = DatabaseError, "database_constraint_failed"
        write_yaml_file(
            run_path, {**run, "tasks": [{**members[0], "status": "done"}, members[1]]}
        )
        with pytest.raises(error, match=reason):
            repository.allocate_attempt(
                "run", "peer", peer_first.payload_json, generation=first.generation
            )
    assert repository.load_latest("run", "peer") == peer_first
    write_yaml_file(run_path, run)
    catalog.synchronize(rescan=True)
    code, output = core.run_command_capture(core.command_worker_run_collect, args)
    assert code == 1 and "work_write_scope_released" in output
    assert (
        not (root / state["prepared_input"]["path"])
        .with_name("collection-receipt.json")
        .exists()
    )
    with pytest.raises(ExecutionError, match="work_write_scope_released"):
        repository.allocate_attempt(
            "run", "task", first.payload_json, generation=first.generation
        )
    assert repository.load_latest("run", "task") == first
    store.resume_standalone(task)
    assert (
        repository.allocate_attempt(
            "run", "task", first.payload_json, generation=first.generation
        ).key.attempt
        == 2
    )
    if failure == "partial-write":
        assert (
            repository.allocate_attempt(
                "run", "peer", peer_first.payload_json, generation=first.generation
            ).key.attempt
            == 2
        )


def test_first_receipt_rechecks_run_after_worker_commit(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, args, _paths, task, state = sql_manual
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    original_commit = core._worker_phase_commit

    @contextmanager
    def complete_before_receipt(
        *commit_args: Any, **commit_kwargs: Any
    ) -> Iterator[None]:
        with original_commit(*commit_args, **commit_kwargs):
            final = Namespace(
                project_root=str(root),
                task=task["id"],
                summary="explicit fixture completion",
                artifact=[".pf/artifacts/report.md"],
                dry_run=False,
            )
            assert core.command_task_complete(final) == 0
            yield

    monkeypatch.setattr(core, "_worker_phase_commit", complete_before_receipt)
    assert core.command_worker_run_collect(args) == 1
    attempt = (root / state["prepared_input"]["path"]).parent
    assert not (attempt / "collection-receipt.json").exists()
    assert not (attempt / "collection-complete.json").exists()
    assert core._worker_assignment_service.load(root, task["id"])["status"] == "done"


def test_first_receipt_holds_the_project_writer_before_history_import(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from processforge_core.database import DatabaseError
    from processforge_core.work.start_store import StartStore

    root, _, _, task, state = sql_manual
    store = StartStore.open(root)
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    write_once = prepared_input.write_once
    checked = []

    def write(path: Path, contents: dict[str, Any]) -> str:
        if path.name == "collection-receipt.json":
            with pytest.raises(DatabaseError) as occupied:
                with store.database.transaction(deadline=time.monotonic() + 0.1):
                    pytest.fail("the first import could overtake the receipt")
            checked.append(occupied.value.code)
        return write_once(path, contents)

    monkeypatch.setattr(prepared_input, "write_once", write)
    prepared_input.collection_receipt(root, task, state, core)
    assert len(checked) == 1 and checked[0] in {
        "database_busy",
        "database_deadline_exceeded",
    }


@pytest.mark.parametrize("committed", [False, True], ids=["rolled-back", "committed"])
def test_first_collection_and_allocation_use_the_import_transaction(
    sql_manual: Any, committed: bool
) -> None:
    from processforge_core.work.history_catalog import WorkHistoryCatalog
    from processforge_core.work.start_intent import StartIntentError
    from processforge_core.work.start_store import StartStore

    root, args, _, task, state = sql_manual
    store = StartStore.open(root)
    store.initialize()
    catalog = WorkHistoryCatalog(store.database, store.flow)
    run_path = core._work_paths.run_document(root, "run")
    run = {
        "id": "run",
        "status": "in_progress",
        "tasks": [{"id": task["id"], "status": "in_progress"}],
    }
    write_yaml_file(run_path, run)
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    if committed:
        catalog.synchronize()
        (catalog.root / "ready").unlink()
        write_yaml_file(run_path, {**run, "status": "completed"})
        reason = "work_write_scope_released"
    else:
        broken = store.flow / "assignments/broken.yaml"
        broken.write_text("[", encoding="utf-8")
        with pytest.raises(StartIntentError):
            catalog.synchronize()
        broken.unlink()
        reason = "work_history_migration_required"
    repository = core._execution_storage(root).repository
    attempt = repository.load_latest("run", task["id"])
    code, output = core.run_command_capture(core.command_worker_run_collect, args)
    assert code == 1 and reason in output
    with pytest.raises(ExecutionError, match=reason):
        repository.allocate_attempt(
            "run", task["id"], attempt.payload_json, generation=attempt.generation
        )
    assert repository.load_latest("run", task["id"]) == attempt
    assert (
        not (root / state["prepared_input"]["path"])
        .with_name("collection-receipt.json")
        .exists()
    )
    catalog.synchronize()
    assert catalog.status()["status"] == "ready"


@pytest.mark.parametrize("entry", ["cli", "direct"])
@pytest.mark.parametrize("first", ["receipt", "completion"])
def test_first_receipt_and_tracked_run_publication_are_serialized(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch, entry: str, first: str
) -> None:
    from processforge_core.runtime import execution_admission
    from processforge_core.work.history_catalog import WorkHistoryCatalog
    from processforge_core.work.start_store import StartStore

    root, args, _, task, state = sql_manual
    run_path = core._work_paths.run_document(root, "run")
    task = {**task, "status": "in_progress"}
    run = {
        "id": "run",
        "status": "in_progress",
        "tasks": [{"id": task["id"], "status": "in_progress"}],
        "process_execution": {},
    }
    write_yaml_file(core._work_paths.assignment_document(root, task["id"]), task)
    write_yaml_file(run_path, run)
    store = StartStore.open(root)
    store.initialize()
    catalog = WorkHistoryCatalog(store.database, store.flow)
    catalog.synchronize()
    store.resume_standalone(task)
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("finished fixture body\n", encoding="utf-8")
    receipt = (root / state["prepared_input"]["path"]).with_name(
        "collection-receipt.json"
    )
    begin, contended, committed = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    errors: list[BaseException] = []
    ordering = []

    def complete() -> None:
        try:
            assert begin.wait(10)
            write_yaml_file(run_path, {**run, "status": "completed", "tasks": []})
            catalog.synchronize()
            ordering.append("completion")
        except BaseException as error:
            errors.append(error)
        finally:
            committed.set()

    publisher = threading.Thread(target=complete)
    real_lock = execution_admission.registry_file_lock

    @contextmanager
    def watched_lock(path: Path, **options: Any) -> Iterator[None]:
        if (
            threading.current_thread() is publisher
            and path == catalog.root / "publication"
        ):
            options["on_contention"] = contended.set
        with real_lock(path, **options):
            yield

    monkeypatch.setattr(execution_admission, "registry_file_lock", watched_lock)
    publish = prepared_input.publish_first_receipt
    write_once = prepared_input.write_once

    def before_guard(*values: Any, **options: Any) -> None:
        if first == "completion":
            begin.set()
            assert committed.wait(10)
        publish(*values, **options)

    def write(path: Path, contents: dict[str, Any]) -> str:
        if path == receipt:
            assert first == "receipt"
            begin.set()
            assert contended.wait(10)
        result = write_once(path, contents)
        if path == receipt:
            ordering.append("receipt")
        return result

    monkeypatch.setattr(prepared_input, "publish_first_receipt", before_guard)
    monkeypatch.setattr(prepared_input, "write_once", write)
    publisher.start()
    try:
        if entry == "cli":
            code, output = core.run_command_capture(
                core.command_worker_run_collect, args
            )
            assert code == (0 if first == "receipt" else 1), output
            if first == "completion":
                assert "work_write_scope_released" in output
        elif first == "receipt":
            prepared_input.collection_receipt(root, task, state, core)
        else:
            with pytest.raises(ExecutionError, match="work_write_scope_released"):
                prepared_input.collection_receipt(root, task, state, core)
    finally:
        begin.set()
        publisher.join(12)
    assert not publisher.is_alive() and not errors
    assert ordering == (
        ["receipt", "completion"] if first == "receipt" else ["completion"]
    )
    assert receipt.exists() == (first == "receipt")
    assert (
        store.pending_reason(
            run_path, task, required=False, active=True, executing=True
        )
        == "work_write_scope_released"
    )


@pytest.mark.parametrize("scenario", ["report", "no-report", "updated-context"])
@pytest.mark.parametrize(
    "closed_member", [False, True], ids=["terminal-run", "terminal-member"]
)
def test_terminal_run_refuses_first_collection_of_nonblocking_task(
    sql_manual: Any, scenario: str, closed_member: bool
) -> None:
    root, args, paths, task, state = sql_manual
    run_path = core._work_paths.run_document(root, "run")
    run = core.load_run(root, "run")
    run.update(
        status="in_progress" if closed_member else "completed",
        tasks=[
            {
                "id": task["id"],
                "status": "done" if closed_member else task["status"],
                "blocking": False,
            }
        ],
    )
    write_yaml_file(run_path, run)
    if scenario != "no-report":
        report = root / ".pf/artifacts/report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("finished nonblocking task\n", encoding="utf-8")
    if scenario == "updated-context":
        capsule_path = core.assignment_capsule_path(root, task["id"])
        capsule = core.load_yaml_document(capsule_path)
        capsule["execution_contract"]["identity"]["context_id"] = "next-fixture-context"
        write_yaml_file(capsule_path, capsule)
    existing = core._observation_bytes(paths["collection"])
    repository = core._execution_storage(root).repository
    before = repository.load_latest("run", "task")
    code, output = core.run_command_capture(core.command_worker_run_collect, args)
    assert (
        code == 1
        and ("work_write_scope_released" if closed_member else "work_is_terminal")
        in output
    )
    attempt = (root / state["prepared_input"]["path"]).parent
    assert not (attempt / "collection-receipt.json").exists()
    assert not (attempt / "collection-complete.json").exists()
    assert not list(attempt.glob("collect-block-*.json"))
    assert core._observation_bytes(paths["collection"]) == existing
    assert repository.load_latest("run", "task") == before


@pytest.mark.parametrize("stopping", [False, True])
def test_actual_start_waits_for_heavy_planner_without_holding_workplace_gate(
    sql_manual: Any, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    root, args, _paths, task, state = sql_manual
    workplace = root / "fixture-workplace"
    write_yaml_file(workplace / "workplace.yaml", {"id": "fixture-workplace"})
    write_yaml_file(
        root / ".pf/process-forge.local.yaml",
        {"workplace": {"manifest": (workplace / "workplace.yaml").as_posix()}},
    )
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("real planner proof\n" * 4096, encoding="utf-8")
    proof_started, release_proof, start_try = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    original_outputs = prepared_input.output_records
    original_lock = core.worker_run_lifecycle_lock
    original_register = host.register_worker_project
    registered: list[Path] = []
    failures: list[BaseException] = []
    start_results: list[int] = []

    def output_proof(*proof_args: Any, **proof_kwargs: Any) -> Any:
        proof_started.set()
        assert release_proof.wait(timeout=10)
        return original_outputs(*proof_args, **proof_kwargs)

    @contextmanager
    def lifecycle(*lock_args: Any, **lock_kwargs: Any) -> Iterator[Any]:
        if lock_kwargs.get("timeout_seconds") == 0.0:
            start_try.set()
        with original_lock(*lock_args, **lock_kwargs) as held:
            yield held

    def register(
        selected_workplace: Path, selected_project: Path, selected_core: Any
    ) -> None:
        registered.append(selected_project)
        original_register(selected_workplace, selected_project, selected_core)

    monkeypatch.setattr(prepared_input, "output_records", output_proof)
    monkeypatch.setattr(core, "worker_run_lifecycle_lock", lifecycle)
    monkeypatch.setattr(host, "register_worker_project", register)

    def planner() -> None:
        try:
            with core._worker_planning_phase(root, "run", "task"):
                prepared_input.collection_receipt(root, task, state, core)
        except BaseException as error:
            failures.append(error)

    def start() -> None:
        try:
            start_results.append(core.command_worker_run_start(args))
        except BaseException as error:
            failures.append(error)

    planning_thread, start_thread = (
        threading.Thread(target=planner),
        threading.Thread(target=start),
    )
    planning_thread.start()
    try:
        assert proof_started.wait(timeout=10), failures
        start_thread.start()
        assert start_try.wait(timeout=10), failures
        independent_admission(root, workplace)
        assert not registered, "start registered before acquiring its task lock"
        if stopping:
            service = workplace / "runtime/pf-runtime/service.json"
            service.parent.mkdir(parents=True, exist_ok=True)
            service.write_text('{"status":"stopping"}', encoding="utf-8")
    finally:
        release_proof.set()
        planning_thread.join(timeout=15)
        if start_thread.ident is not None:
            start_thread.join(timeout=15)
    assert not planning_thread.is_alive() and not start_thread.is_alive()
    assert not failures, failures
    assert start_results == ([1] if stopping else [0])
    assert len(registered) == (0 if stopping else 1)
