#!/usr/bin/env python3
"""Regression smoke tests for `worker-run` lifecycle and inspector behavior."""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from processforge_subprocess import (
    CommandResult,
    diagnostic_text,
)
from processforge_subprocess import (
    run_command as run_processforge_command,
)
from worker_terminal_smoke_helpers import check_worker_terminal

SMOKE = Path(__file__).resolve()
ROOT = SMOKE.parents[1]
CLI = ROOT / "tools" / "processforge.py"
INPUT_MARKER = b"PF smoke caller stdin\n"
PROBE_STDERR = "generic terminal probe stderr"


def pf(
    *args: str,
    expect: int | None = 0,
    timeout: int = 90,
    allow_database_busy: bool = False,
) -> CommandResult:
    """Run the fixture's ProcessForge command and check the expected result."""
    env = os.environ.copy()
    env["PF_LEAK_TEST_SECRET"] = "must-not-reach-worker"  # nosec B105
    result = run_processforge_command(
        [sys.executable, str(CLI), *args], cwd=ROOT, timeout=timeout, env=env
    )
    if result.timed_out:
        raise AssertionError(
            "timeout: " + " ".join(args) + "\n" + diagnostic_text(result)
        )
    busy = result.returncode == 1 and result.stdout.strip() == "FAIL: database_busy"
    if (
        expect is not None
        and result.returncode != expect
        and not (allow_database_busy and busy)
    ):
        raise AssertionError(
            f"expected {expect}, got {result.returncode}: {' '.join(args)}\n{diagnostic_text(result)}"
        )
    return result


RUN_ID = "shell-run"


def make_temporary_root(prefix: str, parent: Path) -> Path:
    """Create the temporary root fixture."""
    root = parent / f".{prefix}-{uuid.uuid4().hex}"
    root.mkdir()
    return root


def make_project(root: Path) -> Path:
    """Create the project used by the smoke scenario."""
    project = root / "project"
    workplace = root / "workplace"
    project.mkdir()
    (project / "README.md").write_text("# Shell worker smoke\n", encoding="utf-8")
    pf("workplace-init", "--workplace", str(workplace), "--apply")
    pf(
        "project-onboard",
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--type",
        "generic-software-project",
        "--apply",
    )
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        RUN_ID,
        "--title",
        "Shell run",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    return project


def create_task(project: Path, task_id: str, *, title: str) -> None:
    """Create the fixture task."""
    report_artifact = f".pf/artifacts/{task_id}-report.md"
    allowed_file = report_artifact
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        RUN_ID,
        "--id",
        task_id,
        "--title",
        title,
        "--process",
        "task-batch-execution",
        "--allowed-file",
        allowed_file,
        "--required-output",
        f"id={task_id}-report,path={report_artifact},type=markdown,required=true",
        "--expected-report-artifact",
        report_artifact,
        "--apply",
    )


def runtime_root(project: Path, task_id: str) -> Path:
    """Locate runtime records for the fixture task."""
    return project / ".pf" / "runtime" / "agent-runs" / RUN_ID / task_id


def status_path(project: Path, task_id: str) -> Path:
    """Locate the worker status record."""
    return runtime_root(project, task_id) / "status.json"


def command_path(project: Path, task_id: str) -> Path:
    """Locate the worker command record."""
    return runtime_root(project, task_id) / "command.json"


def marker_path(project: Path, task_id: str) -> Path:
    """Locate the file recording fixture child starts."""
    return runtime_root(project, task_id) / "start-pids.log"


def read_json(path: Path) -> dict[str, Any]:
    """Read the fixture JSON."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write the JSON fixture."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def observe_status(
    project: Path, task_id: str, *, allow_database_busy: bool = False
) -> dict[str, Any]:
    """Refresh and read the worker status when its record exists."""
    if not status_path(project, task_id).is_file():
        return {}
    result = pf(
        "worker-run",
        "status",
        "--project-root",
        str(project),
        "--task",
        task_id,
        allow_database_busy=allow_database_busy,
    )
    return read_json(status_path(project, task_id)) if result.returncode == 0 else {}


def wait_status(
    project: Path, task_id: str, expected_status: str, timeout_seconds: float = 8.0
) -> dict[str, Any]:
    """Wait for matching worker status through transient database contention."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        state = observe_status(project, task_id, allow_database_busy=True)
        if state.get("status") == expected_status:
            return state
        time.sleep(0.1)
    raise AssertionError(
        f"expected status={expected_status!r} for task={task_id}, got={state if 'state' in locals() else {}}"
    )


