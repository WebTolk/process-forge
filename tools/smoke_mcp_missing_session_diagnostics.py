#!/usr/bin/env python3
"""Smoke test for actionable MCP missing-session diagnostics."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from pf_runtime import mcp_server
from pf_runtime.session_read import SessionReadError

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Check remediation for an MCP request without Ledger session binding."""
    payload = json.loads(
        mcp_server.safe_tool_error(SessionReadError("missing_session"))
    )
    if not isinstance(payload, dict):
        raise AssertionError(payload)
    error = payload.get("error")
    if not isinstance(error, dict) or error.get("code") != "missing_session":
        raise AssertionError(payload)
    remediation = error.get("remediation")
    if not isinstance(remediation, dict):
        raise AssertionError(payload)
    if remediation.get("kind") != "ledger_session_required":
        raise AssertionError(payload)
    if remediation.get("repair_actions") != []:
        raise AssertionError(payload)
    if remediation.get("operator_action") != "verify_host_session_integration":
        raise AssertionError(payload)
    checks = remediation.get("checks")
    if not isinstance(checks, list) or not any(
        "Garage mode" in str(item) for item in checks
    ):
        raise AssertionError(payload)
    if any("install_codex_hooks" in str(item) for item in checks):
        raise AssertionError(payload)
    schema = mcp_server.tool_schema("pf.project_initialization.repair")
    action = schema.get("properties", {}).get("repair_action", {})
    if "install_codex_hooks" not in action.get("enum", []):
        raise AssertionError(schema)
    print("PASS: MCP missing-session diagnostics are actionable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
