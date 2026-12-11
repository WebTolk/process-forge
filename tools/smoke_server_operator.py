#!/usr/bin/env python3
"""Negotiated server stop and actual authenticated HTTP admission guards."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from http.client import HTTPException
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import processforge as core
import smoke_server_console
from pf_runtime import service

ROOT = Path(__file__).resolve().parents[1]


def put(path, value):
    """Create parent directories and write a fixture JSON record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def wait_until(predicate, timeout=3):
    """Poll the fixture predicate until success or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        threading.Event().wait(0.01)
    return False


def check_windows_launchers(root: Path) -> None:
    """Check Windows launchers."""
    from processforge_core.project.runtime_launchers import (
        ProjectRuntimeLauncherBuilder,
    )

    fixture = root / "batch launchers with spaces"
    fixture.mkdir()
    launchers = [fixture / "pf.bat", fixture / "pf-server.bat"]
    for entry in launchers:
        shutil.copyfile(ROOT / "bin" / entry.name, entry)

    flow = fixture / ".pf"
    project_entry = flow / "runtime" / "bin" / "pf.bat"
    project_entry.parent.mkdir(parents=True)
    files = ProjectRuntimeLauncherBuilder().project_runtime_launcher_files(flow)
    project_entry.write_text(files[project_entry], encoding="utf-8")
    launchers.append(project_entry)

    python_only = fixture / "python only"
    python_only.mkdir()
    (python_only / "python.cmd").write_text(
        '@"%PF_SMOKE_PYTHON%" %*\n@exit /b %errorlevel%\n', encoding="ascii"
    )
    fallback = {
        **os.environ,
        "PATH": str(python_only),
        "PF_SMOKE_PYTHON": sys.executable,
    }
    calls = fixture / "calls.jsonl"
    for entry in launchers:
        entry.with_suffix(".py").write_text(
            "import json, sys\n"
            "with open('calls.jsonl', 'a', encoding='utf-8') as f:\n"
            "    print(json.dumps(sys.argv[1:]), file=f)\n"
            "sys.exit(int(sys.argv[-1]))\n",
            encoding="utf-8",
        )
        for env in (None, fallback):
            for expected in (0, 7, 9009):
                calls.write_text("", encoding="utf-8")
                args = ["argument with spaces", str(expected)]
                # The entry point and arguments belong to the isolated launcher fixture.
                result = subprocess.run(  # nosec B603
                    [str(entry), *args],
                    cwd=fixture,
                    env=env,
                    capture_output=True,
                    timeout=30,
                )
                assert result.returncode == expected, (entry.name, expected, result)
                invocations = calls.read_text(encoding="utf-8").splitlines()
                assert [json.loads(line) for line in invocations] == [args]


def check_disconnected_responses(workplace):
    """A lost response must not retry an accepted event or prevent shutdown."""
    cases = [
        (error, write, "/event")
        for error in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)
        for write in (1, 2)
    ]
    cases += [(ConnectionAbortedError, write, "/shutdown") for write in (1, 2)]
    for error, failed_write, path in cases:
        case_root = workplace / f"{error.__name__}-{failed_write}-{path[1:]}"
        runtime = service.RuntimeProcess(case_root, core, interval=2)
        service.acquire_singleton(case_root, core, runtime.instance_id)
        runtime.state.update(status="ready", health="ready")
        done, failures, statuses = threading.Event(), [], []
        base: Any = runtime.make_handler()

        class DisconnectedHandler(base):
            def setup(self):
                super().setup()
                original_write = self.wfile.write
                writes = 0

                def write(data):
                    nonlocal writes
                    writes += 1
                    if self.path == path and writes >= failed_write:
                        raise error("client disconnected")
                    return original_write(data)

                self.wfile.write = write

            def send_response(self, status, message=None):
                statuses.append(status)
                super().send_response(status, message)

            def finish(self):
                try:
                    super().finish()
                finally:
                    done.set()

        server = ThreadingHTTPServer(("127.0.0.1", 0), DisconnectedHandler)
        setattr(server, "handle_error", lambda *args: failures.append(sys.exception()))
        thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
        )
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        try:
            with (
                patch.object(
                    service.host, "ingest_event", return_value={"accepted": True}
                ) as ingest,
                patch.object(service, "append_operator_log") as log,
            ):
                try:
                    service.http_json("POST", endpoint + path, runtime.token, {})
                except (OSError, HTTPException):
                    pass  # The client cannot receive a response on its lost connection.
                assert done.wait(3), (error, failed_write, path)
                assert failures == [], failures
                assert statuses == [200], (path, error, failed_write, statuses)
                assert not any(
                    call.args[2] == "request.error" for call in log.call_args_list
                )
                assert runtime.active_requests == 0
                assert ingest.call_count == (1 if path == "/event" else 0)
                assert runtime.stop_event.is_set() == (path == "/shutdown")
                assert (
                    service.http_json("GET", endpoint + "/readyz", runtime.token)[0]
                    == 200
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            service.release_singleton(case_root, runtime.instance_id, core)


def main():
    """Verify negotiated server stopping and authenticated HTTP admission."""
    with tempfile.TemporaryDirectory(prefix="pf-server spaces-") as temp:
        root = Path(temp)
        wp, project = root / "workplace", root / "project"
        put(project / ".pf/process-forge.yaml", {"project": {"id": "operator-fixture"}})
        cache_path = wp / "runtime/pf-runtime-host/state.json"
        put(cache_path, {"projects": [{"project_root": str(project)}], "sessions": {}})
        worker = project / ".pf/runtime/agent-runs/task/attempt/status.json"
        runtime = service.RuntimeProcess(wp, core, interval=2)
        service.acquire_singleton(wp, core, runtime.instance_id)
        runtime.state.update(status="ready", health="ready")
        check_disconnected_responses(wp / "disconnected-responses")
        handler_finished = threading.Event()
        base_handler: Any = runtime.make_handler()

        class ObservedHandler(base_handler):
            def do_POST(self):
                try:
                    super().do_POST()
                finally:
                    if self.path == "/event":
                        handler_finished.set()

        server = ThreadingHTTPServer(("127.0.0.1", 0), ObservedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        guarded = dict(require_idle=True, expected_instance_id=runtime.instance_id)

        def post(path, payload, token=runtime.token):
            return service.http_json("POST", endpoint + path, token, payload)

        try:
            assert post("/shutdown", guarded, "wrong")[0] == 401
            assert (
                post("/shutdown", {**guarded, "expected_instance_id": "old"})[0] == 409
            )
            put(worker, {"status": "running"})
            assert (
                post("/shutdown", guarded)[0] == 409 and not runtime.stop_event.is_set()
            )
            put(worker, {"status": "completed"})
            saved_selector = cache_path.read_bytes()
            cache_path.write_text("invalid")
            assert post("/shutdown", guarded)[0] == 409
            cache_path.write_bytes(saved_selector)
            entered, release = threading.Event(), threading.Event()

            def slow_event(*args, **kwargs):
                entered.set()
                assert release.wait(5)
                return {"ok": True}

            responses = []
            with patch.object(service.host, "ingest_event", slow_event):
                request = threading.Thread(
                    target=lambda: responses.append(post("/event", {})), daemon=True
                )
                request.start()
                assert entered.wait(3)
                assert runtime.active_requests == 1
                assert post("/shutdown", guarded)[0] == 409
                assert runtime.state["status"] == "ready"
                release.set()
                request.join(4)
            # Receiving the response is earlier than the server's finally block.
            assert handler_finished.wait(3)
            assert responses[0][0] == 200 and runtime.active_requests == 0
            with patch.object(
                service.host,
                "ingest_event",
                side_effect=ValueError("application failure"),
            ):
                code, body = post("/event", {})
                assert code == 400 and body == {"error": "application failure"}
                assert wait_until(lambda: runtime.active_requests == 0)
            runtime.scheduler_active = True
            assert post("/shutdown", guarded)[0] == 409
            runtime.scheduler_active = False
            observed, finish = threading.Event(), threading.Event()

            def held_guard(*args, **kwargs):
                observed.set()
                assert finish.wait(5)
                return {"counts": {"running": 1}}

            with patch.object(service.metrics_core(), "observe", held_guard):
                shutdown_response = []
                shutdown_request = threading.Thread(
                    target=lambda: shutdown_response.append(post("/shutdown", guarded)),
                    daemon=True,
                )
                shutdown_request.start()
                assert observed.wait(3)
                assert post("/event", {})[0] == 503
                assert post("/shutdown", guarded)[0] == 409
                finish.set()
                shutdown_request.join(4)
                assert shutdown_response[0][0] == 409 and wait_until(
                    lambda: not runtime.shutdown_check
                )
            assert post("/shutdown", guarded)[0] == 200 and runtime.stop_event.wait(3)
            assert post("/event", {})[0] == 503
            # Explicit legacy/force request retains compatibility, despite busy records.
            runtime.state["status"] = "ready"
            runtime.stop_event.clear()
            put(worker, {"status": "running"})
            assert post("/shutdown", {})[0] == 200 and runtime.stop_event.wait(3)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            service.release_singleton(wp, runtime.instance_id, core)
        args = argparse.Namespace(
            command="server", workplace=str(wp), force=False, timeout=1
        )
        inspection: dict[str, Any] = {
            "kind": "ready",
            "state": {"pid": 1, "endpoint": endpoint, "instance_id": "owner"},
            "pid": 1,
        }
        with (
            patch.object(core, "resolve_workplace_root", return_value=wp),
            patch.object(service, "inspect_lifecycle", return_value=inspection),
            patch.object(service, "http_json") as call,
        ):
            try:
                service.command_stop(args, core)
            except SystemExit as exc:
                assert "lacks guarded" in str(exc)
            else:
                raise AssertionError("old service received unsafe fallback")
            call.assert_not_called()
        from processforge_core.runtime.observation_inputs import (
            WorkerObservationInputService,
        )

        with (
            patch.object(core, "resolve_workplace_root", return_value=wp),
            patch.object(service, "inspect_lifecycle", return_value=inspection),
            patch.object(service, "http_json", return_value=(200, {})) as call,
            patch.object(
                WorkerObservationInputService, "process_pid_running", return_value=False
            ),
            patch.object(service, "cleanup_stale_runtime"),
        ):
            inspection["state"]["capabilities"] = {"guarded_shutdown": 1}
            with redirect_stdout(io.StringIO()):
                assert service.command_stop(args, core) == 0
            assert call.call_args.kwargs["payload"] == {
                "require_idle": True,
                "expected_instance_id": "owner",
            }
            args.force = True
            with redirect_stdout(io.StringIO()):
                assert service.command_stop(args, core) == 0
            assert call.call_args.kwargs["payload"] == {}
        missing = root / "does not exist"
        # The repository CLI receives a fixture-built argument vector.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                "-B",
                str(ROOT / "bin/pf-server.py"),
                "status",
                "--workplace",
                str(missing),
                "--json",
            ],
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert (
            json.loads(result.stdout)["runtime"]["lifecycle"] == "not_running"
            and not missing.exists()
        )
        # Both launcher and quoted arguments live in paths with spaces.
        fixture = root / "quoted launcher"
        (fixture / "bin").mkdir(parents=True)
        (fixture / "tools").mkdir()
        for name in ("pf.py", "pf-server.py"):
            shutil.copyfile(ROOT / "bin" / name, fixture / "bin" / name)
        (fixture / "tools/processforge.py").write_text(
            "import json,sys; print(json.dumps(sys.argv[1:]))"
        )
        # The repository CLI receives a fixture-built argument vector.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                "-B",
                str(fixture / "bin/pf-server.py"),
                "status",
                "--workplace",
                str(missing),
                "--json",
            ],
            capture_output=True,
            timeout=30,
        )
        assert json.loads(result.stdout) == [
            "server",
            "status",
            "--workplace",
            str(missing),
            "--json",
        ]
        if os.name == "nt":
            check_windows_launchers(root)
        parsed = core.build_parser().parse_args(
            ["server", "run", "--workplace", str(wp), "--console"]
        )
        assert parsed.func is core.command_runtime_serve and parsed.console
        broken = root / "invalid configuration"
        broken.mkdir()
        (broken / "configuration.yaml").write_text(
            "runtime: [PRIVATE_CANARY\n", encoding="utf-8"
        )
        # The repository CLI receives a fixture-built argument vector.
        invalid_config = subprocess.run(  # nosec B603
            [
                sys.executable,
                "-B",
                str(ROOT / "tools/processforge.py"),
                "server",
                "run",
                "--workplace",
                str(broken),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert invalid_config.returncode == 1 and invalid_config.stdout == ""
        assert invalid_config.stderr.strip() == "FAIL: configuration_yaml_invalid", (
            invalid_config.stderr
        )
        assert set(p.name for p in broken.iterdir()) == {"configuration.yaml"}

        class Console(io.StringIO):
            encoding = "ascii"

            def isatty(self):
                return True

        for enabled, stream in (
            (True, Console()),
            (False, Console()),
            (True, io.StringIO()),
        ):
            parsed.console = enabled
            with (
                patch.object(service, "RuntimeProcess") as process,
                redirect_stdout(stream),
            ):
                process.return_value.serve.return_value = 0
                assert service.command_serve(parsed, core) == 0
            text = stream.getvalue()
            assert bool(text) == stream.isatty()
            if text:
                assert "ProcessForge" in text and "closing this window stops" in text
                assert (
                    f"App Server Core {core.CORE_PROPERTIES.loaded.version} | PID"
                    in text
                )
                assert all(ord(char) < 128 for char in text) and "\x1b" not in text
    assert smoke_server_console.main() == 0
    print(
        "PASS: actual HTTP busy/unknown/inflight/owner/auth guards, force, old capability refusal, launcher and readonly JSON"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