def read_pid_markers(project: Path, task_id: str) -> list[int]:
    """Read the fixture PID markers."""
    path = marker_path(project, task_id)
    if not path.is_file():
        return []
    values: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            values.append(int(line))
        except ValueError:
            continue
    return values


def stop_if_running(project: Path, task_id: str) -> None:
    """Stop the fixture worker when its recorded state is active."""
    state = observe_status(project, task_id)
    if state.get("status") in {"starting", "running"}:
        pf(
            "worker-run",
            "stop",
            "--project-root",
            str(project),
            "--task",
            task_id,
            expect=0,
        )
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            current = observe_status(project, task_id).get("status")
            if current not in {"starting", "running"}:
                return
            time.sleep(0.1)
        raise AssertionError(f"task {task_id} did not stop in cleanup window")


def ensure_stopped(project: Path, task_id: str) -> None:
    """Stop an active fixture worker and wait for its terminal status."""
    state = observe_status(project, task_id)
    status = state.get("status")
    if status not in {
        "stopped",
        "completed",
        "failed",
        "timed_out",
        "unknown_exit",
        "lost",
        "cancelled",
        None,
        "",
    }:
        raise AssertionError(f"expected terminal state for {task_id}, got {status!r}")


def driver_yaml_path(
    project: Path,
    driver_id: str,
    *,
    sleep_seconds: int = 20,
    timeout_seconds: int = 120,
    base_dir: Path | None = None,
    inherit_environment: bool = True,
    task_id_for_marker: str | None = None,
) -> Path:
    """Write a driver that records its PID and stays alive for lifecycle checks."""
    marker_task = task_id_for_marker or "{task_id}"
    marker = Path(".pf/runtime/agent-runs") / RUN_ID / marker_task / "start-pids.log"
    return write_driver_yaml(
        project,
        driver_id,
        [
            "-B",
            str(SMOKE),
            "--pid-probe",
            str(marker),
            str(sleep_seconds),
            "{expected_report_path}",
        ],
        timeout_seconds=timeout_seconds,
        base_dir=base_dir,
        inherit_environment=inherit_environment,
    )


def write_driver_yaml(
    project: Path,
    driver_id: str,
    args: list[str],
    *,
    timeout_seconds: int = 120,
    base_dir: Path | None = None,
    inherit_environment: bool = True,
) -> Path:
    """Write the prepared shell driver shared by the fixture tasks."""
    base_dir = base_dir or (project / ".pf" / "runtime" / "regression-drivers")
    path = base_dir / f"{driver_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                f"id: {driver_id}",
                "title: Regression Shell Driver",
                "kind: shell",
                "prepared_lifecycle_wrapper: true",
                "command:",
                "  executable: '{python_executable}'",
                "  args:",
                *(f"    - {json.dumps(arg)}" for arg in args),
                "working_directory: '{project_root}'",
                "environment:",
                f"  inherit: {str(inherit_environment).lower()}",
                "  variables: {}",
                "io:",
                "  stdin: none",
                "  stdout: '.pf/runtime/agent-runs/{run_id}/{task_id}/stdout.log'",
                "  stderr: '.pf/runtime/agent-runs/{run_id}/{task_id}/stderr.log'",
                "heartbeat:",
                "  mode: file",
                "  path: '.pf/runtime/agent-runs/{run_id}/{task_id}/heartbeat.json'",
                "  optional: true",
                "limits:",
                f"  timeout_seconds: {timeout_seconds}",
                "  max_retries: 0",
                "security:",
                "  allow_shell: false",
                "  require_explicit_executable: false",
                "  allow_network: false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def assert_single_output_contains(
    result: CommandResult, needle: str, task: str
) -> None:
    """Assert single output contains."""
    if needle not in (result.stdout + result.stderr):
        raise AssertionError(
            f"task={task} expected {needle!r} in output\n{diagnostic_text(result)}"
        )


