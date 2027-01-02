"""Crash gaps, uncertainty, collection, stale receipts and process identity."""

from __future__ import annotations

import json
import os
import socket
import sys
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from processforge_core.executions.model import ExecutionError, ExecutionObservation
from processforge_core.executions.service import ExecutionService
from processforge_core.runtime import process_identity

from .test_repository import (
    PROCESS,
    STAMP,
    Harness,
    receipt,
)
from .test_repository import (
    harness as harness,
)
from .test_repository import (
    isolated_path as isolated_path,
)


def test_controller_death_and_exit_without_tree_proof_stay_current(
    harness: Harness,
) -> None:
    """Keep current ownership when a controller exits without tree proof."""
    starting = harness.start()
    # No TTL reclamation: losing the controller before Popen/attach stays current.
    assert harness.repo.current().records == (starting,)
    service = ExecutionService(harness.repo)
    running = service.observe(
        receipt(starting, "process"), expected_revision=2, generation=1
    )
    unresolved = service.observe(
        receipt(running, "exit", exit_code=0), expected_revision=3, generation=1
    )
    assert unresolved.phase == "unresolved" and len(harness.repo.current().records) == 1
    assert service.payload(unresolved)["status"] == "running"
    absent = service.observe(
        receipt(unresolved, "absence", tree_absent=True),
        expected_revision=4,
        generation=1,
    )
    assert absent.outcome == "completed" and harness.repo.current().records == ()
    assert absent.history_seq == 1


def test_untrustworthy_exit_does_not_invent_success(harness: Harness) -> None:
    """Avoid reporting success from an unverified process exit."""
    starting = harness.start()
    absent = harness.repo.apply_observation(
        receipt(starting, "absence", tree_absent=True),
        expected_revision=2,
        generation=1,
    )
    assert absent.outcome == "unknown_exit"
    assert (
        json.loads(absent.payload_json)["status"] == "unknown_exit"
    )  # Existing adapter status.
    assert json.loads(absent.payload_json)["exit_code"] is None


def test_unattached_absence_and_spawn_failure(harness: Harness) -> None:
    """Distinguish unattached absence from confirmed spawn failure."""
    record = harness.start()
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        harness.repo.apply_observation(
            receipt(record, "absence", process=None, tree_absent=True),
            expected_revision=2,
            generation=1,
        )
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        harness.repo.apply_observation(
            receipt(record, "spawn_failed", process=None),
            expected_revision=2,
            generation=1,
        )
    absent = harness.repo.apply_observation(
        receipt(record, "spawn_failed", process=None, tree_absent=True),
        expected_revision=2,
        generation=1,
    )
    assert (
        absent.outcome == "failed"
        and absent.process is None
        and absent.history_seq == 1
    )
    assert harness.repo.current().records == ()


def test_heartbeat_timestamp_is_evidence_not_observation_clock(
    harness: Harness,
) -> None:
    """Keep the worker heartbeat timestamp distinct from observation time."""
    record = harness.start()
    first = harness.repo.apply_observation(
        receipt(record, "heartbeat", 10), expected_revision=2, generation=1
    )
    second = harness.repo.apply_observation(
        receipt(first, "heartbeat", 11, observed_at="2026-10-24T15:59:00+00:00"),
        expected_revision=3,
        generation=1,
    )
    assert json.loads(second.payload_json)["last_heartbeat_at"] == STAMP
    old = harness.repo.apply_observation(
        receipt(second, "heartbeat", 9), expected_revision=1, generation=1
    )
    assert old == second


def test_collection_refusal_failure_replay_do_not_revive(harness: Harness) -> None:
    """Keep execution terminal through refused, failed and replayed collection."""
    done = harness.finish(harness.start())
    refused = harness.repo.record_collection(
        done.key,
        "refused",
        done.payload_json,
        expected_revision=done.revision,
        generation=1,
    )
    assert refused.outcome == "completed"
    assert json.loads(refused.payload_json)["status"] == "completed"
    failed = harness.repo.record_collection(
        done.key,
        "failed",
        refused.payload_json,
        expected_revision=refused.revision,
        generation=1,
    )
    assert json.loads(failed.payload_json)["status"] == "failed"
    assert harness.repo.current().records == ()
    with pytest.raises(ExecutionError, match="stale_revision"):
        harness.repo.record_collection(
            done.key,
            "collected",
            done.payload_json,
            expected_revision=done.revision,
            generation=1,
        )
    late = harness.repo.apply_observation(
        receipt(failed, "heartbeat", 5), expected_revision=failed.revision, generation=1
    )
    assert late.phase == "absent" and late.history_seq == done.history_seq
    assert harness.repo.current().records == ()


def test_pid_birth_mismatch_never_attaches(harness: Harness) -> None:
    """Refuse process attachment when PID birth identity differs."""
    start = harness.start()
    attached = harness.repo.apply_observation(
        receipt(start, "process"), expected_revision=2, generation=1
    )
    for kind in ("exit", "heartbeat", "absence"):
        observation = ExecutionObservation(
            attached.key,
            attached.launch_token or "",
            kind,
            0,
            "sha256:" + "c" * 64,
            replace(PROCESS, birth_id="replacement"),
            STAMP,
            tree_absent=True,
        )
        with pytest.raises(ExecutionError, match="execution_identity_conflict"):
            harness.repo.apply_observation(
                observation, expected_revision=3, generation=1
            )
    assert harness.repo.current().records == (attached,)


def test_real_os_birth_and_tree_cannot_be_inferred() -> None:
    """Distinguish observed birth identity from unproved tree identity."""
    current = process_identity.capture_process(os.getpid())
    assert current is not None and current.birth_id
    assert process_identity.probe_process(current) == "same"
    assert process_identity.tree_absence(current) is False
    reused = replace(current, birth_id="old-incarnation", tree_id="verified-owned-tree")
    assert process_identity.probe_process(reused) == "absent"
    assert process_identity.tree_absence(reused) is None
    assert (
        process_identity.tree_absence(reused, owned_tree_probe=lambda _: False) is False
    )
    assert (
        process_identity.tree_absence(reused, owned_tree_probe=lambda _: True) is True
    )
    assert (
        process_identity.probe_process(replace(current, host_id="foreign-host"))
        == "unknown"
    )


def test_denied_process_probe_remains_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep process activity unknown when the native probe is denied."""

    def denied(pid: int, *, tree_id: str | None = None) -> None:
        raise ExecutionError("execution_activity_unknown")

    monkeypatch.setattr(process_identity, "capture_process", denied)
    identity = replace(PROCESS, host_id=socket.gethostname())
    assert process_identity.probe_process(identity) == "unknown"
    assert (
        process_identity.tree_absence(identity, owned_tree_probe=lambda _: True) is None
    )


def test_linux_parser_handles_comm_parentheses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parse Linux process names that include parentheses."""

    def text(path: Path, encoding: str) -> str:
        if path.name == "boot_id":
            return "boot-identity\n"
        return "123 (worker (odd name)) S " + " ".join(["0"] * 18 + ["56789", "0", "0"])

    monkeypatch.setattr(Path, "read_text", text)
    observed = process_identity._linux_identity(123, "host", None)
    assert observed is not None
    assert (
        observed.birth_id == "linux-start-ticks:56789"
        and observed.boot_id == "boot-identity"
    )


def test_private_prepared_finalization_and_stale_cas(harness: Harness) -> None:
    """Finalize private prepared input only with the current compare-and-swap."""
    from processforge_core.executions.projection import canonical_json

    from .test_repository import payload

    template = json.loads(payload())
    template["status"] = "planned"
    planned = harness.repo.allocate_attempt(
        "run", "task", canonical_json(template), generation=1
    )
    ready_payload = dict(
        template,
        status="ready",
        prepared_input={
            "path": "attempts/1/prepared-input.json",
            "checksum": "sha256:" + "a" * 64,
        },
    )
    ready = harness.repo._finalize_prepared(planned, canonical_json(ready_payload))
    assert ready.revision == 2 and ready.phase == "prepared"
    assert not harness.repo.current().records and ready.history_seq is None
    with pytest.raises(ExecutionError, match="stale_revision"):
        harness.repo._finalize_prepared(planned, canonical_json(ready_payload))
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        harness.repo._finalize_prepared(ready, canonical_json(ready_payload))


@pytest.mark.parametrize("collection", ["collected", "failed", "refused"])
def test_private_manual_collection_never_invents_execution(
    harness: Harness, collection: Literal["collected", "failed", "refused"]
) -> None:
    """Collect private manual output without inventing an execution record."""
    from processforge_core.executions.projection import (
        canonical_json,
        projected_payload,
    )

    from .test_repository import payload

    manual = json.loads(payload())
    manual["status"] = "manual_required"
    record = harness.repo.allocate_attempt(
        "run", "task", canonical_json(manual), generation=1
    )
    changed = harness.repo._collect_manual(record, collection)
    assert changed.collection == collection and changed.phase == "prepared"
    assert (
        changed.outcome
        is changed.history_seq
        is changed.launch_token
        is changed.process
        is None
    )
    assert projected_payload(changed)["status"] == (
        "failed" if collection == "failed" else "manual_required"
    )
    assert harness.repo.current().records == ()
    assert harness.repo.page_history().records == ()
    with pytest.raises(ExecutionError, match="stale_revision"):
        harness.repo._collect_manual(record, collection)


