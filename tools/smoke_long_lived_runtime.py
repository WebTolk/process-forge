#!/usr/bin/env python3
"""Smoke test for the long-lived local PF Runtime process."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Barrier
from typing import Any

# Capture before raw_ingress_kernel imports Core.
import processforge  # noqa: E402, F401
import smoke_worker_run_shell as worker
from pf_runtime import host
from pf_runtime.loopback_http import LoopbackHttpClient, loopback_endpoint_url
from pf_runtime.raw_ingress_kernel import _strip_windows_extended_prefix
from processforge_subprocess import (
    CommandResult,
    diagnostic_text,
)
from processforge_subprocess import (
    run_command as run_processforge_command,
)

from processforge_core.common.windows_system import windows_system_directory

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "processforge.py"


def pf(*args: str, expect: int = 0, timeout: int = 120) -> CommandResult:
    """Run the fixture's ProcessForge command and check the expected result."""
    result = run_processforge_command(
        [sys.executable, str(CLI), *args], cwd=ROOT, timeout=timeout
    )
    if result.timed_out:
        raise AssertionError(
            "timeout: " + " ".join(args) + "\n" + diagnostic_text(result)
        )
    if result.returncode != expect:
        raise AssertionError(
            f"expected {expect}, got {result.returncode}: {' '.join(args)}\n{diagnostic_text(result)}"
        )
    return result


def runtime_dir(workplace: Path) -> Path:
    """Locate the runtime state directory for the fixture workplace."""
    return workplace / "runtime" / "pf-runtime"


def service_state(workplace: Path) -> dict[str, object]:
    """Read the runtime service state recorded by the fixture."""
    return json.loads(
        (runtime_dir(workplace) / "service.json").read_text(encoding="utf-8")
    )


def _runtime_pid(workplace: Path) -> int:
    pid = service_state(workplace)["pid"]
    if type(pid) is not int or pid <= 0:
        raise AssertionError("The fixture Runtime must publish a positive PID")
    return pid


def token(workplace: Path) -> str:
    """Read the local runtime token used by the fixture client."""
    return str(
        json.loads((runtime_dir(workplace) / "token.json").read_text(encoding="utf-8"))[
            "token"
        ]
    )


def http_json(
    method: str,
    url: str,
    *,
    bearer: str | None = None,
    payload: dict[str, object] | bytes | None = None,
) -> tuple[int, dict[str, object]]:
    """Send a request to the fixture Runtime over its loopback endpoint."""
    if isinstance(payload, bytes):
        body = payload
    else:
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    status, content = LoopbackHttpClient().request(
        method,
        url,
        headers=headers,
        body=body if method != "GET" else None,
        timeout=5.0,
    )
    if status < 400:
        text = content.decode("utf-8")
        return status, json.loads(text) if text.strip() else {}
    text = content.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        return status, {"error": text}


def check_concurrent_registrations(
    endpoint: str, bearer: str, project_a: Path, project_b: Path
) -> None:
    """Check concurrent registrations."""
    projects = [project_a, project_b] * 6

    def register(item: tuple[int, Path]) -> float:
        index, project = item
        session = f"parallel-{index}"
        started = time.monotonic()
        try:
            code, body = http_json(
                "POST",
                endpoint + "/session/register",
                bearer=bearer,
                payload={
                    "session_id": session,
                    "agent_id": f"parallel-agent-{index}",
                    "project_root": str(project),
                },
            )
        except OSError as exc:
            raise AssertionError(
                f"{session} failed after {time.monotonic() - started:.3f}s: {exc}"
            ) from exc
        if code != 200 or body.get("session_id") != session:
            raise AssertionError(
                f"{session} registration returned HTTP {code}: {body.get('error')}"
            )
        return time.monotonic() - started

    with ThreadPoolExecutor(max_workers=6) as executor:
        durations = list(executor.map(register, enumerate(projects)))
    for index, expected_project in enumerate(projects):
        session = f"parallel-{index}"
        code, body = http_json(
            "POST",
            endpoint + "/project-state",
            bearer=bearer,
            payload={"session_id": session},
        )
        project = body.get("project")
        if (
            code != 200
            or not isinstance(project, dict)
            or Path(str(project.get("project_root"))) != expected_project
        ):
            raise AssertionError(
                f"{session} did not resolve to its registered project (HTTP {code})"
            )
    print(
        f"PASS: 12 session registrations with six clients, slowest response {max(durations):.3f}s",
        flush=True,
    )