def start_task(
    task_id: str, project: Path, *, driver: Path, expect: int = 0, detach: bool = True
) -> CommandResult:
    """Start the prepared shell worker through the CLI."""
    args = [
        "worker-run",
        "start",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        str(driver),
    ]
    args.append("--detach" if detach else "--wait")
    return pf(*args, expect=expect, timeout=120)


def start_terminal_task(
    project: Path, task_id: str, driver: Path, *, detach: bool
) -> None:
    """Exercise explicit preparation and launch of the generic driver."""
    pf(
        "worker-run",
        "prepare",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        str(driver),
    )
    start_task(task_id, project, driver=driver, detach=detach)


def record_terminal_probe(role: str) -> None:
    """Write observable terminal facts and a bounded stdin sample to stdout."""
    outcome: Queue[bytes | OSError] = Queue()

    def read_byte() -> None:
        try:
            outcome.put(os.read(0, 1))
        except OSError as error:
            outcome.put(error)

    # Raw I/O in a daemon thread also bounds a read from an unexpected open pipe.
    threading.Thread(target=read_byte, daemon=True).start()
    try:
        data = outcome.get(timeout=3)
    except Empty as error:
        raise AssertionError("terminal probe did not get stdin data or EOF") from error
    if isinstance(data, OSError):
        raise data

    try:
        facts = check_worker_terminal()
    except AssertionError as error:
        # Let both observed processes write their diagnostics to the worker log.
        facts = {"terminal_error": str(error)}
    facts.update(role=role, stdin_hex=data.hex())
    print(json.dumps(facts), flush=True)


def run_terminal_probe(report: Path) -> None:
    """Report terminal state from the command and its ordinary child."""
    record_terminal_probe("command")
    subprocess.run(  # nosec B603
        [sys.executable, "-B", str(SMOKE), "--terminal-child"],
        check=True,
        timeout=8,
    )
    print(PROBE_STDERR, file=sys.stderr, flush=True)
    write_leak_report(report)


def run_pid_probe(marker: Path, delay: float, report: Path) -> None:
    """Record the target PID and stay alive for inspection by the smoke driver."""
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker.open("a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")
    time.sleep(delay)
    write_leak_report(report)


def write_leak_report(report: Path) -> None:
    """Write the fixture report with the worker's environment leakage count."""
    leak_count = sum(key.startswith("PF_LEAK_TEST") for key in os.environ)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(f"- leak_keys: `{leak_count}`\n", encoding="utf-8")


def assert_terminal_logs(project: Path, task_id: str, host_window: int) -> None:
    """Check both terminal probes and both prepared log streams after collection."""
    paths = read_json(command_path(project, task_id))["paths"]
    stdout = (project / paths["stdout"]).read_text(encoding="utf-8")
    stderr = (project / paths["stderr"]).read_text(encoding="utf-8")
    probes = [json.loads(line) for line in stdout.splitlines()]
    if [probe.get("role") for probe in probes] != ["command", "child"]:
        raise AssertionError(f"{task_id}: missing command or child evidence: {probes}")
    if any(
        probe.get("visible") is not False
        or not isinstance(probe.get("window"), int)
        or (host_window != 0 and probe["window"] == host_window)
        or probe.get("stdin_hex") != ""
        for probe in probes
    ):
        raise AssertionError(
            f"{task_id}: terminal or stdin isolation failed; "
            f"host_window={host_window}, probes={probes}"
        )
    if PROBE_STDERR not in stderr:
        raise AssertionError(f"{task_id}: missing probe output in stderr log")