@pytest.mark.parametrize("status", ["ready", "manual_required"])
def test_private_cancel_before_reservation_has_no_physical_history(
    harness: Harness, status: str
) -> None:
    """Keep physical history empty when cancelling before reservation."""
    from processforge_core.executions.projection import (
        canonical_json,
        projected_payload,
    )

    from .test_repository import payload

    template = json.loads(payload())
    template["status"] = status
    record = harness.repo.allocate_attempt(
        "run", "task", canonical_json(template), generation=1
    )
    cancelled = harness.repo._update_unlaunched(
        record, status="cancelled", reason="stop requested", finished_at=STAMP
    )
    assert (
        cancelled.phase == "prepared"
        and projected_payload(cancelled)["status"] == "cancelled"
    )
    assert cancelled.history_seq is cancelled.outcome is cancelled.launch_token is None
    assert harness.repo.current().records == harness.repo.page_history().records == ()
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        harness.repo.reserve_start(
            cancelled.key,
            expected_revision=cancelled.revision,
            generation=1,
            launch_token="f" * 32,
        )


@pytest.mark.parametrize(
    "scenario",
    ["single", "descendant"] + (["headless"] if sys.platform == "win32" else []),
)
def test_native_wrapper_authenticated_tree_receipts(
    isolated_path: Path, scenario: str
) -> None:
    """Keep tree receipts valid with descendants and consoleless wrappers."""
    import hashlib
    import subprocess
    import sys
    import time
    from uuid import uuid4

    import prepared_executor
    import processforge as core

    from processforge_core.executions.projection import canonical_json

    from .test_repository import make_harness, payload

    root = isolated_path
    attempt = root / ".pf/runtime/agent-runs/run/task/attempts/1"
    attempt.mkdir(parents=True)
    document = {
        "schema_version": 1,
        "kind": "pf.prepared-input",
        "project_root": str(root),
        "identity": {
            "project_id": "project",
            "run_id": "run",
            "assignment_id": "task",
            "context_id": "context",
            "attempt": 1,
        },
        "input": {},
    }
    manifest = attempt / "prepared-input.json"
    raw = canonical_json(document).encode()
    manifest.write_bytes(raw)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    token = uuid4().hex
    environment = dict(os.environ)
    for name in ("PF_CONFIGURATION_SNAPSHOT_PATH", "PF_CONFIGURATION_SNAPSHOT_SHA256"):
        environment.pop(name, None)
    environment.update(
        PF_PROJECT_ROOT=str(root),
        PF_WORKER_RUN_ID="run",
        PF_WORKER_TASK_ID="task",
        PF_WORKER_ATTEMPT="1",
        PF_PREPARED_INPUT_FILE=str(manifest),
        PF_PREPARED_INPUT_SHA256=digest,
    )
    environment.update(
        dict(
            zip(
                prepared_executor._LAUNCH_ENV,
                ("project", "run", "task", "1", token),
                strict=True,
            )
        )
    )
    descendant = scenario == "descendant"
    flags = 0
    interpreter = sys.executable
    script = "import time; time.sleep(0.2)"
    if sys.platform == "win32" and scenario == "headless":
        # Model a GUI wrapper without requiring pythonw or a venv launcher.
        flags = subprocess.DETACHED_PROCESS
        interpreter = getattr(sys, "_base_executable", sys.executable)
        script = (
            "import ctypes, sys\n"
            "window = ctypes.windll.kernel32.GetConsoleWindow\n"
            "window.restype = ctypes.c_void_p\n"
            "assert not ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(window()))\n"
            "assert sys.stdin.buffer.read(1) == b''\n"
            "print('output')\n"
            "print('diagnostic', file=sys.stderr)\n"
        )
    descendant_ready = attempt / "descendant-ready"
    descendant_release = attempt / "descendant-release"
    if descendant:
        descendant_script = (
            "import sys\n"
            "import time\n"
            "from pathlib import Path\n"
            "ready, release = map(Path, sys.argv[1:])\n"
            "ready.touch()\n"
            "deadline = time.monotonic() + 30\n"
            "while not release.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
        )
        descendant_args = [
            "-B",
            "-c",
            descendant_script,
            str(descendant_ready),
            str(descendant_release),
        ]
        script = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, *{descendant_args!r}])"
        )
    wrapper = Path(prepared_executor.__file__)
    argv = [
        interpreter,
        "-B",
        str(wrapper),
        "--prepared-input",
        str(manifest),
        "--prepared-sha256",
        digest,
        "--heartbeat",
        str(attempt / "heartbeat.json"),
        "--exit-path",
        str(attempt / "exit.json"),
        "--",
        sys.executable,
        "-B",
        "-c",
        script,
    ]
    with (
        (attempt / "wrapper.stdout").open("wb") as stdout,
        (attempt / "wrapper.stderr").open("wb") as stderr,
    ):
        # Exercise authenticated native containment on both operating systems.
        # Direct Popen does not supply the Windows inherited Job handle either.
        from pf_native_control import spawn_owned

        child = spawn_owned(
            argv,
            token=token,
            env=environment,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
        )
        try:
            if descendant:
                linux = sys.platform.startswith("linux")
                process_receipt = attempt / "process.json"
                deadline = time.monotonic() + 12
                while (
                    child.poll() is None
                    and time.monotonic() < deadline
                    and (
                        not descendant_ready.is_file()
                        or (linux and not process_receipt.is_file())
                    )
                ):
                    time.sleep(0.02)
                assert descendant_ready.is_file(), (
                    attempt / "wrapper.stderr"
                ).read_text()
                assert child.poll() is None
                if linux:
                    from processforge_core.executions.model import ProcessIdentity

                    assert process_receipt.is_file(), (
                        attempt / "wrapper.stderr"
                    ).read_text()
                    identity = ProcessIdentity(
                        **json.loads(process_receipt.read_text())["process"]
                    )
                    assert prepared_executor.owned_tree_absent(identity) is False
                else:
                    assert not (attempt / "exit.json").exists()
                descendant_release.touch()
            assert child.wait(timeout=12) == 0, (attempt / "wrapper.stderr").read_text()
        finally:
            if descendant:
                descendant_release.touch()
            if child.poll() is None:
                child.kill()
                child.wait()
    if scenario == "headless":
        assert (attempt / "wrapper.stdout").read_text().strip() == "output"
        assert (attempt / "wrapper.stderr").read_text().strip() == "diagnostic"
    hroot = root / "sql"
    hroot.mkdir()
    harness = make_harness(hroot)
    template = json.loads(payload())
    template["heartbeat_path"] = (
        (attempt / "heartbeat.json").relative_to(root).as_posix()
    )
    prepared = harness.repo.allocate_attempt(
        "run", "task", canonical_json(template), generation=1
    )
    reserved = harness.repo.reserve_start(
        prepared.key, expected_revision=1, generation=1, launch_token=token
    )
    attached = core._sql_receipt(root, attempt / "process.json", reserved, "process")
    assert attached is not None and attached.process is not None
    # Windows venv launchers may delegate to a different native Python PID.
    assert attached.process.pid > 0 and attached.process.birth_id
    record = harness.repo.apply_observation(attached, expected_revision=2, generation=1)
    exit_receipt = core._sql_receipt(root, attempt / "exit.json", record, "exit")
    assert exit_receipt is not None
    assert exit_receipt.exit_code == 0
    record = harness.repo.apply_observation(
        exit_receipt, expected_revision=record.revision, generation=1
    )
    assert record.phase == "unresolved" and harness.repo.current().records
    assert record.process is not None
    deadline = time.monotonic() + 5
    while (
        time.monotonic() < deadline
        and prepared_executor.owned_tree_absent(record.process) is not True
    ):
        time.sleep(0.02)
    assert prepared_executor.owned_tree_absent(record.process) is True
    receipt = json.loads((attempt / "heartbeat.json").read_bytes())
    receipt["attempt"] = 2
    (attempt / "heartbeat.json").write_text(canonical_json(receipt))
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        core._sql_receipt(root, attempt / "heartbeat.json", record, "heartbeat")


