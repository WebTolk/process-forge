#!/usr/bin/env python3
"""Prove Runtime status does not wait for scheduler reconciliation."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from pf_runtime import service  # noqa: E402


class CoreStub:
    """Supply empty presence records to the runtime timeout probe."""

    @staticmethod
    def iter_agent_presence(_workplace_root: Path) -> list[dict[str, object]]:
        """Return the stubbed agent presence collection."""
        return []


def check_readiness(root: Path) -> None:
    """Distinguish a stalled probe, HTTP rejection, valid refusal and recovery."""
    waiting = threading.Event()
    release = threading.Event()
    requests: list[tuple[str, bool]] = []
    probe = (503, b'{"error":"private-response"}')

    class Handler(BaseHTTPRequestHandler):
        """Serve the readiness probe and require credentials for live status."""

        timeout = 5.0

        def do_GET(self) -> None:
            """Hold the first probe until the client has returned."""
            auth = self.headers.get("Authorization")
            requests.append((self.path, auth is not None))
            if self.path == "/readyz":
                if not release.is_set():
                    waiting.set()
                    release.wait(timeout=5)
                    waiting.clear()
                    return
                code, body = probe
            elif self.path == "/status" and auth == "Bearer fixture-token":
                code, body = 200, b'{"status":"ready","health":"ready"}'
            else:
                code, body = 403, b"{}"
            self.send_response_only(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        owner = {"pid": os.getpid(), "instance_id": "readiness-fixture"}
        service.write_json_atomic(service.lock_path(root), owner)
        service.write_json_atomic(
            service.service_path(root),
            {
                **owner,
                "status": "ready",
                "health": "ready",
                "endpoint": f"http://127.0.0.1:{server.server_port}",
            },
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            stalled = service.status_payload(root, CoreStub())
            assert waiting.is_set(), "the server must still be holding the probe"
            assert requests == [("/readyz", False)]
            assert stalled["last_status_error"] == {"error": "readyz_transport_failed"}
            release.set()
            rejected = service.status_payload(root, CoreStub())
            assert rejected["last_status_error"] == {
                "error": "readyz_http_error",
                "http_status": 503,
            }
            assert "private-response" not in str(rejected)
            assert "/readyz transport" in " ".join(service._status_warnings(stalled))
            assert "/readyz returned HTTP 503" in " ".join(
                service._status_warnings(rejected)
            )
            probe = (200, b'{"ready":false}')
            unready = service.status_payload(root, CoreStub())
            assert "last_status_error" not in unready
            for result in (stalled, rejected, unready):
                assert result["status_source"] == "snapshot"
                assert result["runtime"] == {
                    "running": True,
                    "status": "failed",
                    "health": "failed",
                }
            assert not service.token_path(root).exists()
            service.write_json_atomic(
                service.token_path(root), {"token": "fixture-token"}
            )
            probe = (200, b'{"ready":true}')
            live = service.status_payload(root, CoreStub())
            assert live["status_source"] == "live" and live["status"] == "ready"
            assert "last_status_error" not in live
            assert requests == [("/readyz", False)] * 4 + [("/status", True)]
        finally:
            release.set()
            server.shutdown()
            thread.join()


def main() -> int:
    """Prove Runtime status does not wait for scheduler reconciliation."""
    lock_acquired = threading.Event()

    def hold_scheduler_lock() -> None:
        with service.host.state_lock():
            lock_acquired.set()
            time.sleep(2.2)

    holder = threading.Thread(target=hold_scheduler_lock, daemon=True)
    holder.start()
    if not lock_acquired.wait(timeout=1):
        raise AssertionError("scheduler lock was not acquired")

    def fixture_state(
        workplace_root: Path, *, sessions: bool = True, prepare: bool = True
    ) -> dict[str, Any]:
        return {"projects": [], "sessions": {}}

    original_load_state = service.host.load_state
    try:
        service.host.load_state = fixture_state
        runtime = service.RuntimeProcess.__new__(service.RuntimeProcess)
        runtime.workplace_root = Path(".")
        runtime.core = CoreStub()
        runtime.state_lock = threading.RLock()
        runtime.state = {"status": "ready", "health": "ready"}
        runtime.stop_event = threading.Event()
        runtime.scheduler_thread = None
        runtime._init_diagnostics()
        started = time.monotonic()
        payload = runtime.status_payload()
        elapsed = time.monotonic() - started
    finally:
        service.host.load_state = original_load_state
        holder.join(timeout=3)

    if (
        payload.get("status") != "ready"
        or payload.get("health") != "ready"
        or payload.get("status_source") != "live"
        or payload.get("observation_status") != "complete"
    ):
        raise AssertionError(payload)
    if elapsed >= 1.0:
        raise AssertionError(
            f"status waited for scheduler reconciliation: {elapsed:.3f}s"
        )

    with tempfile.TemporaryDirectory(prefix="pf-runtime-status-tail-") as raw:
        check_readiness(Path(raw))
        journal = Path(raw) / "events.ndjson"
        with journal.open("w", encoding="utf-8", newline="\n") as handle:
            for index in range(50_000):
                handle.write(
                    f'{{"event_id":"history-{index:05d}","event_type":"tool"}}\n'
                )
            handle.write('{"event_id":"latest","event_type":"session.end"}\n')
            handle.write("not-json\n")
        started = time.monotonic()
        latest = service.last_json_object(journal)
        tail_elapsed = time.monotonic() - started
    if not latest or latest.get("event_id") != "latest":
        raise AssertionError(latest)
    if tail_elapsed >= 1.0:
        raise AssertionError(
            f"journal tail read scanned too much data: {tail_elapsed:.3f}s"
        )
    print("PASS: runtime status remains responsive during scheduler reconciliation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
