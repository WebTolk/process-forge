#!/usr/bin/env python3
"""Smoke test the bounded, Codex-compatible ProcessForge MCP contract."""

from __future__ import annotations

import json
import os
import runpy
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml
from smoke_sql_project import publish_fixture

ROOT = Path(__file__).resolve().parents[1]
validate_instance = runpy.run_path(
    str(ROOT / "tools/validate-process-forge-schemas.py")
)["validate_instance"]


def main() -> int:
    """Verify that the bounded, Codex-compatible ProcessForge MCP contract."""
    scratch = Path(
        os.environ.get("PF_TEST_SCRATCH_ROOT", tempfile.gettempdir())
    ).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="pf-mcp-codex-contract-", dir=scratch
    ) as raw:
        root = Path(raw).resolve()
        environment = dict(
            os.environ,
            LOCALAPPDATA=str(root / "device"),
            XDG_CONFIG_HOME=str(root / "device"),
        )
        distribution = publish_fixture(root / "distribution")

        def run_pf(*arguments: str) -> subprocess.CompletedProcess[str]:
            # The repository CLI receives a fixture-built argument vector.
            return subprocess.run(  # nosec B603
                [sys.executable, str(distribution / "bin/pf.py"), *arguments],
                cwd=distribution,
                env=environment,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=120,
                check=False,
            )

        project = root / "project"
        workplace = root / "workplace"
        init = run_pf(
            "workplace-init",
            "--workplace",
            str(workplace),
            "--profile",
            "software-development",
            "--apply",
        )
        if init.returncode != 0:
            raise AssertionError(init.stdout + init.stderr)
        init = run_pf(
            "project-init",
            "--project-root",
            str(project),
            "--workplace",
            str(workplace),
            "--type",
            "generic",
            "--process",
            "software-feature-development",
            "--apply",
        )
        if init.returncode != 0:
            raise AssertionError(init.stdout + init.stderr)
        if not (project / ".pf/data/execution-storage.json").is_file():
            raise AssertionError(
                "fresh MCP fixture has no SQL execution storage\n"
                + init.stdout
                + init.stderr
            )
        refreshed = run_pf("project-context-refresh", "--project-root", str(project))
        if refreshed.returncode != 0:
            raise AssertionError(refreshed.stdout + refreshed.stderr)
        before_assignments = set((project / ".pf/assignments").glob("*.yaml"))
        mode = {
            "kind": "assurance",
            "code_changes_allowed": False,
            "artifact_changes_allowed": True,
            "requires_review": True,
        }
        starts: list[dict[str, Any]] = []
        for index, representation in enumerate(
            ["assurance", mode, {**mode, "requires_review": "false"}]
        ):
            starts.append(
                {
                    "jsonrpc": "2.0",
                    "id": index + 4,
                    "method": "tools/call",
                    "params": {
                        "name": "pf.work.start",
                        "arguments": {
                            "project_root": str(project),
                            "objective": f"MCP assurance representation {index}",
                            "scope_intent": {
                                "schema_version": 1,
                                "assignment": {
                                    "execution_mode": representation,
                                    "allowed_files": [
                                        f".pf/artifacts/mcp-mode-{index}/**"
                                    ],
                                    "allowed_read_files": ["**"],
                                    "allowed_actions": ["read", "write_artifact"],
                                    "forbidden_actions": ["write_product"],
                                },
                            },
                        },
                    },
                }
            )
        request = (
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "pf.context",
                                "arguments": {"project_root": str(project)},
                            },
                        }
                    ),
                ]
                + [json.dumps(request) for request in starts]
            )
            + "\n"
        )
        # The local MCP server receives the fixture workplace and request data.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                str(ROOT / "tools/pf_runtime/mcp_server.py"),
                "--workplace",
                str(workplace),
            ],
            input=request,
            text=True,
            capture_output=True,
            cwd=project,
            env=environment,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        responses = [
            json.loads(line) for line in result.stdout.splitlines() if line.strip()
        ]
        tools = {item["name"]: item for item in responses[1]["result"]["tools"]}
        if tools["pf.context"]["annotations"]["readOnlyHint"] is not True:
            raise AssertionError(tools["pf.context"])
        if tools["pf.work.start"]["annotations"]["readOnlyHint"] is not False:
            raise AssertionError(tools["pf.work.start"])
        work_start_schema = tools["pf.work.start"]["inputSchema"]
        scope_schema = work_start_schema.get("properties", {}).get("scope_intent", {})
        assignment_schema = scope_schema.get("properties", {}).get("assignment", {})
        if (
            scope_schema.get("additionalProperties") is not False
            or assignment_schema.get("additionalProperties") is not False
        ):
            raise AssertionError(scope_schema)
        if "allowed_files" not in assignment_schema.get(
            "properties", {}
        ) or "required_outputs" not in assignment_schema.get("properties", {}):
            raise AssertionError(scope_schema)
        for start_request in starts[:2]:
            declaration = start_request["params"]["arguments"]["scope_intent"]
            errors = validate_instance(declaration, scope_schema, scope_schema, "$")
            if errors:
                raise AssertionError(errors)
        invalid = starts[2]["params"]["arguments"]["scope_intent"]
        if not validate_instance(invalid, scope_schema, scope_schema, "$"):
            raise AssertionError("MCP schema accepted a non-boolean mode flag")
        saved_schema = json.loads(
            (ROOT / "schemas/assignment.schema.json").read_text(encoding="utf-8")
        )
        for response in responses[3:5]:
            started = json.loads(response["result"]["content"][0]["text"])
            if started.get("action") != "created_new":
                raise AssertionError(started)
            state = started["work_state"]
            if (
                state["context"]["validation"]["status"] != "valid"
                or state["execution_readiness"]["status"] != "ready"
            ):
                raise AssertionError(state)
            if "write_product" in state["execution_readiness"]["allowed_actions"]:
                raise AssertionError(state)
            assignment_path = (
                project / ".pf/assignments" / (started["assignment_id"] + ".yaml")
            )
            saved = yaml.safe_load(assignment_path.read_text(encoding="utf-8"))
            errors = validate_instance(saved, saved_schema, saved_schema, "$")
            if errors or saved["execution_mode"] != mode:
                raise AssertionError((errors, saved["execution_mode"]))
        if responses[5].get("error") != {"code": -32602, "message": "invalid params"}:
            raise AssertionError(responses[5])
        if (
            len(set((project / ".pf/assignments").glob("*.yaml")) - before_assignments)
            != 2
        ):
            raise AssertionError("Malformed mode published an Assignment")
        payload_text = responses[2]["result"]["content"][0]["text"]
        payload = json.loads(payload_text)
        if payload.get("kind") != "pf.context" or payload.get("context", {}).get(
            "status"
        ) not in {"fresh", "fresh_with_updates"}:
            raise AssertionError(payload)
        if not isinstance(
            payload.get("resources", {}).get("authorized_knowledge_ids"), list
        ):
            raise AssertionError(payload.get("resources"))
        if "objective" in payload_text or len(payload_text.encode("utf-8")) > 16384:
            raise AssertionError("pf.context is not a bounded bootstrap projection")
    print(
        "PASS: bounded MCP contract, canonical string/object mode parity and malformed no-publication"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