@pytest.fixture
def sql_cli_fixture(
    isolated_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    """Real CLI/SQL/native I/O, with the upstream Work-context boundary isolated."""
    import argparse
    import sys
    from uuid import uuid4

    import processforge as core
    from pf_runtime import host

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.configuration import DeviceConfigurationSource
    from processforge_core.database import (
        Database,
        DatabaseIdentity,
        DatabaseTarget,
        SchemaManager,
        SQLiteDriver,
        SqlStatement,
    )
    from processforge_core.executions.schema import EXECUTION_SCHEMA
    from processforge_core.executions.sqlite_repository import SQLiteExecutionRepository
    from processforge_core.prepared import input as prepared_input
    from processforge_core.runtime.drivers import RuntimeDriverDefinitionPolicy
    from processforge_core.work import context
    from processforge_core.work.paths import WorkPaths

    root = isolated_path
    monkeypatch.setattr(
        DeviceConfigurationSource,
        "default_path",
        staticmethod(lambda: root / "device.yaml"),
    )
    flow = root / ".pf"
    flow.mkdir()
    write_yaml_file(flow / "process-forge.yaml", {"project": {"id": "project"}})
    store_id = uuid4().hex
    database = Database(
        SQLiteDriver(),
        DatabaseTarget(
            flow / "data/pf.sqlite3", DatabaseIdentity(store_id, "project", "project")
        ),
    )
    SchemaManager().initialize(database, (EXECUTION_SCHEMA,))
    with database.transaction() as session:
        session.execute(
            SqlStatement(
                "INSERT INTO execution_state VALUES(1,'project',1,'sql','ready','complete',0,1,NULL,NULL)"
            )
        )
    repository = SQLiteExecutionRepository(database, "project")
    core._core_common_json_io.json_write(
        flow / "data/execution-storage.json",
        {
            "schema_version": 1,
            "project_id": "project",
            "store_id": store_id,
            "profile_id": "project_main",
            "target_relative_path": "data/pf.sqlite3",
        },
    )
    run_id = getattr(request, "param", "run")
    task = {
        "id": "task",
        "run_id": run_id,
        "title": "SQL fixture",
        "status": "running",
        "allowed_files": [".pf/artifacts/report.md"],
        "required_outputs": [
            {"id": "report", "path": ".pf/artifacts/report.md", "required": True}
        ],
        "expected_report": {"artifact": ".pf/artifacts/report.md"},
    }
    paths = WorkPaths()
    write_yaml_file(paths.assignment_document(root, "task"), task)
    write_yaml_file(
        paths.run_document(root, run_id),
        {"process_execution": {}, "status": "running"},
    )
    identity = {
        "project_id": "project",
        "run_id": run_id,
        "assignment_id": "task",
        "context_id": "fixture-context",
    }
    capsule = {"execution_contract": {"identity": identity}}
    write_yaml_file(core.assignment_capsule_path(root, "task"), capsule)
    semantic = {
        "identity": identity,
        "outputs": {
            "expected_report": task["expected_report"],
            "required_outputs": task["required_outputs"],
        },
        "resources": {"grants": {}},
    }
    monkeypatch.setattr(
        context, "validate_execution_contract", lambda *a, **k: {"status": "valid"}
    )
    monkeypatch.setattr(prepared_input, "semantic_input", lambda *a, **k: semantic)
    monkeypatch.setattr(
        core, "existing_capsule_status", lambda *a: ("fresh", "fixture-capsule")
    )
    monkeypatch.setattr(
        core._process_event_recorder, "emit_process_event", lambda *a, **k: {}
    )
    monkeypatch.setattr(core, "emit_worker_completion_event", lambda *a, **k: {})
    monkeypatch.setattr(
        host,
        "ingest_event",
        lambda *a: {"accepted": True, "chat_message_ids": ["fixture-message"]},
    )
    monkeypatch.setattr(
        core._worker_plan_validation_service, "subagent_outputs", lambda *a: []
    )
    driver = RuntimeDriverDefinitionPolicy().default_documents()["generic-shell"]
    driver["id"] = "fixture-shell"
    driver["security"]["require_explicit_executable"] = False
    driver["environment"]["inherit"] = False
    driver["environment"].setdefault("variables", {})["PYTHONDONTWRITEBYTECODE"] = "1"
    script = "import os,pathlib; p=pathlib.Path(os.environ['PF_PROJECT_ROOT'])/'.pf/artifacts/report.md'; p.parent.mkdir(parents=True,exist_ok=True); p.write_text('# fixture result',encoding='utf-8')"
    driver["command"] = {
        "executable": sys.executable,
        "args": ["-c", script],
        "model_args": [],
    }
    driver_path = flow / "runtime/fixture-driver.yaml"
    write_yaml_file(driver_path, driver)
    args = argparse.Namespace(
        project_root=str(root),
        task="task",
        driver=str(driver_path),
        executable=None,
        model=None,
        reasoning_effort=None,
        detach=False,
    )
    return root, repository, args, driver_path


@pytest.mark.parametrize("sql_cli_fixture", ["selected--2"], indirect=True)
def test_sql_suffixed_work_manual_collection_and_replay(sql_cli_fixture):
    """Collect the existing physical attempt while retaining the exact Work."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.runtime.drivers import RuntimeDriverDefinitionPolicy

    root, repository, args, driver_path = sql_cli_fixture
    driver = RuntimeDriverDefinitionPolicy().default_documents()["manual"]
    driver["id"] = "fixture-manual"
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    prepared = repository.load_latest("selected-2", "task")
    assert prepared.key.attempt == 1 and prepared.phase == "prepared"
    assert repository.load_latest("selected--2", "task") is None
    attempt = root / ".pf/runtime/agent-runs/selected-2/task/attempts/1"
    document = json.loads((attempt / "prepared-input.json").read_bytes())
    assert document["identity"]["run_id"] == "selected--2"
    assert (root / ".pf/runs/selected--2/worker-prompts/task.md").is_file()
    assert core.command_worker_run_start(args) == 0
    report = root / ".pf/artifacts/report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("manual report", encoding="utf-8")
    assert core.command_worker_run_collect(args) == 0
    collected = repository.load_latest("selected-2", "task")
    assert collected.key == prepared.key and collected.collection == "collected"
    assert core.command_worker_run_collect(args) == 0
    assert repository.load_latest("selected-2", "task") == collected
    assert not (root / ".pf/runs/selected-2").exists()
    assert not (root / ".pf/runtime/agent-runs/selected--2").exists()


@pytest.mark.parametrize("sql_cli_fixture", ["selected--2"], indirect=True)
@pytest.mark.parametrize("with_neighbour", [False, True])
def test_sql_suffixed_work_supervisor_observes_reserved_attempt(
    sql_cli_fixture, with_neighbour
):
    """Drain and tick must find the same SQL reservation before any new start."""
    from argparse import Namespace
    from unittest.mock import patch

    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    root, repository, args, driver_path = sql_cli_fixture
    run_id = "selected--2"
    task = core._worker_assignment_service.load(root, "task")
    task["status"] = "open"
    write_yaml_file(core._work_paths.assignment_document(root, "task"), task)
    selected = core._work_paths.run_document(root, run_id)
    run = core.load_run(root, run_id)
    run["tasks"] = [{"id": "task", "status": "open"}]
    write_yaml_file(selected, run)
    write_yaml_file(
        selected.with_name("orchestrator-plan.yaml"),
        {"runtime": {"max_parallel_workers": 2}},
    )
    neighbour = core._work_paths.run_document(root, "selected-2")
    if with_neighbour:
        write_yaml_file(neighbour, {"tasks": [{"id": "other"}]})
        before = neighbour.read_bytes()
    driver = core.load_yaml_document(driver_path)
    driver["limits"]["timeout_seconds"] = 2
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    prepared = repository.load_latest("selected-2", "task")
    reserved = repository.reserve_start(
        prepared.key,
        expected_revision=prepared.revision,
        generation=prepared.generation,
        launch_token="a" * 32,
    )
    assert reserved.phase == "starting"
    assert core.supervisor_pending_drain_task_ids(root, [run_id]) == ["task"]
    assert core.supervisor_final_drain_timeout(root, [run_id]) == 2
    # Hold the observation at the committed pre-spawn state. The repository,
    # worker selection and Supervisor scheduling are real.
    with (
        patch.object(core, "_observe_sql_locked", return_value=reserved) as observe,
        patch.object(core, "prepare_worker_run") as prepare,
        patch.object(core, "command_worker_run_start") as start,
    ):
        result = core.supervisor_tick_result(
            Namespace(project_root=str(root), run=run_id)
        )
    assert observe.call_count == 1 and observe.call_args.args[2] == reserved
    assert result["runs"] == [run_id]
    assert result["observed"] == result["running"] == ["task"]
    assert not result["started"] and not result["failed"]
    prepare.assert_not_called()
    start.assert_not_called()
    assert repository.load_latest("selected-2", "task") == reserved
    assert neighbour.exists() == with_neighbour
    if with_neighbour:
        assert neighbour.read_bytes() == before


def test_real_sql_cli_prepare_start_status_collect_and_replay(sql_cli_fixture, capsys):
    """Run the actual SQL-backed CLI lifecycle through collection and replay."""
    from unittest.mock import patch

    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    planned = repository.load_latest("run", "task")
    assert planned.phase == "prepared" and planned.revision == 2
    repo = type(repository)
    with (
        patch.object(
            ExecutionService,
            "observe",
            autospec=True,
            side_effect=ExecutionService.observe,
        ) as observe,
        patch.object(
            repo, "apply_observation", autospec=True, side_effect=repo.apply_observation
        ) as apply,
    ):
        assert core.command_worker_run_start(args) == 0
    proofs = [call.args[1] for call in observe.call_args_list]
    assert {"process", "exit", "absence"} <= {proof.receipt_kind for proof in proofs}
    assert proofs == [call.args[1] for call in apply.call_args_list]
    finished = repository.load_latest("run", "task")
    assert finished.phase == "absent" and finished.outcome == "completed"
    status = core._work_paths.worker_run(root, "run", "task")["status"]
    status.write_text('{"status":"running","attempt":999}')
    assert core.command_worker_run_status(args) == 0
    assert core.load_agent_run_state(root, "run", "task")["attempt"] == 1
    with patch.object(
        ExecutionService,
        "record_collection",
        autospec=True,
        side_effect=ExecutionService.record_collection,
    ) as collect:
        assert core.command_worker_run_collect(args) == 0
    collect.assert_called_once()
    captured = collect.call_args_list[0].args[1]
    assert captured.key == finished.key
    assert repository.load_latest("run", "task").collection == "collected"
    saved = repository.load(finished.key)
    assert saved.revision == captured.revision + 1
    assert core.command_worker_run_collect(args) == 0
    assert repository.load(finished.key) == saved
    assert "COLLECTED:" in capsys.readouterr().out
    assert not repository.current().records


def test_sql_recollect_missing_report_keeps_capture(sql_cli_fixture, capsys):
    """A missing file on explicit recheck must not downgrade an earlier capture."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    assert core.command_worker_run_start(args) == 0
    assert core.command_worker_run_collect(args) == 0
    saved = repository.load_latest("run", "task")
    assert saved.collection == "collected"
    state = core.load_agent_run_state(root, "run", "task")
    attempt = (root / state["prepared_input"]["path"]).parent
    receipt = attempt / "collection-receipt.json"
    completion = attempt / "collection-complete.json"
    before = receipt.read_bytes(), completion.read_bytes()
    (root / ".pf/artifacts/report.md").unlink()
    assert core.command_worker_run_collect(args) == 1
    assert "FAIL: receipt_conflict" in capsys.readouterr().out
    assert repository.load(saved.key) == saved
    assert (receipt.read_bytes(), completion.read_bytes()) == before


@pytest.mark.parametrize("cancel", [False, True])
def test_real_sql_cli_manual_collect_or_unlaunched_stop(
    sql_cli_fixture, cancel, capsys
):
    """Handle manual collection and stop of an unlaunched SQL execution."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.runtime.drivers import RuntimeDriverDefinitionPolicy

    root, repository, args, driver_path = sql_cli_fixture
    driver = RuntimeDriverDefinitionPolicy().default_documents()["manual"]
    driver["id"] = "fixture-manual"
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    if cancel:
        assert core.command_worker_run_stop(args) == 0
        assert core.command_worker_run_stop(args) == 0
        assert core.load_agent_run_state(root, "run", "task")["status"] == "cancelled"
    else:
        assert core.command_worker_run_start(args) == 0
        report = root / ".pf/artifacts/report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("manual report")
        assert core.command_worker_run_collect(args) == 0
        assert core.command_worker_run_collect(args) == 0
        assert repository.load_latest("run", "task").collection == "collected"
    record = repository.load_latest("run", "task")
    assert (
        record.phase == "prepared"
        and record.launch_token
        is record.process
        is record.outcome
        is record.history_seq
        is None
    )
    assert repository.current().records == repository.page_history().records == ()


@pytest.mark.parametrize("history,current", [(0, 0), (510, 3)])
def test_scale_tool_uses_actual_guard_routes(
    isolated_path: Path, history: int, current: int
) -> None:
    """Exercise production guard paths in the worker storage scale fixture."""
    from smoke_worker_storage_scale import case

    result = case(isolated_path, history, current)
    assert result["running"] == current
    assert result["attempt_rows"] == 2 * current
    assert result["terminal_files_read"] == result["terminal_rows_visited"] == 0


def test_old_prepared_input_launches_without_new_native_grants(sql_cli_fixture):
    """Launch old prepared inputs without adding native grants."""
    import processforge as core

    from processforge_core.executions.projection import canonical_json
    from processforge_core.prepared import input as prepared_input

    root, repository, args, _driver = sql_cli_fixture
    task = core._worker_assignment_service.load(root, "task")
    capsule = core.load_yaml_document(core.assignment_capsule_path(root, "task"))
    document = prepared_input.build(root, task, capsule, 1, core)
    assert "native_launch" not in document
    attempt_root = (
        core._work_paths.worker_run(root, "run", "task")["root"] / "attempts/1"
    )
    path = attempt_root / "prepared-input.json"
    reference = {
        "path": path.relative_to(root).as_posix(),
        "checksum": prepared_input.digest(prepared_input.encoded(document)),
    }
    prepared_input.write_once(path, document)
    original = path.read_bytes()
    driver = core._runtime_driver_selection_service.for_task(root, task, args.driver)
    command, paths = core._worker_command_builder.build(
        root, task, driver, attempt=1, prepared_input=reference
    )
    payload = core._agent_run_payload(root, task, driver, "ready", paths, 1)
    payload["prepared_input"] = reference
    repository.allocate_attempt("run", "task", canonical_json(payload), generation=1)
    core._core_common_json_io.json_write(paths["command"], command)
    assert core.command_worker_run_start(args) == 0
    assert repository.load_latest("run", "task").phase == "absent"
    assert (
        path.read_bytes() == original
        and not path.with_name("configuration.snapshot.json").exists()
    )


@pytest.mark.parametrize("denied", [False, True])
def test_native_sql_detached_stop_and_signal_failure(
    sql_cli_fixture, monkeypatch, denied
):
    """Stop an owned detached SQL execution and handle native signal failure."""
    import time

    import prepared_executor
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    root, repository, args, driver_path = sql_cli_fixture
    driver = core.load_yaml_document(driver_path)
    driver["command"]["args"] = ["-c", "import time; time.sleep(20)"]
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    args.detach = True
    assert core.command_worker_run_start(args) == 0
    deadline = time.monotonic() + 7
    while (
        repository.load_latest("run", "task").process is None
        and time.monotonic() < deadline
    ):
        assert core.command_worker_run_status(args) == 0
        time.sleep(0.02)
    record = repository.load_latest("run", "task")
    assert record.process is not None
    signal = prepared_executor.signal_owned_tree
    try:
        if denied:

            def reject(_process):
                raise prepared_executor.ExecutorError("execution_activity_unknown")

            monkeypatch.setattr(prepared_executor, "signal_owned_tree", reject)
        assert core.command_worker_run_stop(args) == (1 if denied else 0)
        stopped = repository.load_latest("run", "task")
        if denied:
            assert stopped.phase == "stopping" and repository.current().records
        else:
            assert stopped.phase == "absent" and not repository.current().records
    finally:
        monkeypatch.setattr(prepared_executor, "signal_owned_tree", signal)
        if repository.load_latest("run", "task").phase != "absent":
            signal(record.process)
    deadline = time.monotonic() + 7
    while repository.current().records and time.monotonic() < deadline:
        core.command_worker_run_status(args)
        time.sleep(0.02)
    assert not repository.current().records
    assert repository.load_latest("run", "task").phase == "absent"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux native errors")
def test_linux_signal_reopen_failure_is_bounded_by_worker_handler(
    sql_cli_fixture,
    monkeypatch,
    capsys,
):
    """Bound Linux signal reopen failure through the worker handler."""
    import pf_linux_native_control as linux
    import prepared_executor
    import processforge as core

    identity = process_identity.capture_process(os.getpid())
    assert identity is not None
    identity = replace(identity, tree_id="linux-pidns-v1:" + "a" * 32 + ":1:1:1:1")

    def denied(*args, **kwargs):
        raise linux.LinuxControlError("linux_process_observation_unavailable")

    monkeypatch.setattr(linux, "reopen", denied)
    _root, _repository, args, _driver = sql_cli_fixture

    @core._worker_storage_errors
    def handler(_args):
        prepared_executor.signal_owned_tree(identity)
        raise AssertionError("unverifiable ownership was signalled")

    assert handler(args) == 1
    assert capsys.readouterr().out == "FAIL: execution_activity_unknown\n"


def test_sql_timeout_failed_stop_keeps_durable_decision(sql_cli_fixture, monkeypatch):
    """Retain the persisted timeout decision after a failed stop."""
    import time

    import pf_native_control as native
    import prepared_executor
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    root, repository, args, driver_path = sql_cli_fixture
    driver = core.load_yaml_document(driver_path)
    driver["command"]["args"] = ["-c", "import time; time.sleep(120)"]
    driver["limits"]["timeout_seconds"] = 1
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    args.detach = True
    assert core.command_worker_run_start(args) == 0
    state = core.load_agent_run_state(root, "run", "task")
    attempt = (root / state["prepared_input"]["path"]).parent
    receipt = attempt / "native-tree.json"
    signal = prepared_executor.signal_owned_tree

    def denied(_process):
        raise prepared_executor.ExecutorError("execution_activity_unknown")

    try:
        time.sleep(max(0, receipt.stat().st_mtime + 1.2 - time.time()))
        monkeypatch.setattr(prepared_executor, "signal_owned_tree", denied)
        assert core.command_worker_run_status(args) == 1
        assert repository.load_latest("run", "task").phase == "stopping"
        assert repository.current().records
        assert (attempt / "controller-timeout.json").exists()
        monkeypatch.setattr(prepared_executor, "signal_owned_tree", signal)
        assert core.command_worker_run_status(args) == 0
        done = repository.load_latest("run", "task")
        assert done.phase == "absent" and done.outcome == "timed_out"
        assert not repository.current().records
        assert core.command_worker_run_status(args) == 0
    finally:
        monkeypatch.setattr(prepared_executor, "signal_owned_tree", signal)
        facts = json.loads(receipt.read_bytes())
        job = native.reopen_job(facts, pid=facts["pid"], identity=facts["identity"])
        if job is not None:
            try:
                assert job.stop(deadline=time.monotonic() + 5)
            finally:
                job.close()


@pytest.mark.parametrize("interrupted", [False, True])
def test_sql_first_stop_admits_root_exit_and_stops_live_descendant(
    sql_cli_fixture,
    monkeypatch,
    interrupted,
):
    """Allow first stop to observe root exit and stop owned descendants."""
    import subprocess
    import time
    from uuid import uuid4

    import pf_native_control as native
    import prepared_executor
    import processforge as core

    from processforge_core.executions.sqlite_repository import SQLiteExecutionRepository

    root, repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    ready = repository.load_latest("run", "task")
    assert ready is not None
    token = uuid4().hex
    reserved = repository.reserve_start(
        ready.key,
        expected_revision=ready.revision,
        generation=ready.generation,
        launch_token=token,
    )
    state = core.load_agent_run_state(root, "run", "task")
    manifest = root / state["prepared_input"]["path"]
    attempt = manifest.parent
    environment = dict(os.environ)
    environment.update(
        dict(
            zip(
                prepared_executor._LAUNCH_ENV,
                (reserved.key.project_id, "run", "task", "1", token),
                strict=True,
            )
        )
    )
    # An actual protocol producer exits after its root result while an inherited
    # native descendant remains alive. No exit receipt has been admitted by SQL.
    script = """
import json,os,subprocess,sys
from pathlib import Path
from prepared_executor import ExecutionReceipts
manifest=Path(sys.argv[1]); attempt=manifest.parent
receipts=ExecutionReceipts(dict(os.environ),json.loads(manifest.read_bytes()),attempt/'heartbeat.json',attempt/'exit.json')
subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=False,start_new_session=True)
receipts.publish(attempt/'exit.json','exit',{'status':'completed','exit_code':0})
os._exit(0)
"""
    process = native.spawn_owned(
        [sys.executable, "-B", "-c", script, str(manifest)],
        token=token,
        env=environment,
        receipt_path=attempt / "native-tree.json",
        identity={"run_id": "run", "task_id": "task", "attempt": 1},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = getattr(process, "native_job")
    original = SQLiteExecutionRepository.apply_observation
    try:
        deadline = time.monotonic() + 10
        while not (attempt / "exit.json").exists():
            assert time.monotonic() < deadline, "protocol producer did not publish"
            time.sleep(0.02)
        assert job.active() > 0
        assert repository.load_latest("run", "task").process is None
        if interrupted:

            def admit_then_interrupt(self, observation, **kwargs):
                updated = original(self, observation, **kwargs)
                if (
                    self.database.target == repository.database.target
                    and observation.receipt_kind == "exit"
                ):
                    raise ExecutionError("execution_activity_unknown")
                return updated

            monkeypatch.setattr(
                SQLiteExecutionRepository, "apply_observation", admit_then_interrupt
            )
        assert core.command_worker_run_stop(args) == (1 if interrupted else 0)
        monkeypatch.setattr(SQLiteExecutionRepository, "apply_observation", original)
        if interrupted:
            assert repository.load_latest("run", "task").phase == "unresolved"
            assert repository.current().records and job.active() > 0
            assert (attempt / "controller-stop.json").is_file()
            # Ordinary status must recover the committed stop intent, without
            # requiring the user to issue stop a second time.
            assert core.command_worker_run_status(args) == 0
        assert repository.load_latest("run", "task").phase == "absent"
        assert not repository.current().records and job.active() == 0
        assert core.command_worker_run_stop(args) == 0
    finally:
        monkeypatch.setattr(SQLiteExecutionRepository, "apply_observation", original)
        assert job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


def test_sql_ambiguous_spawn_retains_committed_current(sql_cli_fixture, monkeypatch):
    """Keep committed SQL ownership when spawn completion is ambiguous."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0

    def ambiguous(*args, **kwargs):
        raise OSError("fixture spawn ambiguity")

    monkeypatch.setattr(core.subprocess, "Popen", ambiguous)
    assert core.command_worker_run_start(args) == 1
    record = repository.load_latest("run", "task")
    assert record.phase == "starting" and record.launch_token is not None
    assert record.history_seq is None and repository.current().records == (record,)


