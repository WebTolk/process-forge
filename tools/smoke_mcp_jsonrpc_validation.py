#!/usr/bin/env python3
"""Verify native newline-framed MCP validation and notification silence."""

from __future__ import annotations

import json
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pf_runtime import mcp_server

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Check JSON-RPC validation and notification silence on the native wire."""
    requests: list[str] = []
    expected: list[tuple[object, int | None]] = []

    def case(value: object, code: int | None = None) -> None:
        requests.append(json.dumps(value))
        expected.append(
            (
                value.get("id")
                if isinstance(value, dict)
                and not isinstance(value.get("id"), (bool, list, dict))
                else None,
                code,
            )
        )

    requests.append("{bad-json")
    expected.append((None, -32700))
    invalid_requests: tuple[object, ...] = (
        [],
        None,
        1,
        {"jsonrpc": "1.0", "id": 2, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 3, "method": 4},
        {"jsonrpc": "2.0", "id": True, "method": "initialize"},
        {"jsonrpc": "2.0", "id": {}, "method": "initialize"},
    )
    for value in invalid_requests:
        case(value, -32600)
    invalid_params: tuple[object, ...] = ([], None, "bad", 2)
    for params in invalid_params:
        case(
            {
                "jsonrpc": "2.0",
                "id": "params",
                "method": "tools/call",
                "params": params,
            },
            -32602,
        )
    invalid_arguments: tuple[object, ...] = (
        [],
        None,
        "bad",
        {"limit": True},
        {"limit": 101},
        {"roles": ["invalid"]},
        {"unknown": 1},
    )
    for arguments in invalid_arguments:
        case(
            {
                "jsonrpc": "2.0",
                "id": "args",
                "method": "tools/call",
                "params": {"name": "pf.session_chat", "arguments": arguments},
            },
            -32602,
        )
    case(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "pf.work.start", "arguments": {}},
        },
        -32602,
    )
    invalid_evidence: tuple[list[object], ...] = ([3], [True], [None], [[]])
    for evidence in invalid_evidence:
        case(
            {
                "jsonrpc": "2.0",
                "id": "evidence",
                "method": "tools/call",
                "params": {
                    "name": "pf.work.transition",
                    "arguments": {"outcome": "completed", "evidence": evidence},
                },
            },
            -32602,
        )
    case({"jsonrpc": "2.0", "id": 5, "method": "no-such-method"}, -32601)
    case({"jsonrpc": "2.0", "id": None, "method": "initialize"})
    case(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "initialize",
            "params": {"capabilities": []},
        },
        -32602,
    )
    notifications: tuple[tuple[str, dict[str, Any]], ...] = (
        ("initialize", {}),
        ("tools/list", {}),
        ("no-such-method", {}),
        ("tools/call", {"name": "pf.session_chat", "arguments": {}}),
        ("tools/call", {"name": "pf.work.start", "arguments": []}),
    )
    for method, notification_params in notifications:
        requests.append(
            json.dumps(
                {"jsonrpc": "2.0", "method": method, "params": notification_params}
            )
        )
    case({"jsonrpc": "2.0", "id": "sentinel", "method": "tools/list"})
    with tempfile.TemporaryDirectory(prefix="pf-mcp-validation-") as raw:
        workplace = Path(raw)
        (workplace / "workplace.yaml").write_text(
            "schema_version: 1\nid: fixture-workplace\n", encoding="utf-8"
        )
        # Feed synthetic frames to the checked source MCP server over stdin.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                str(ROOT / "tools/pf_runtime/mcp_server.py"),
                "--workplace",
                str(workplace),
            ],
            input="\n".join(requests) + "\n",
            text=True,
            capture_output=True,
            timeout=30,
            cwd=ROOT,
        )
        assert result.returncode == 0, result.stderr
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        assert len(responses) == len(expected), (responses, expected)
        for response, (request_id, code) in zip(responses, expected):
            assert response["jsonrpc"] == "2.0" and response["id"] == request_id, (
                response
            )
            if code is None:
                assert "result" in response and "error" not in response, response
            else:
                assert response.get("error", {}).get("code") == code, response
        # Supplement the real wire proof with a dispatch counter: invalid
        # mutation arguments must not reach business logic, notifications do.
        calls: list[tuple[object, ...]] = []

        def record_dispatch(*args: object, **_kwargs: object) -> dict[str, Any]:
            calls.append(args)
            return {}

        original = mcp_server.tool_result
        try:
            mcp_server.tool_result = record_dispatch
            runtime = SimpleNamespace(core=SimpleNamespace())
            notification: dict[str, Any] = {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "pf.work.start",
                    "arguments": {"objective": "fixture"},
                },
            }
            assert mcp_server.respond(notification, workplace, "", runtime) is None
            assert len(calls) == 1
            notification["params"] = {
                "name": "pf.work.transition",
                "arguments": {"outcome": "completed", "evidence": [3]},
            }
            assert mcp_server.respond(notification, workplace, "", runtime) is None
            assert len(calls) == 1
            notification["params"]["arguments"]["evidence"] = [
                "attestation",
                {"kind": "artifact"},
            ]
            assert mcp_server.respond(notification, workplace, "", runtime) is None
            assert len(calls) == 2
            notification["params"] = {
                "name": "pf.work.start",
                "arguments": {"objective": False},
            }
            assert mcp_server.respond(notification, workplace, "", runtime) is None
            assert len(calls) == 2
        finally:
            mcp_server.tool_result = original
    print(
        "PASS: native MCP validates JSON-RPC and tool arguments; notifications stay silent"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