def smoke_environment_isolation(project: Path, driver: Path, host_window: int) -> None:
    """Exercise environment isolation."""
    task_id = "env-isolation"
    create_task(project, task_id, title="Environment isolation")
    report_path = project / ".pf/artifacts/env-isolation-report.md"

    start_terminal_task(project, task_id, driver, detach=False)
    pf(
        "worker-run",
        "collect",
        "--project-root",
        str(project),
        "--task",
        task_id,
        expect=0,
    )
    assert_terminal_logs(project, task_id, host_window)
    command = read_json(command_path(project, task_id))
    env = command["command"]["environment"]
    if "PF_LEAK_TEST_SECRET" in env:
        raise AssertionError(
            "isolated worker command environment contains leaked parent variable"
        )

    if "- leak_keys: `0`" not in report_path.read_text(encoding="utf-8"):
        raise AssertionError("shell worker report did not show leak key check")

    assignment_path = project / ".pf" / "assignments" / f"{task_id}.yaml"
    assignment_payload = assignment_path.read_text(encoding="utf-8")
    assignment_path.write_text(
        assignment_payload.rstrip() + "\n# stale-check\n", encoding="utf-8"
    )

    # Comments/lifecycle serialization do not change complete assignment intent.
    pf(
        "worker-run",
        "prepare",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        "test-shell-agent",
        expect=0,
    )
    pf(
        "worker-run",
        "stop",
        "--project-root",
        str(project),
        "--task",
        task_id,
        expect=0,
    )
    import yaml

    changed_assignment = yaml.safe_load(assignment_payload)
    changed_assignment["objective"] = "Different worker intent after capsule creation"
    assignment_path.write_text(
        yaml.safe_dump(changed_assignment, sort_keys=False), encoding="utf-8"
    )

    stale = pf(
        "worker-run",
        "prepare",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        "test-shell-agent",
        expect=1,
    )
    if "assignment capsule is stale" not in (stale.stdout + stale.stderr):
        raise AssertionError("stale assignment capsule prepare check is missing")


def smoke_duplicate_start_sequential(project: Path) -> str:
    """Exercise duplicate start sequential."""
    task_id = "duplicate-start-seq"
    create_task(project, task_id, title="Duplicate start sequential")
    driver = driver_yaml_path(project, "regression-dup-shell-seq", sleep_seconds=20)

    start_task(task_id, project, driver=driver)
    first_state = wait_status(project, task_id, "running", timeout_seconds=10.0)
    if first_state.get("pid") is None:
        raise AssertionError("sequential duplicate start did not populate running pid")
    marker_before = len(read_pid_markers(project, task_id))

    second = start_task(task_id, project, driver=driver)
    assert_single_output_contains(second, "SKIPPED", "duplicate_start_sequential")

    second_state = read_json(status_path(project, task_id))
    if second_state.get("status") != "running":
        raise AssertionError(
            f"second sequential start changed status={second_state.get('status')}"
        )
    if second_state.get("pid") != first_state.get("pid"):
        raise AssertionError("second sequential start replaced active pid")
    if len(read_pid_markers(project, task_id)) != marker_before:
        raise AssertionError("sequential duplicate start wrote extra start marker")

    return task_id