def test_sql_collection_repairs_marker_before_sql_crash(sql_cli_fixture, monkeypatch):
    """Recover collection after its marker was written before SQL commit."""
    import processforge as core

    from processforge_core.database import DatabaseError

    root, repository, args, _driver = sql_cli_fixture
    assert (
        core.command_worker_run_prepare(args)
        == core.command_worker_run_start(args)
        == 0
    )
    original = core._sql_collection_locked

    def interrupted(*args, **kwargs):
        raise DatabaseError("database_io_failed")

    monkeypatch.setattr(core, "_sql_collection_locked", interrupted)
    assert core.command_worker_run_collect(args) == 1
    assert repository.load_latest("run", "task").collection == "pending"
    monkeypatch.setattr(core, "_sql_collection_locked", original)
    assert core.command_worker_run_collect(args) == 0
    assert repository.load_latest("run", "task").collection == "collected"


def test_native_stop_never_signals_a_foreign_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leave a foreign native host untouched during stop."""
    import prepared_executor

    from .test_repository import PROCESS

    monkeypatch.setattr(
        prepared_executor, "_kernel", lambda: pytest.fail("foreign host signal")
    )
    with pytest.raises(
        prepared_executor.ExecutorError, match="execution_activity_unknown"
    ):
        prepared_executor.signal_owned_tree(
            replace(
                PROCESS,
                host_id="foreign-host",
                tree_id="windows-job:Local\\pf-execution-" + "a" * 32,
            )
        )


@pytest.mark.skipif(
    os.name != "nt" and not sys.platform.startswith("linux"),
    reason="Native owned backend required",
)
@pytest.mark.parametrize("detached", [False, True])
def test_real_legacy_cli_timeout_cleans_owned_grandchild(
    sql_cli_fixture, monkeypatch, detached
):
    """Clean up a controlled grandchild after a legacy CLI timeout."""
    import time

    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.executions.composition import ExecutionStorage

    root, _repository, args, driver_path = sql_cli_fixture
    monkeypatch.setattr(
        core, "_execution_storage", lambda *a, **k: ExecutionStorage("legacy")
    )
    # M1 isolates process lifecycle from the separately pending host factory.
    monkeypatch.setattr(core, "_storage_first_write", lambda *a, **k: (None, None))
    driver = core.load_yaml_document(driver_path)
    driver["command"]["args"] = [
        "-c",
        (
            "import subprocess,sys,time; subprocess.Popen(['cmd.exe','/d','/c',sys.executable,'-B','-c','import time;time.sleep(60)']);time.sleep(60)"
            if os.name == "nt"
            else "import os,time\nif os.fork() == 0:\n os.setsid()\n time.sleep(60)\ntime.sleep(60)"
        ),
    ]
    driver["limits"]["timeout_seconds"] = 1
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    args.detach = detached
    try:
        # Seed an old launch through the private mechanism, then exercise public
        # recovery. Ordinary public start now requires migrated SQL storage.
        assert core._legacy_worker_run_start(args) == (0 if detached else 1)
        if detached:
            time.sleep(1.2)
            assert core.command_worker_run_status(args) == 0
        state = core.load_agent_run_state(root, "run", "task")
        assert state["status"] == "timed_out"
        assert core._legacy_tree_probe(root, "run", "task", state) is True
        assert core.command_worker_run_stop(args) == 0
    finally:
        # Exact receipt-bound cleanup only, even if an assertion failed.
        state = core.load_agent_run_state(root, "run", "task")
        if state.get("pid") is not None:
            core._legacy_tree_probe(root, "run", "task", state, stop=True)


def _forbid_legacy_effects(monkeypatch):
    import pf_native_control
    import processforge as core

    def forbidden(*args, **kwargs):
        pytest.fail("unknown legacy execution must not launch or signal")

    monkeypatch.setattr(pf_native_control, "spawn_owned", forbidden)
    monkeypatch.setattr(core, "terminate_worker_pid", forbidden)
    import prepared_executor

    monkeypatch.setattr(prepared_executor, "signal_owned_tree", forbidden)


def _assert_legacy_unknown(root, paths, state, before_attempts):
    import processforge as core

    from processforge_core.runtime.execution_admission import ExecutionAdmission

    current = core.load_agent_run_state(root, "run", "task")
    assert current["attempt"] == state["attempt"]
    assert current["pid"] == state["pid"]
    assert current["status"] == "running"
    assert set((paths["root"] / "attempts").iterdir()) == before_attempts
    assert not ExecutionAdmission.held(root, None)
    assert not core._WORKER_LIFECYCLE_GATES.get()


@pytest.mark.parametrize("terminal_status", ["timed_out", "completed"])
def test_legacy_terminal_unknown_ownership_does_not_signal(
    sql_cli_fixture, monkeypatch, terminal_status, capsys
):
    """Refuse to signal after terminal legacy execution with unknown owner."""
    import processforge as core

    from processforge_core.executions.composition import ExecutionStorage

    root, _repository, args, _driver = sql_cli_fixture
    monkeypatch.setattr(
        core, "_execution_storage", lambda *a, **k: ExecutionStorage("legacy")
    )
    # M1 isolates process lifecycle from the separately pending host factory.
    monkeypatch.setattr(core, "_storage_first_write", lambda *a, **k: (None, None))
    assert core.command_worker_run_prepare(args) == 0
    paths = core._work_paths.worker_run(root, "run", "task")
    state = core.load_agent_run_state(root, "run", "task")
    state.update(status=terminal_status, pid=os.getpid(), failure_reason="timeout")
    core._core_common_json_io.json_write(paths["status"], state)
    task = core._worker_assignment_service.load(root, "task")
    before_attempts = set((paths["root"] / "attempts").iterdir())
    before_task = core._worker_assignment_service.load(root, "task")
    _forbid_legacy_effects(monkeypatch)
    with pytest.raises(ExecutionError, match="^execution_activity_unknown$"):
        core.existing_running_worker_run(root, task)
    outcomes = []
    for command in (
        core.command_worker_run_prepare,
        core.command_worker_run_start,
        core.command_worker_run_stop,
    ):
        capsys.readouterr()
        result = command(args)
        outcomes.append((result, capsys.readouterr().out.strip()))
        _assert_legacy_unknown(root, paths, state, before_attempts)
    assert core._worker_assignment_service.load(root, "task") == before_task
    assert outcomes == [
        (1, "FAIL: execution_activity_unknown"),
        (1, "FAIL: execution_storage_not_ready"),
        (1, "FAIL: execution_activity_unknown"),
    ]


def test_legacy_ambiguous_spawn_never_releases_ownership(
    sql_cli_fixture, monkeypatch, capsys
):
    """Retain legacy ownership when native spawn completion is ambiguous."""
    import pf_native_control
    import processforge as core

    from processforge_core.executions.composition import ExecutionStorage

    root, _repository, args, _driver = sql_cli_fixture
    monkeypatch.setattr(
        core, "_execution_storage", lambda *a, **k: ExecutionStorage("legacy")
    )
    monkeypatch.setattr(core, "_storage_first_write", lambda *a, **k: (None, None))
    assert core.command_worker_run_prepare(args) == 0

    launches = []

    def ambiguous(*args, **kwargs):
        launches.append((args, kwargs))
        raise OSError("fixture ambiguity")

    monkeypatch.setattr(pf_native_control, "spawn_owned", ambiguous)
    assert core._legacy_worker_run_start(args) == 1
    state = core.load_agent_run_state(root, "run", "task")
    assert state["status"] == "running" and state["pid"] is None
    assert state["failure_reason"] == "execution activity unknown"
    assert len(launches) == 1
    paths = core._work_paths.worker_run(root, "run", "task")
    before_attempts = set((paths["root"] / "attempts").iterdir())
    before_task = core._worker_assignment_service.load(root, "task")
    _forbid_legacy_effects(monkeypatch)
    for command in (
        core.command_worker_run_prepare,
        core.command_worker_run_start,
        core.command_worker_run_stop,
    ):
        capsys.readouterr()
        assert command(args) == 1
        assert capsys.readouterr().out.strip() == (
            "FAIL: execution_storage_not_ready"
            if command is core.command_worker_run_start
            else "FAIL: execution_activity_unknown"
        )
        _assert_legacy_unknown(root, paths, state, before_attempts)
    assert len(launches) == 1
    assert core._worker_assignment_service.load(root, "task") == before_task


@pytest.mark.skipif(
    os.name != "nt" and not sys.platform.startswith("linux"),
    reason="Native owned backend required",
)
def test_legacy_controller_crash_after_native_receipt_is_recoverable(
    sql_cli_fixture, monkeypatch
):
    """Recover legacy launch after a controller crash following native receipt."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.executions.composition import ExecutionStorage

    root, _repository, args, driver_path = sql_cli_fixture
    monkeypatch.setattr(
        core, "_execution_storage", lambda *a, **k: ExecutionStorage("legacy")
    )
    monkeypatch.setattr(core, "_storage_first_write", lambda *a, **k: (None, None))
    driver = core.load_yaml_document(driver_path)
    driver["command"]["args"] = ["-c", "import time;time.sleep(60)"]
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    original = core.write_agent_run_state

    def interrupted(project, task, driver, status, **kwargs):
        if status == "running":
            raise RuntimeError("fixture controller publication crash")
        return original(project, task, driver, status, **kwargs)

    monkeypatch.setattr(core, "write_agent_run_state", interrupted)
    try:
        with pytest.raises(RuntimeError, match="fixture controller"):
            core._legacy_worker_run_start(args)
        monkeypatch.setattr(core, "write_agent_run_state", original)
        state = core.load_agent_run_state(root, "run", "task")
        assert state["status"] == "starting" and state["pid"] is None
        assert core.command_worker_run_status(args) == 0
        state = core.load_agent_run_state(root, "run", "task")
        assert state["status"] == "running" and type(state["pid"]) is int
        assert core.command_worker_run_stop(args) == 0
        assert core._legacy_tree_probe(root, "run", "task", state) is True
    finally:
        monkeypatch.setattr(core, "write_agent_run_state", original)
        core._legacy_tree_probe(
            root,
            "run",
            "task",
            core.load_agent_run_state(root, "run", "task"),
            stop=True,
        )


