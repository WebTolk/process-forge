#!/usr/bin/env python3
"""Focused file-based smoke for the raw ingress kernel."""

from __future__ import annotations

import json
import multiprocessing
import socket
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pf_runtime.raw_ingress_kernel import (
    NativeAgentEvent,
    PathContainmentError,
    RawIngressError,
    RawIngressKernel,
    contained_path,
    recover_stale_lock,
)

FIXED_TIME = datetime(2026, 8, 15, 12, tzinfo=timezone.utc)


def submit(root: str, number: int) -> None:
    """Submit a native event to the raw ingress kernel."""
    kernel = RawIngressKernel(root)
    receipt = kernel.ingest(
        NativeAgentEvent(
            "codex",
            "codex-hooks",
            "PostToolUse",
            {"number": number},
            native_event_id=f"event-{number}",
        ),
        FIXED_TIME,
    )
    if not receipt.accepted or receipt.deduplicated:
        raise AssertionError(receipt)


def check() -> None:
    """Check the fixture result against the expected contract."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        kernel = RawIngressKernel(root, max_payload_bytes=128)
        event = NativeAgentEvent(
            "codex",
            "codex-hooks",
            "PostToolUse",
            {"text": "hello"},
            native_event_id="stable-1",
            native_id_scope="session",
            source_session_id="session-1",
        )
        first = kernel.ingest(event, FIXED_TIME)
        duplicate = kernel.ingest(event, FIXED_TIME)
        assert first.accepted and not first.deduplicated
        assert duplicate.accepted and duplicate.deduplicated
        assert duplicate.raw_location == first.raw_location

        conflict = kernel.ingest(
            NativeAgentEvent(
                "codex",
                "codex-hooks",
                "PostToolUse",
                {"text": "changed"},
                native_event_id="stable-1",
                native_id_scope="session",
                source_session_id="session-1",
            ),
            FIXED_TIME,
        )
        assert (
            not conflict.accepted
            and conflict.diagnostics["code"] == "native_id_payload_conflict"
        )
        with kernel.storage.connection(kernel.database) as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 1
            )
        recovered = kernel.ingest(event, FIXED_TIME)
        assert recovered.accepted and recovered.deduplicated

        try:
            # Non-string keys exercise rejection at the raw ingress boundary.
            invalid_event = NativeAgentEvent(
                "x",
                "a",
                "t",
                {1: "bad"},  # type: ignore[dict-item]
            )
            kernel.ingest(invalid_event, FIXED_TIME)
        except RawIngressError:
            pass
        else:
            raise AssertionError("non-string JSON key was accepted")
        try:
            kernel.ingest(
                NativeAgentEvent("x", "a", "t", {"data": "x" * 256}), FIXED_TIME
            )
        except RawIngressError:
            pass
        else:
            raise AssertionError("oversized payload was accepted")
        try:
            contained_path(root, "..", "escape")
        except PathContainmentError:
            pass
        else:
            raise AssertionError("path traversal was accepted")

        stale = root / "runtime" / "agent-events" / "indexes" / ".manual.lock"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text(
            json.dumps(
                {
                    "pid": 999999,
                    "host": socket.gethostname(),
                    "created_at": time.time() - 600,
                }
            ),
            encoding="utf-8",
        )
        assert recover_stale_lock(stale, stale_seconds=1)

        processes = [
            multiprocessing.Process(target=submit, args=(str(root), number))
            for number in range(6)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(30)
            assert process.exitcode == 0, process.exitcode
        count = kernel.storage.count(kernel.database)
        assert count == 7, count


if __name__ == "__main__":
    check()
    print("PASS: central event ingress raw kernel smoke")