def smoke_duplicate_start_parallel(project: Path) -> str:
    """Exercise duplicate start parallel."""
    task_id = "duplicate-start-par"
    create_task(project, task_id, title="Duplicate start parallel")
    driver = driver_yaml_path(
        project,
        "regression-dup-shell-par",
        sleep_seconds=20,
        task_id_for_marker=task_id,
    )

    outputs: list[CommandResult] = []
    errors: list[BaseException] = []
    start_barrier = threading.Barrier(2)

    def run_once() -> None:
        try:
            start_barrier.wait(timeout=5)
            outputs.append(start_task(task_id, project, driver=driver))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_once), threading.Thread(target=run_once)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise AssertionError(f"parallel duplicate start invocation failed: {errors}")

    state = wait_status(project, task_id, "running", timeout_seconds=10.0)
    if state.get("status") != "running":
        raise AssertionError(f"parallel duplicate start status={state.get('status')}")
    if len(outputs) != 2:
        raise AssertionError(
            f"parallel duplicate start captured {len(outputs)} start outcomes, expected 2"
        )
    texts = [result.stdout + result.stderr for result in outputs]
    running_count = sum(1 for text in texts if "RUNNING:" in text)
    skipped_count = sum(1 for text in texts if "SKIPPED:" in text)
    marker_path_ = marker_path(project, task_id)
    marker_count = 0
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if marker_path_.is_file():
            marker_count = len(
                [
                    line
                    for line in marker_path_.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
            )
        if marker_count == 1:
            break
        if marker_count > 1:
            break
        time.sleep(0.1)
    if running_count != 1:
        raise AssertionError(
            f"parallel duplicate start expected 1 RUNNING outcome, got {running_count}: outputs={texts}"
        )
    if skipped_count != 1:
        raise AssertionError(
            f"parallel duplicate start expected 1 SKIPPED outcome, got {skipped_count}: outputs={texts}"
        )
    if marker_count != 1:
        raise AssertionError(
            f"parallel duplicate start expected 1 marker, got {marker_count}"
        )

    return task_id


def smoke_prepare_while_running(project: Path) -> str:
    """Exercise prepare while running."""
    task_id = "prepare-while-running"
    create_task(project, task_id, title="Prepare while running")
    driver = driver_yaml_path(project, "regression-prepare-shell", sleep_seconds=20)

    start_task(task_id, project, driver=driver)
    before_state = wait_status(project, task_id, "running", timeout_seconds=10.0)
    before_pid = before_state.get("pid")
    before_markers = len(read_pid_markers(project, task_id))

    prepare = pf(
        "worker-run",
        "prepare",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--driver",
        str(driver),
        expect=None,
    )
    if prepare.returncode not in {0, 1}:
        raise AssertionError(
            f"prepare while running returned unexpected code {prepare.returncode}"
        )

    after_state = read_json(status_path(project, task_id))
    if after_state.get("status") != "running":
        raise AssertionError(
            f"prepare while running changed status to {after_state.get('status')}"
        )
    if after_state.get("pid") != before_pid:
        raise AssertionError(
            f"prepare while running changed pid {before_pid} -> {after_state.get('pid')}"
        )
    if len(read_pid_markers(project, task_id)) != before_markers:
        raise AssertionError("prepare while running added extra markers")

    return task_id


def smoke_direct_path_recovery(project: Path, *, driver_root: Path) -> str:
    """Exercise direct path recovery."""
    direct_task = "direct-path-recovery"
    create_task(project, direct_task, title="Direct path recovery")

    direct_driver = driver_yaml_path(
        project, "direct-path-recovery-driver", sleep_seconds=20, base_dir=driver_root
    )

    start_task(direct_task, project, driver=direct_driver)
    wait_status(project, direct_task, "running", timeout_seconds=10.0)
    direct_status = read_json(status_path(project, direct_task))
    direct_command = read_json(command_path(project, direct_task))
    if not direct_status or not direct_command:
        raise AssertionError("direct-path: missing durable artifacts")

    # Force direct-path recovery by making state use missing driver_id and keeping direct driver_ref.
    direct_status["driver_id"] = "missing-direct-driver-id"
    direct_command["driver_ref"] = str(direct_driver)
    write_json(status_path(project, direct_task), direct_status)
    write_json(command_path(project, direct_task), direct_command)

    recovery_tick = pf(
        "supervisor",
        "tick",
        "--project-root",
        str(project),
        "--run",
        RUN_ID,
        expect=None,
        timeout=120,
    )
    output = recovery_tick.stdout + recovery_tick.stderr
    if "runtime driver not found" in output:
        raise AssertionError(
            "direct-path recovery still failing with 'runtime driver not found'"
        )

    return direct_task


def smoke_durable_exit_reconciliation(
    project: Path, driver: Path, host_window: int
) -> str:
    """Exercise durable exit reconciliation."""
    task_id = "durable-exit-reconciliation"
    create_task(project, task_id, title="Durable exit reconciliation")

    start_terminal_task(project, task_id, driver, detach=True)
    # Only the installed wrapper writes the identity-bearing exit receipt.
    exit_path = project / read_json(command_path(project, task_id))["paths"]["exit"]
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if exit_path.is_file():
            break
        time.sleep(0.1)
    if not exit_path.is_file():
        raise AssertionError("detached worker did not write its durable exit contract")

    status = pf(
        "worker-run",
        "status",
        "--project-root",
        str(project),
        "--task",
        task_id,
        expect=0,
    )
    if "status: completed" not in (status.stdout + status.stderr):
        raise AssertionError(
            "worker-run status did not reconcile the durable exit contract"
        )
    reconciled = read_json(status_path(project, task_id))
    if reconciled.get("status") != "completed" or reconciled.get("exit_code") != 0:
        raise AssertionError(f"unexpected reconciled state: {reconciled}")

    collect = pf(
        "worker-run",
        "collect",
        "--project-root",
        str(project),
        "--task",
        task_id,
        expect=0,
    )
    if "DONE:" not in (collect.stdout + collect.stderr):
        raise AssertionError("worker-run collect did not finish a reconciled worker")
    assert_terminal_logs(project, task_id, host_window)
    return task_id


def run_with_terminal_fixture() -> int:
    """Supply synthetic caller input and retain its terminal while the suite runs."""
    command = [sys.executable, "-B", str(SMOKE), "--terminal-fixture"]
    if sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        return subprocess.run(  # nosec B603
            command,
            input=INPUT_MARKER,
            stdout=sys.stdout,
            stderr=sys.stderr,
            startupinfo=startup,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            check=False,
        ).returncode

    import pty

    master, slave = pty.openpty()
    try:
        os.write(master, INPUT_MARKER)
        return subprocess.run(command, stdin=slave, check=False).returncode  # nosec B603
    finally:
        os.close(slave)
        os.close(master)


def main() -> int:
    """Verify `worker-run` lifecycle and inspector behavior."""
    host_window = 0
    if sys.platform == "win32":
        window = check_worker_terminal()["window"]
        if not isinstance(window, int) or window == 0:
            raise AssertionError("terminal smoke requires a hidden caller console")
        host_window = window
    elif not os.isatty(0):
        raise AssertionError("terminal smoke requires live caller stdin from a PTY")

    temp_parent = Path(tempfile.mkdtemp(prefix="pf-worker-shell-"))
    project = None
    cleanup_roots = []
    try:
        temp_root = make_temporary_root("pf-worker-shell", temp_parent)
        cleanup_roots.append(temp_root)
        driver_root = make_temporary_root("pf-worker-shell-driver", temp_parent)
        cleanup_roots.append(driver_root)
        project = make_project(temp_root)
        driver = write_driver_yaml(
            project,
            "regression-generic-terminal",
            ["-B", str(SMOKE), "--terminal-probe", "{expected_report_path}"],
            inherit_environment=False,
            timeout_seconds=30,
        )

        smoke_environment_isolation(project, driver, host_window)

        smoke_duplicate_start_sequential(project)
        smoke_duplicate_start_parallel(project)
        smoke_prepare_while_running(project)
        smoke_direct_path_recovery(project, driver_root=driver_root)
        smoke_durable_exit_reconciliation(project, driver, host_window)
    finally:
        primary_error = sys.exception()
        cleanup_errors: list[Exception] = []
        if project is not None:
            # Creation can succeed before a scenario raises. Include those workers.
            for task_path in sorted((project / ".pf/assignments").glob("*.yaml")):
                try:
                    stop_if_running(project, task_path.stem)
                    ensure_stopped(project, task_path.stem)
                except Exception as error:
                    cleanup_errors.append(error)
        if cleanup_errors:
            if primary_error is not None:
                for cleanup_error in cleanup_errors:
                    primary_error.add_note(f"Worker cleanup failed: {cleanup_error}")
            else:
                raise ExceptionGroup(
                    "Worker cleanup failed; fixture retained", cleanup_errors
                )
        # Retain failed-scenario receipts; never delete a possibly live worker's input.
        if primary_error is not None:
            cleanup_roots = []
        for cleanup_root in cleanup_roots:
            resolved = cleanup_root.resolve()
            if resolved == temp_parent.resolve() or not resolved.is_relative_to(
                temp_parent.resolve()
            ):
                raise AssertionError(
                    "temporary cleanup target escapes the smoke workspace"
                )
            shutil.rmtree(resolved)
        resolved = temp_parent.resolve()
        if (
            resolved.parent != Path(tempfile.gettempdir()).resolve()
            or resolved.name != temp_parent.name
        ):
            raise AssertionError("temporary cleanup target escapes the smoke workspace")
        if primary_error is None:
            shutil.rmtree(resolved)

    print("PASS: worker-run shell regressions smoke")
    return 0


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["--terminal-probe", report_path]:
            run_terminal_probe(Path(report_path))
        case ["--terminal-child"]:
            record_terminal_probe("child")
        case ["--pid-probe", marker, delay, report_path]:
            run_pid_probe(Path(marker), float(delay), Path(report_path))
        case ["--terminal-fixture"]:
            raise SystemExit(main())
        case _:
            raise SystemExit(run_with_terminal_fixture())