def test_legacy_guard_refuses_terminal_wrapper_without_tree_proof(
    sql_cli_fixture, monkeypatch
):
    """Keep a terminal legacy wrapper guarded until its tree is proved gone."""
    import processforge as core

    from processforge_core.executions import composition
    from processforge_core.executions.composition import ExecutionStorage
    from processforge_core.runtime import metrics

    root, _repository, args, _driver = sql_cli_fixture
    monkeypatch.setattr(
        composition,
        "select_execution_storage",
        lambda *a, **k: ExecutionStorage("legacy"),
    )
    monkeypatch.setattr(core, "_storage_first_write", lambda *a, **k: (None, None))
    assert core.command_worker_run_prepare(args) == 0
    paths = core._work_paths.worker_run(root, "run", "task")
    state = core.load_agent_run_state(root, "run", "task")
    state.update(status="timed_out", pid=os.getpid(), failure_reason="timeout")
    core._core_common_json_io.json_write(paths["status"], state)
    result = metrics.observe(
        "workers",
        root / "workplace",
        [root],
        core,
        now=__import__("time").time(),
        coverage=True,
        budget=metrics.Budget(seconds=0.5),
    )
    assert result["counts"]["running"] is None
    assert result["coverage"] == "partial"


@pytest.mark.parametrize("operation", ["prepare", "start"])
@pytest.mark.parametrize("cancellation", [False, True])
def test_terminal_rejection_precedes_storage_and_provider(
    sql_cli_fixture, monkeypatch, capsys, operation, cancellation
):
    """Reject terminal executions before opening storage or provider state."""
    import subprocess

    import processforge as core

    from processforge_core.maintenance import first_write
    from processforge_core.prepared import input as prepared_input

    root, _repository, args, _driver = sql_cli_fixture
    task = core._worker_assignment_service.load(root, args.task)
    task.update(status="cancelled", process_execution={})
    monkeypatch.setattr(
        core._worker_assignment_service.__class__, "load", lambda *a: task
    )
    if cancellation:
        intent = root / ".pf/runs/run/cancellation-test.yaml"
        intent.parent.mkdir(parents=True, exist_ok=True)
        intent.write_text("pending\n")

    def forbidden(*args, **kwargs):
        raise AssertionError("rejected request reached a side effect")

    monkeypatch.setattr(first_write, "preflight_existing_execution_storage", forbidden)
    monkeypatch.setattr(core, "_storage_first_write", forbidden)
    monkeypatch.setattr(core, "prepare_worker_run", forbidden)
    monkeypatch.setattr(prepared_input, "load", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert getattr(core, "command_worker_run_" + operation)(args) == 1
    assert (
        "cancellation_recovery_pending" if cancellation else "work_is_terminal"
    ) in capsys.readouterr().out
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_direct_terminal_prepare_leaves_pristine_project_unchanged(sql_cli_fixture):
    """Direct preparation must also refuse before creating even a lock guard."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    root, _, args, _driver = sql_cli_fixture
    task = core._worker_assignment_service.load(root, args.task)
    write_yaml_file(
        core._work_paths.assignment_document(root, args.task),
        {**task, "status": "cancelled"},
    )
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with pytest.raises(SystemExit, match="work_is_terminal"):
        core.prepare_worker_run(root, args.task, model_arg="fixture-model")
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"status": "cancelled"}, "work_is_terminal"),
        ({"run_id": "other-run"}, "work_start_concurrent_change"),
    ],
)
def test_worker_preflight_rechecks_assignment_under_exclusion(
    sql_cli_fixture, monkeypatch, change, code
):
    """Never use the early read to grant preparation across an assignment change."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.maintenance import first_write

    root, _, args, _driver = sql_cli_fixture
    task = core._worker_assignment_service.load(root, args.task)
    preflight = first_write.preflight_existing_execution_storage

    def replace_assignment(project, workplace):
        preflight(project, workplace)
        path = core._work_paths.assignment_document(project, args.task)
        write_yaml_file(path, {**task, **change})

    monkeypatch.setattr(
        first_write, "preflight_existing_execution_storage", replace_assignment
    )
    with pytest.raises(ExecutionError) as error:
        core._preparation_task(root, args.task, preflight=True)
    assert error.value.code == code


def test_worker_preparation_orders_admission_before_nonblocking_start_key(
    sql_cli_fixture, monkeypatch
):
    """Serialize duplicate starts while keeping a worker-only planner nonblocking."""
    import processforge as core

    from processforge_core.runtime.execution_admission import ExecutionAdmission
    from processforge_core.work import start_access

    root, _, args, _driver = sql_cli_fixture
    original = start_access.start_lock
    checks = []

    def observe(flow, *, timeout):
        checks.append((ExecutionAdmission.held(root, None), timeout))
        return original(flow, timeout=timeout)

    monkeypatch.setattr(start_access, "start_lock", observe)
    task = core._preparation_task(root, args.task, preflight=True)
    assert core._preparation_task(root, args.task) == task
    with core.worker_run_lifecycle_lock(root, "run", args.task):
        assert core._preparation_task(root, args.task, run_id="run") == task
    with core._worker_commit_locks(root, "run", args.task):
        assert core._preparation_task(root, args.task, run_id="run") == task
    assert checks == [(True, 0.0), (True, 0.0), (False, 0.0), (True, 0.0)]
    assert not ExecutionAdmission.held(root, None)


def test_real_missing_id_legacy_cli_refuses_prepare_start_and_retry(
    sql_cli_fixture, monkeypatch, capsys
):
    """Refuse prepare, start and retry for a legacy request missing its ID."""
    import argparse
    import shutil

    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    original, _repository, args, _driver = sql_cli_fixture
    root = original / "project"
    flow = root / ".pf"
    flow.mkdir(parents=True)
    write_yaml_file(flow / "process-forge.yaml", {"project": {"name": "old-shaped"}})
    for directory in ["assignments", "runs", "contexts", "runtime"]:
        source = original / ".pf" / directory
        if source.exists():
            shutil.copytree(source, flow / directory)
    legacy_args = argparse.Namespace(**vars(args))
    legacy_args.project_root = str(root)
    legacy_args.driver = str(flow / "runtime/fixture-driver.yaml")
    # The actual custom driver and prepared provider are shared by the existing
    # SQL fixture; no execution router or first-write coordinator is replaced.
    assert core._execution_storage(root).repository is None
    before = {p: p.read_bytes() for p in flow.rglob("*") if p.is_file()}
    _forbid_legacy_effects(monkeypatch)
    for command in (
        core.command_worker_run_prepare,
        core.command_worker_run_start,
        core.command_worker_run_prepare,
        core.command_worker_run_start,
    ):
        capsys.readouterr()
        assert command(legacy_args) == 1
        assert capsys.readouterr().out.strip() == "FAIL: project_identity_required"
    assert {p: p.read_bytes() for p in flow.rglob("*") if p.is_file()} == before
    assert core._execution_storage(root).repository is None
    assert not (flow / "data/execution-storage.json").exists()
    assert not (flow / "data/pf.sqlite3").exists()
    assert "id" not in core._ProjectMetadataReader(root).manifest()["project"]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("artifact_only", [False, True])
def test_actual_managed_scratch_prepare_child_enduse_retry_collection(
    sql_cli_fixture, monkeypatch, failed, artifact_only
):
    """Exercise the actual ordinary SQL CLI and prepared executor, with a tiny child."""
    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file
    from processforge_core.prepared import input as prepared_input

    root, repository, args, driver_path = sql_cli_fixture
    (root / ".pf/tmp").mkdir()
    semantic = prepared_input.semantic_input(root, {}, {}, core)
    scope = {
        "allowed_files": [".pf/tmp/scratch-owned/**", ".pf/artifacts/report.md"],
        "allowed_read_files": [],
        "forbidden_files": [],
        "forbidden_actions": [],
        "allowed_actions": ["read", "write_product", "write_artifact"],
        "ownership": {
            "writer": True,
            "owner_id": "worker",
            "owned_files": [".pf/tmp/scratch-owned/**"],
        },
    }
    if artifact_only:
        scope["allowed_actions"] = ["read", "write_artifact"]
        scope["forbidden_actions"] = ["write_product"]
    original_scope = json.loads(json.dumps(scope))
    semantic["scope"] = scope
    semantic["sources"] = []
    # This SQL/native fixture isolates resource discovery, but cleanup now needs
    # a real historically pinned contract rather than its old identity-only stub.
    from processforge_core.prepared import resources
    from processforge_core.work import context

    task_path = core._work_paths.assignment_document(root, "task")
    task = core._worker_assignment_service.load(root, "task")
    task.update(scope)
    task.update(
        process="scratch-fixture",
        stage="stage-a",
        execution_mode="docs_only" if artifact_only else "implementation",
    )
    intent = context.assignment_intent(root, task_path, task, core)
    definition = {"id": "scratch-fixture", "stages": [{"id": "stage-a"}]}
    pin = {
        "process_id": "scratch-fixture",
        "process_version": "1.0.0",
        "process_fingerprint": context.fingerprint(definition),
        "definition": definition,
    }
    identity = {**semantic["identity"], "kind": "work"}
    snapshot = {"id": "fixture", "checksum": prepared_input.digest(b"fixture")}
    contract = {
        "contract_version": 1,
        "identity": identity,
        "assignment_intent": intent,
        "assignment_intent_checksum": context.fingerprint(intent),
        "snapshot": snapshot,
        "process": {
            "id": pin["process_id"],
            "version": pin["process_version"],
            "fingerprint": pin["process_fingerprint"],
        },
        "resources": {"selected_ids": [], "bindings_checksum": context.fingerprint({})},
        "scope": intent["scope"],
        "outputs": intent["outputs"],
        "capabilities": {"required": [], "optional": []},
        "workspace_access": intent["workspace_access"],
        "parameters": {},
        "coordination": {},
        "source_limits": context.SOURCE_LIMITS,
        "readiness": {"status": "ready", "blockers": []},
        "required_sources": [],
        "worker_may_rebuild_context": False,
    }
    contract["contract_checksum"] = context.fingerprint(contract)
    capsule = {
        "capsule": {"id": identity["context_id"]},
        "execution_contract": contract,
        "resource_bindings": {},
        "context": {"selected_resource_ids": []},
        "context_snapshot": {"id": snapshot["id"], "sha256": snapshot["checksum"]},
        "process_execution": pin,
    }
    capsule_path = core.assignment_capsule_path(root, "task")
    write_yaml_file(capsule_path, capsule)
    capsule_pin = {
        "path": core.rel(capsule_path, root),
        "checksum": prepared_input.digest(capsule_path.read_bytes()),
    }
    task["process_execution"] = {
        **pin,
        "assignment_capsule": capsule_pin["path"],
        "assignment_capsule_checksum": capsule_pin["checksum"],
    }
    write_yaml_file(task_path, task)
    write_yaml_file(
        core._work_paths.run_root(root, "run") / "run.yaml",
        {
            "id": "run",
            "process": "scratch-fixture",
            "status": "running",
            "tasks": [{"id": "task"}],
            "process_execution": pin,
        },
    )
    semantic.update(
        {
            key: contract[key]
            for key in ("identity", "scope", "outputs", "process", "snapshot")
        }
    )
    semantic["capsule"] = {
        **capsule_pin,
        "contract_checksum": contract["contract_checksum"],
        "intent_checksum": contract["assignment_intent_checksum"],
    }
    semantic["stage"] = context.stage_view(capsule, task)
    original_scope = json.loads(json.dumps(semantic["scope"]))
    monkeypatch.setattr(resources, "authorize_resources", lambda *a: {"grants": {}})
    driver = core.load_yaml_document(driver_path)
    script = "import os,pathlib,tempfile; temp=pathlib.Path(tempfile.gettempdir()); assert str(temp)==os.environ['PF_WORKER_SCRATCH']; (temp/'child.tmp').write_bytes(b'disposable'); p=pathlib.Path(os.environ['PF_PROJECT_ROOT'])/'.pf/artifacts/report.md'; p.parent.mkdir(parents=True,exist_ok=True); p.write_text('# fixture result',encoding='utf8')"
    driver["command"]["args"] = [
        "-B",
        "-c",
        script + ("; raise SystemExit(7)" if failed else ""),
    ]
    write_yaml_file(driver_path, driver)
    assert core.command_worker_run_prepare(args) == 0
    state = core.load_agent_run_state(root, "run", "task")
    doc = prepared_input.load(
        root, core._worker_assignment_service.load(root, "task"), state, core
    )
    scratch_root = root / doc["managed_scratch"]["path"]
    assert scratch_root.is_dir()
    assert doc["input"]["scope"] == original_scope
    assert core.command_worker_run_start(args) == (1 if failed else 0)
    record = repository.load_latest("run", "task")
    assert record.phase == "absent"
    if failed:
        assert record.outcome == "failed" and not scratch_root.exists()
        driver["command"]["args"] = ["-B", "-c", script]
        write_yaml_file(driver_path, driver)
        assert core.command_worker_run_prepare(args) == 0
        next_state = core.load_agent_run_state(root, "run", "task")
        assert next_state["attempt"] == state["attempt"] + 1
        retry_doc = prepared_input.load(
            root, core._worker_assignment_service.load(root, "task"), next_state, core
        )
        retry_root = root / retry_doc["managed_scratch"]["path"]
        assert retry_root != scratch_root and retry_root.is_dir()
        assert retry_doc["input"]["scope"] == original_scope
        assert core.command_worker_run_start(args) == 0
        assert (retry_root / "child.tmp").read_bytes() == b"disposable"
        collected = core.command_worker_run_collect(args)
        assert (
            prepared_input.verify_accepted_collection(
                root,
                core._worker_assignment_service.load(root, "task"),
                core.load_agent_run_state(root, "run", "task"),
                core,
            )["status"]
            == "accepted"
        )
        assert collected == 0
        assert not retry_root.exists()
        retry_attempt = root / next_state["prepared_input"]["path"]
        retry_receipt = json.loads(
            retry_attempt.with_name("scratch-cleanup.json").read_bytes()
        )
        assert retry_receipt["result"] == "deleted"
        assert retry_receipt["deleted_files"] == 1
    else:
        assert (scratch_root / "child.tmp").read_bytes() == b"disposable"
        collected = core.command_worker_run_collect(args)
        assert (
            prepared_input.verify_accepted_collection(
                root,
                core._worker_assignment_service.load(root, "task"),
                core.load_agent_run_state(root, "run", "task"),
                core,
            )["status"]
            == "accepted"
        )
        assert collected == 0
        assert not scratch_root.exists()
    attempt = root / state["prepared_input"]["path"]
    assert attempt.with_name("scratch-release.json").is_file()
    receipt = json.loads(attempt.with_name("scratch-cleanup.json").read_bytes())
    assert receipt["result"] == "deleted" and receipt["deleted_files"] == 1


def _phase_history_guard(root, monkeypatch):
    """Forbid unrelated attempt I/O without replacing SQL or lifecycle behavior."""
    import processforge as core

    attempts = core._work_paths.worker_run(root, "run", "task")["root"] / "attempts"
    archived = attempts / "90" / "prepared-input.json"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_bytes(b"retained archive")
    original_iterdir, original_read = Path.iterdir, core._observation_bytes

    def inventory(path):
        assert path != attempts, "SQL phase enumerated historical attempts"
        return original_iterdir(path)

    def read(path):
        assert not path.is_relative_to(archived.parent), "unselected history read"
        return original_read(path)

    monkeypatch.setattr(Path, "iterdir", inventory)
    monkeypatch.setattr(core, "_observation_bytes", read)
    return archived


@pytest.mark.parametrize("explicit_prepare", [False, True])
def test_sql_phase_public_cycle_ignores_archived_attempts(
    sql_cli_fixture, monkeypatch, explicit_prepare
):
    """Keep archived attempts outside the current SQL lifecycle projection."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    _phase_history_guard(root, monkeypatch)
    if explicit_prepare:
        assert core.command_worker_run_prepare(args) == 0
    assert core.command_worker_run_start(args) == 0
    finished = repository.load_latest("run", "task")
    assert finished.key.attempt == 1 and finished.outcome == "completed"
    assert core.command_worker_run_collect(args) == 0
    assert repository.load_latest("run", "task").collection == "collected"
    assert core.command_worker_run_prepare(args) == 0
    prepared = repository.load_latest("run", "task")
    assert prepared.key.attempt == 2 and prepared.phase == "prepared"
    assert json.loads(prepared.payload_json)["status"] == "ready"


def test_sql_phase_prepare_skipped_keeps_real_owned_child(sql_cli_fixture, monkeypatch):
    """Preserve a real owned child when phase preparation is skipped."""
    import time

    import processforge as core

    from processforge_core.common.yaml_io import write_yaml_file

    root, repository, args, driver_path = sql_cli_fixture
    driver = core.load_yaml_document(driver_path)
    driver["command"]["args"] = [
        "-c",
        "import os,pathlib,time; "
        "root=pathlib.Path(os.environ['PF_PROJECT_ROOT']); "
        "time.sleep(30); "
        "(root/'.pf/artifacts').mkdir(parents=True,exist_ok=True); "
        "(root/'.pf/artifacts/report.md').write_text('child result')",
    ]
    write_yaml_file(driver_path, driver)
    _phase_history_guard(root, monkeypatch)
    args.detach = True
    try:
        assert core.command_worker_run_start(args) == 0
        deadline = time.monotonic() + 10
        while repository.load_latest("run", "task").phase != "running":
            assert time.monotonic() < deadline, "child ownership was not published"
            assert core.command_worker_run_status(args) == 0
            time.sleep(0.01)
        before = repository.load_latest("run", "task")
        assert before.key.attempt == 1 and before.launch_token is not None
        assert core.command_worker_run_prepare(args) == 0
        after = repository.load_latest("run", "task")
        assert after.key == before.key and after.launch_token == before.launch_token
        assert len(repository.current().records) == 1
    finally:
        assert core.command_worker_run_stop(args) == 0


@pytest.mark.parametrize(
    "selected", ["assignment", "capsule", "command", "prepared", "receipt"]
)
def test_sql_phase_current_file_conflict_still_refuses(sql_cli_fixture, selected):
    """Refuse a conflicting file in the current SQL attempt."""
    import processforge as core

    root, _repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    state = core.load_agent_run_state(root, "run", "task")
    prepared = root / state["prepared_input"]["path"]
    paths = {
        "assignment": core._work_paths.assignment_document(root, "task"),
        "capsule": core.assignment_capsule_path(root, "task"),
        "command": core._work_paths.worker_run(root, "run", "task")["command"],
        "prepared": prepared,
        "receipt": prepared.with_name("native-tree.json"),
    }
    expected = core._worker_phase_snapshot(root, "run", "task")
    changed = paths[selected]
    assert changed in expected
    changed.write_bytes((expected[changed] or b"") + b"\nchanged")
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        with core._worker_phase_commit(root, "run", "task", expected, state):
            pytest.fail("changed current input reached publication")


def test_sql_phase_archive_change_does_not_veto_current_publication(
    sql_cli_fixture, monkeypatch
):
    """Publish the current attempt despite an unrelated archived change."""
    import processforge as core

    root, _repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    archived = _phase_history_guard(root, monkeypatch)
    expected = core._worker_phase_snapshot(root, "run", "task")
    state = core.load_agent_run_state(root, "run", "task")
    archived.write_bytes(b"changed unrelated history")
    with core._worker_phase_commit(root, "run", "task", expected, state):
        pass


def test_sql_phase_empty_head_ignores_status_projection(sql_cli_fixture, monkeypatch):
    """Ignore projection files when the SQL execution head is empty."""
    import processforge as core

    root, repository, _args, _driver = sql_cli_fixture
    _phase_history_guard(root, monkeypatch)
    paths = core._work_paths.worker_run(root, "run", "task")
    paths["status"].write_text('{"attempt":90,"status":"running"}', encoding="utf-8")
    assert repository.load_latest("run", "task") is None
    expected = core._worker_phase_snapshot(root, "run", "task")
    assert not any(
        "90" in path.relative_to(paths["root"]).parts
        for path in expected
        if path.is_relative_to(paths["root"])
    )


def test_sql_phase_existing_new_directory_refuses_without_ready_or_spawn(
    sql_cli_fixture,
):
    """Refuse an existing new attempt directory before readiness or spawn."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    paths = core._work_paths.worker_run(root, "run", "task")
    (paths["root"] / "attempts" / "1").mkdir(parents=True)
    assert core.command_worker_run_prepare(args) == 1
    record = repository.load_latest("run", "task")
    assert record.key.attempt == 1 and record.phase == "prepared"
    assert json.loads(record.payload_json)["status"] == "planned"
    assert record.launch_token is None and repository.current().records == ()


@pytest.mark.parametrize("kind", ["file", "redirect"])
def test_sql_phase_invalid_current_directory_refuses(sql_cli_fixture, kind):
    """Reject an invalid current directory in the SQL phase."""
    import subprocess

    import processforge as core

    root, _repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    directory = (
        root / core.load_agent_run_state(root, "run", "task")["prepared_input"]["path"]
    ).parent
    retained = directory.with_name("retained-head")
    directory.rename(retained)
    if kind == "file":
        directory.write_bytes(b"not a directory")
    elif os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(directory), str(retained)],
            check=True,
            capture_output=True,
        )
    else:
        directory.symlink_to(retained, target_is_directory=True)
    with pytest.raises((ExecutionError, ValueError, OSError)):
        core._worker_phase_snapshot(root, "run", "task")