def check_concurrent_native_actions(
    endpoint: str, bearer: str, instance: str, project: Path
) -> None:
    """Exercise separate MCP results while the Runtime runs a Director/Inspector pass."""
    ready = Barrier(4)

    def call_tool(
        session: str, name: str, arguments: dict[str, object]
    ) -> dict[str, Any]:
        ready.wait(timeout=10)
        status, body = http_json(
            "POST",
            endpoint + "/mcp",
            bearer=bearer,
            payload={
                "expected_instance_id": instance,
                "session_id": session,
                "request": {
                    "jsonrpc": "2.0",
                    "id": session,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            },
        )
        assert status == 200, (status, body)
        messages = body["messages"]
        assert isinstance(messages, list), body
        (reply,) = messages
        assert reply["id"] == session, reply
        result = reply["result"]
        assert isinstance(result, dict), reply
        return result

    def tick() -> None:
        ready.wait(timeout=10)
        status, body = http_json(
            "POST",
            endpoint + "/tick",
            bearer=bearer,
            payload={
                "project_roots": [str(project)],
                "director": True,
                "inspector": True,
            },
        )
        assert status == 200, (status, body)
        projects = body["projects"]
        assert isinstance(projects, list), body
        (entry,) = projects
        assert entry["director"] == entry["inspector"] == "tick", entry

    sessions = (("sess-a", "codex-a"), ("parallel-0", "parallel-agent-0"))
    with ThreadPoolExecutor(max_workers=4) as executor:
        heartbeats = [
            executor.submit(call_tool, session, "pf.session.heartbeat", {"apply": True})
            for session, _ in sessions
        ]
        refusal = executor.submit(
            call_tool,
            "sess-a",
            "pf.runtime_driver.describe",
            {"driver": "unregistered"},
        )
        scheduler = executor.submit(tick)
        for (session, agent), future in zip(sessions, heartbeats, strict=True):
            reply = future.result()
            assert not reply.get("isError"), reply
            result = json.loads(reply["content"][0]["text"])
            assert result["status"] == "completed", result
            expected = f"HEARTBEAT: {agent} session={session}"
            assert result["native_summary"] == expected, result
        refused = refusal.result()
        assert refused.get("isError") is True, refused
        assert "driver_not_registered" in refused["content"][0]["text"], refused
        scheduler.result()
    print(
        "PASS: concurrent Forge MCP replies, refusal and Runtime scheduling", flush=True
    )


def check_native_action_streams(workplace: Path, project: Path) -> None:
    """Verify independent native result streams in the calling interpreter."""
    streams = sys.stdout, sys.stderr
    arguments = ["--workplace", str(workplace), "--project-root", str(project)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        listing = executor.submit(
            processforge.native_action_result, ["runtime-driver", "list", *arguments]
        )
        description = executor.submit(
            processforge.native_action_result,
            ["runtime-driver", "describe", "--driver", "manual", *arguments],
        )
        listed, described = listing.result(), description.result()
    assert listed.exit_code == described.exit_code == 0, (listed, described)
    assert isinstance(listed.value, list) and any(
        row["id"] == "manual" for row in listed.value
    ), listed
    assert isinstance(described.value, dict), described
    assert described.value["id"] == "manual", described
    assert sys.stdout is streams[0] and sys.stderr is streams[1]

    with StringIO() as escaped, redirect_stderr(escaped):
        failure = processforge.native_action_result(
            [
                "--diagnostic-sink=both",
                "runtime-driver",
                "describe",
                "--driver",
                "fixture-driver-absent",
                *arguments,
            ]
        )
        assert not escaped.getvalue(), escaped.getvalue()
    assert failure.exit_code == 1, failure
    assert "runtime driver not found" in failure.stderr, failure
    records = [
        json.loads(line) for line in failure.stderr.splitlines() if line.startswith("{")
    ]
    assert any(record["code"] == "runtime-driver.failed" for record in records), failure
    from smoke_hook_sqlite_support import event_path, history_records

    logged = history_records(event_path(project), "diagnostics")
    assert any(row["code"] == "runtime-driver.failed" for row in logged), logged
    print(
        "PASS: native actions retain separate values and the process streams",
        flush=True,
    )


def check_director_output(workplace: Path, project: Path) -> None:
    """Exercise a quiet Director tick that actually assigns a waiting handoff."""
    agent = "director-output-agent"
    handoff = "director-output-handoff"
    pf(
        "agent-checkin",
        "--workplace",
        str(workplace),
        "--project-root",
        str(project),
        "--agent",
        agent,
        "--session",
        "director-output-session",
        "--role",
        "reviewer",
    )
    processforge.save_handoff(
        project,
        {
            "schema_version": 1,
            "id": handoff,
            "status": "waiting_for_agent",
            "to": {"required_role": "reviewer"},
        },
    )
    with StringIO() as escaped, redirect_stdout(escaped):
        result, status = host.tick_payload(
            workplace,
            [project],
            processforge,
            director=True,
            projection=False,
            presence=False,
        )
        assert not escaped.getvalue(), escaped.getvalue()
    assert status == 0, result
    ready = processforge.load_yaml_document(
        project / ".pf" / "handoffs" / handoff / "handoff.yaml"
    )
    assert ready["status"] == "ready", ready
    assert ready["assigned_agent"]["lease_id"] == f"lease-{handoff}-{agent}", ready
    print(
        "PASS: automatic Director can grant a lease without process output", flush=True
    )


def declared_oversized_request(
    endpoint: str, bearer: str
) -> tuple[int, dict[str, object]]:
    """Assert header-based body rejection without racing a Windows socket close.

    The Runtime must reject requests above its declared body limit before it
    reads the body.  Sending only headers makes that contract deterministic on
    Windows, where a client still streaming megabytes can receive WSAECONNABORTED
    while the server is already returning the rejection.
    """
    status, content = LoopbackHttpClient().request(
        "POST",
        loopback_endpoint_url(endpoint, "/event"),
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Content-Length": str(1024 * 1024 + 1),
        },
        body=None,
        timeout=5.0,
    )
    text = content.decode("utf-8", errors="replace")
    return status, json.loads(text) if text.strip() else {}


def kill_pid(pid: int) -> None:
    """Stop the fixture Runtime and wait for its process to leave."""
    if sys.platform == "win32":
        windows_directory = windows_system_directory()
        taskkill = windows_directory / "taskkill.exe"
        tasklist = windows_directory / "tasklist.exe"
        # The Windows utility receives the fixture child's numeric PID.
        subprocess.run(  # nosec B603
            [str(taskkill), "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if sys.platform == "win32":
            # The Windows utility receives the fixture child's numeric PID filter.
            probe = subprocess.run(  # nosec B603
                [str(tasklist), "/FI", f"PID eq {pid}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            if str(pid) not in probe.stdout:
                return
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return
        time.sleep(0.1)


def make_project(root: Path, name: str, workplace: Path, mode: str) -> Path:
    """Create the project used by the smoke scenario."""
    project = root / name
    project.mkdir()
    (project / "README.md").write_text(f"# {name}\n", encoding="utf-8")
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
        "project-mode",
        "set",
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--mode",
        mode,
    )
    return project


def write_event(path: Path, payload: dict[str, object]) -> Path:
    """Write the event fixture."""
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def start_runtime(workplace: Path) -> dict[str, object]:
    """Start the fixture runtime and return its reported state."""
    return json.loads(
        pf(
            "runtime",
            "start",
            "--workplace",
            str(workplace),
            "--interval",
            "60",
            "--json",
        ).stdout
    )


def stop_runtime(workplace: Path) -> None:
    """Stop the running fixture runtime."""
    pf("runtime", "stop", "--workplace", str(workplace), timeout=30)


def check_doctor_versions(workplace: Path, client_root: Path) -> None:
    """Check doctor versions."""
    from contextlib import redirect_stdout
    from io import StringIO
    from unittest.mock import patch

    from processforge_core.common.properties import CoreProperties

    pf("runtime", "doctor", "--workplace", str(workplace))
    client_root.mkdir()
    version = "0.0.0-mismatch"
    (client_root / "VERSION").write_text(version + "\n", encoding="utf-8")
    client = CoreProperties.from_distribution(client_root)
    if client.installed().version != version:
        raise AssertionError(
            "doctor fixture could not read the alternative client version"
        )
    output = StringIO()
    with patch(
        "processforge_core.composition.build_core_properties", return_value=client
    ):
        with redirect_stdout(output):
            status = processforge.main(
                ["runtime", "doctor", "--workplace", str(workplace)]
            )
    if status != 1 or "FAIL: runtime core version compatible" not in output.getvalue():
        raise AssertionError(
            f"doctor missed a running core version mismatch: {output.getvalue()}"
        )


def assert_runtime_ready(workplace: Path) -> dict[str, object]:
    """Assert runtime ready."""
    status = json.loads(
        pf("runtime", "status", "--workplace", str(workplace), "--json").stdout
    )
    if status.get("status") != "ready" or status.get("health") != "ready":
        raise AssertionError(f"runtime is not ready: {status}")
    return status


def pid_liveness_checks() -> None:
    """Verify native child-process liveness and PID handling."""
    from types import SimpleNamespace
    from unittest.mock import patch

    import processforge as core

    missing = (
        "ИНФОРМАЦИЯ: Задачи, отвечающие заданным критериям, отсутствуют.\r\n".encode(
            "cp866"
        )
    )
    cases = [
        (missing, False, "localized no-task message"),
        (
            '"агент,служба.exe","4321","Console","1","7 000 K"\r\n'.encode("cp866"),
            True,
            "localized CSV image name",
        ),
        (
            b'"4321.exe","9321","Console","1","4321 K"\r\n',
            False,
            "PID text only in image and memory",
        ),
        (b'"agent.exe","14321","Console","1","70 K"\r\n', False, "PID substring"),
        (b'"agent.exe","4321","Console","1","70 K"\r\n', True, "exact ASCII PID"),
        (b"", False, "empty result"),
    ]
    system_directory = ROOT / ".pf" / "system-directory-fixture"
    with (
        patch.object(core.os, "name", "nt"),
        patch(
            "processforge_core.runtime.observation_inputs.windows_system_directory",
            return_value=system_directory,
        ),
    ):
        for output, expected, label in cases:
            with patch.object(
                core.subprocess,
                "run",
                return_value=SimpleNamespace(stdout=output, returncode=0),
            ) as probe:
                from processforge_core.runtime.observation_inputs import (
                    WorkerObservationInputService,
                )

                if (
                    WorkerObservationInputService().process_pid_running(4321)
                    is not expected
                ):
                    raise AssertionError(f"PID liveness mismatch: {label}")
                argv = probe.call_args.args[0]
                if argv != [
                    str(system_directory / "tasklist.exe"),
                    "/FI",
                    "PID eq 4321",
                    "/FO",
                    "CSV",
                    "/NH",
                ]:
                    raise AssertionError(f"PID filter missing: {argv}")
                if probe.call_args.kwargs.get("text"):
                    raise AssertionError(
                        "tasklist must not use the interpreter's locale decoder"
                    )
    with (
        patch.object(core.os, "name", "posix"),
        patch.object(sys, "platform", "darwin"),
    ):
        for outcome, expected in (
            (None, True),
            (ProcessLookupError(), False),
            (PermissionError(), True),
        ):
            with patch.object(core.os, "kill", side_effect=outcome):
                from processforge_core.runtime.observation_inputs import (
                    WorkerObservationInputService,
                )

                if (
                    WorkerObservationInputService().process_pid_running(4321)
                    is not expected
                ):
                    raise AssertionError("POSIX process probe behavior changed")
    print("PASS: localized tasklist PID and portable signal probe")
    if sys.platform.startswith("linux") and hasattr(os, "pidfd_open"):
        from processforge_core.runtime.observation_inputs import (
            WorkerObservationInputService,
        )

        # The Python interpreter executes source defined by this fixture.
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:  # nosec B603
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            if WorkerObservationInputService().process_pid_running(child.pid):
                raise AssertionError(
                    "exited Linux child still counted as running before wait"
                )
        print("PASS: Linux recognizes an exited process before its parent reaps it")


@contextmanager
def smoke_workspace():
    """Exercise workspace."""
    parent = Path(tempfile.gettempdir()).resolve()
    root = Path(tempfile.mkdtemp(prefix="pf-long-lived-runtime-", dir=parent))
    try:
        yield root
    except BaseException:
        # Keep evidence and inputs if a worker or Runtime could not be stopped.
        print("FAIL: long-lived Runtime fixture retained", file=sys.stderr)
        raise
    else:
        resolved = root.resolve()
        if resolved.parent != parent or not resolved.name.startswith(
            "pf-long-lived-runtime-"
        ):
            raise AssertionError("temporary cleanup target escapes the smoke workspace")
        shutil.rmtree(resolved)


def main() -> int:
    """Verify the long-lived local PF Runtime process."""
    pid_liveness_checks()
    # public-cleanliness: allow-private-path-fixture
    extended_drive = r"\\?\C:\fixture\runtime"
    # public-cleanliness: allow-private-path-fixture
    normal_drive = r"C:\fixture\runtime"
    if _strip_windows_extended_prefix(extended_drive) != normal_drive:
        raise AssertionError("Win32 extended drive path normalization failed")
    if (
        _strip_windows_extended_prefix(r"\\?\UNC\server\share\runtime")
        != r"\\server\share\runtime"
    ):
        raise AssertionError("Win32 extended UNC path normalization failed")
    with smoke_workspace() as root:
        workplace = root / "workplace"
        runtime_started = False
        worker_attempted = False
        worker_task = "runtime-observed-worker"
        pf("workplace-init", "--workplace", str(workplace), "--apply")
        pf(
            "workplace-mode",
            "set",
            "--workplace",
            str(workplace),
            "--director-enabled",
            "true",
            "--director-office-enabled",
            "true",
        )
        project_a = make_project(root, "project-a", workplace, "organized")
        project_b = make_project(root, "project-b", workplace, "simple")
        check_native_action_streams(workplace, project_a)
        check_director_output(workplace, project_a)

        try:
            first = start_runtime(workplace)
            runtime_started = True
            second = start_runtime(workplace)
            if (
                first.get("pid") != second.get("pid")
                or second.get("status") != "already_running"
            ):
                raise AssertionError(
                    f"singleton start did not reuse active runtime: first={first} second={second}"
                )

            initial_service = service_state(workplace)
            initial_lock = json.loads(
                (runtime_dir(workplace) / "runtime.lock").read_text(encoding="utf-8")
            )
            if not initial_service.get("instance_id") or initial_service.get(
                "instance_id"
            ) != initial_lock.get("instance_id"):
                raise AssertionError(
                    "ready runtime lock and service state do not share one instance_id"
                )
            (runtime_dir(workplace) / "runtime.lock").unlink()
            orphaned_start = pf(
                "runtime", "start", "--workplace", str(workplace), expect=1
            )
            if "requires stop/recovery" not in (
                orphaned_start.stdout + orphaned_start.stderr
            ):
                raise AssertionError(
                    f"orphaned live runtime allowed a second start: {diagnostic_text(orphaned_start)}"
                )
            stop_runtime(workplace)
            runtime_started = False
            first = start_runtime(workplace)
            runtime_started = True
            if first.get("status") != "started":
                raise AssertionError(
                    f"orphaned runtime did not stop and restart cleanly: {first}"
                )
            initial_service = service_state(workplace)
            endpoint = str(initial_service["endpoint"]).rstrip("/")
            code, _body = http_json("POST", endpoint + "/event", payload={})
            if code != 401:
                raise AssertionError(f"unauthorized IPC returned {code}, expected 401")
            code, _body = declared_oversized_request(endpoint, token(workplace))
            if code != 400:
                raise AssertionError(
                    f"oversized IPC body returned {code}, expected 400"
                )

            pf(
                "runtime",
                "session-register",
                "--workplace",
                str(workplace),
                "--session",
                "sess-a",
                "--agent",
                "codex-a",
                "--project-root",
                str(project_a),
                "--json",
            )
            pf(
                "runtime",
                "session-register",
                "--workplace",
                str(workplace),
                "--session",
                "sess-b",
                "--agent",
                "codex-b",
                "--project-root",
                str(project_b),
                "--json",
            )
            check_concurrent_registrations(
                endpoint, token(workplace), project_a, project_b
            )
            check_concurrent_native_actions(
                endpoint,
                token(workplace),
                str(initial_service["instance_id"]),
                project_a,
            )

            event_a = write_event(
                root / "event-a.json",
                {
                    "schema_version": 1,
                    "event_id": "long-lived-a-start",
                    "event_type": "agent.session.started",
                    "source": {
                        "adapter": "codex-hooks",
                        "agent": "codex-a",
                        "session_id": "sess-a",
                        "role": "worker",
                    },
                    "project_root": str(project_a),
                    "role": "worker",
                    "payload": {"status": "started"},
                },
            )
            duplicate = json.loads(
                pf(
                    "runtime",
                    "event",
                    "--workplace",
                    str(workplace),
                    "--input",
                    str(event_a),
                    "--json",
                ).stdout
            )
            duplicate = json.loads(
                pf(
                    "runtime",
                    "event",
                    "--workplace",
                    str(workplace),
                    "--input",
                    str(event_a),
                    "--json",
                ).stdout
            )
            if duplicate.get("duplicate") is not True:
                raise AssertionError(
                    "duplicate event was not recognized through long-lived runtime"
                )

            state_a = json.loads(
                pf(
                    "runtime",
                    "project-state",
                    "--workplace",
                    str(workplace),
                    "--session",
                    "sess-a",
                    "--json",
                ).stdout
            )
            state_b = json.loads(
                pf(
                    "runtime",
                    "project-state",
                    "--workplace",
                    str(workplace),
                    "--session",
                    "sess-b",
                    "--json",
                ).stdout
            )
            if state_a["project"]["project_id"] == state_b["project"]["project_id"]:
                raise AssertionError("runtime sessions were not isolated by project")
            code, body = http_json(
                "POST",
                endpoint + "/project-state",
                bearer=token(workplace),
                payload={"session_id": "sess-a", "project_root": str(project_b)},
            )
            if code != 403:
                raise AssertionError(
                    f"cross-project session read returned {code}, expected 403: {body}"
                )
            code, body = http_json(
                "POST",
                endpoint + "/event",
                bearer=token(workplace),
                payload={
                    "event_id": "cross-project-event",
                    "event_type": "agent.tool.completed",
                    "source": {
                        "adapter": "generic",
                        "agent": "codex-a",
                        "session_id": "sess-a",
                    },
                    "project_root": str(project_b),
                },
            )
            if code != 403:
                raise AssertionError(
                    f"cross-project session event returned {code}, expected 403: {body}"
                )

            pf(
                "run-create",
                "--project-root",
                str(project_a),
                "--id",
                worker.RUN_ID,
                "--title",
                "Runtime observed worker",
                "--process",
                "task-batch-execution",
                "--apply",
            )
            worker.create_task(project_a, worker_task, title="Runtime observed worker")
            driver = worker.driver_yaml_path(
                project_a,
                "runtime-observed-worker",
                sleep_seconds=300,
                timeout_seconds=300,
            )
            worker_attempted = True
            worker.start_task(worker_task, project_a, driver=driver)
            worker.wait_status(project_a, worker_task, "running")
            active_workers = assert_runtime_ready(workplace).get("active_workers")
            if type(active_workers) is not int or active_workers < 1:
                raise AssertionError(
                    "runtime status did not report active worker state"
                )

            tick = json.loads(
                pf(
                    "runtime",
                    "tick",
                    "--workplace",
                    str(workplace),
                    "--project-root",
                    str(project_a),
                    "--project-root",
                    str(project_b),
                    "--director",
                    "--inspector",
                    "--json",
                ).stdout
            )
            director_results = {
                item.get("director")
                for item in tick.get("projects", [])
                if isinstance(item, dict)
            }
            if (
                "tick" not in director_results
                or "skipped_simple" not in director_results
            ):
                raise AssertionError(
                    f"runtime scheduler did not distinguish organized/simple projects: {tick}"
                )

            check_doctor_versions(workplace, root / "other-client")

            stop_runtime(workplace)
            runtime_started = False
            stopped = json.loads(
                pf("runtime", "status", "--workplace", str(workplace), "--json").stdout
            )
            if stopped.get("status") != "stopped":
                raise AssertionError(
                    f"graceful stop did not persist stopped state: {stopped}"
                )

            stale_root = runtime_dir(workplace)
            stale_root.mkdir(parents=True, exist_ok=True)
            # The Python interpreter executes source defined by this fixture.
            starting = subprocess.Popen(  # nosec B603
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                starting_instance = "smoke-starting-instance"
                (stale_root / "service.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "instance_id": starting_instance,
                            "status": "starting",
                            "health": "starting",
                            "pid": starting.pid,
                            "endpoint": "",
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (stale_root / "runtime.lock").write_text(
                    json.dumps({"instance_id": starting_instance, "pid": starting.pid})
                    + "\n",
                    encoding="utf-8",
                )
                blocked_start = pf(
                    "runtime",
                    "start",
                    "--workplace",
                    str(workplace),
                    "--timeout",
                    "1",
                    expect=1,
                )
                if "still starting" not in (
                    blocked_start.stdout + blocked_start.stderr
                ):
                    raise AssertionError(
                        f"parallel start did not preserve a live starting singleton: {diagnostic_text(blocked_start)}"
                    )
                if (
                    not (stale_root / "runtime.lock").is_file()
                    or starting.poll() is not None
                ):
                    raise AssertionError(
                        "parallel start removed a live starting singleton lock"
                    )
                stop_starting = pf(
                    "runtime", "stop", "--workplace", str(workplace), "--timeout", "1"
                )
                if "RUNTIME: stopped" not in stop_starting.stdout:
                    raise AssertionError(
                        f"runtime stop did not handle endpoint-unpublished process: {stop_starting.stdout}"
                    )
                starting.wait(timeout=5)
            finally:
                if starting.poll() is None:
                    starting.terminate()
                    try:
                        starting.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        starting.kill()

            (stale_root / "service.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "ready",
                        "health": "ready",
                        "pid": 999999,
                        "endpoint": "http://127.0.0.1:9",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (stale_root / "runtime.lock").write_text(
                json.dumps({"pid": 999999}) + "\n", encoding="utf-8"
            )
            recovered = start_runtime(workplace)
            runtime_started = True
            if recovered.get("status") != "started":
                raise AssertionError(
                    f"runtime did not recover stale singleton state: {recovered}"
                )

            stop_runtime(workplace)
            runtime_started = False
            # The Python interpreter executes source defined by this fixture.
            pid_reused = subprocess.Popen(  # nosec B603
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                (stale_root / "service.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "status": "ready",
                            "health": "ready",
                            "pid": pid_reused.pid,
                            "endpoint": "http://127.0.0.1:9",
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                (stale_root / "runtime.lock").write_text(
                    json.dumps({"pid": pid_reused.pid}) + "\n", encoding="utf-8"
                )
                # A live PID with incomplete ownership metadata is not proof
                # of stale state. Fail closed until that process is gone.
                lock_before = (stale_root / "runtime.lock").read_bytes()
                refused = pf(
                    "runtime",
                    "start",
                    "--workplace",
                    str(workplace),
                    "--json",
                    expect=1,
                )
                if "orphaned" not in refused.stderr or pid_reused.poll() is not None:
                    raise AssertionError(
                        f"unverifiable live owner was not preserved: {refused}"
                    )
                if (stale_root / "runtime.lock").read_bytes() != lock_before:
                    raise AssertionError("unverifiable live owner lock was changed")
            finally:
                pid_reused.terminate()
                try:
                    pid_reused.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pid_reused.kill()
                    pid_reused.wait(timeout=5)

            recovered = start_runtime(workplace)
            runtime_started = True
            if recovered.get("status") != "started":
                raise AssertionError(
                    f"runtime did not recover after unverifiable owner exited: {recovered}"
                )

            pid = _runtime_pid(workplace)
            kill_pid(pid)
            runtime_started = False
            restarted = start_runtime(workplace)
            runtime_started = True
            if restarted.get("status") not in {"started", "already_running"}:
                raise AssertionError(
                    f"runtime did not restart after crash: {restarted}"
                )
            active_workers = assert_runtime_ready(workplace).get("active_workers")
            if type(active_workers) is not int or active_workers < 1:
                raise AssertionError(
                    "active worker state was lost across runtime crash/restart"
                )

            stop_runtime(workplace)
            runtime_started = False
            pf(
                "runtime-host",
                "event",
                "--workplace",
                str(workplace),
                "--input",
                str(event_a),
                "--json",
            )
            pf(
                "project-mode",
                "status",
                "--project-root",
                str(project_a),
                "--workplace",
                str(workplace),
            )
            pf(
                "agent-director-tick",
                "--workplace",
                str(workplace),
                "--project-root",
                str(project_a),
            )
            pf("execution-inspector-tick", "--project-root", str(project_a))

            manifest_b = project_b / ".pf" / "process-forge.yaml"
            broken_b = project_b / ".pf" / "process-forge.yaml.broken"
            manifest_b.rename(broken_b)
            try:
                state_a_after_b_break = json.loads(
                    pf(
                        "runtime-host",
                        "project-state",
                        "--workplace",
                        str(workplace),
                        "--session",
                        "sess-a",
                        "--json",
                    ).stdout
                )
                if (
                    state_a_after_b_break["project"]["project_id"]
                    != state_a["project"]["project_id"]
                ):
                    raise AssertionError("broken project B affected project A routing")
            finally:
                broken_b.rename(manifest_b)

            pf("events-validate", "--project-root", str(project_a))
            pf("events-validate", "--project-root", str(project_b))
        finally:
            try:
                if worker_attempted:
                    worker.stop_if_running(project_a, worker_task)
                    worker.ensure_stopped(project_a, worker_task)
            finally:
                if runtime_started:
                    stop_runtime(workplace)

    print("PASS: long-lived runtime smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