def test_sql_phase_broken_binding_never_reads_history(sql_cli_fixture, monkeypatch):
    """Check SQL binding before reading any execution history."""
    import processforge as core

    root, _repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    _phase_history_guard(root, monkeypatch)
    binding = root / ".pf/data/execution-storage.json"
    value = json.loads(binding.read_bytes())
    value["store_id"] = "f" * 32
    binding.write_text(json.dumps(value), encoding="utf-8")
    assert core.command_worker_run_prepare(args) == 1


def test_legacy_phase_retains_archived_file_conflict(sql_cli_fixture, monkeypatch):
    """Preserve an archived file conflict in the legacy phase."""
    import processforge as core

    from processforge_core.executions.composition import ExecutionStorage

    root, _repository, args, _driver = sql_cli_fixture
    assert core.command_worker_run_prepare(args) == 0
    attempts = core._work_paths.worker_run(root, "run", "task")["root"] / "attempts"
    archived = attempts / "90" / "prepared-input.json"
    archived.parent.mkdir()
    archived.write_bytes(b"legacy archive")
    monkeypatch.setattr(
        core, "_execution_storage", lambda *a, **k: ExecutionStorage("legacy")
    )
    state = core.load_agent_run_state(root, "run", "task")
    expected = core._worker_phase_snapshot(root, "run", "task")
    assert expected[archived] == b"legacy archive"
    archived.write_bytes(b"changed legacy authority")
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        with core._worker_phase_commit(root, "run", "task", expected, state):
            pytest.fail("legacy history change reached publication")
