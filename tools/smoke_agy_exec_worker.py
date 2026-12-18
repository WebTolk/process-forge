#!/usr/bin/env python3
"""Smoke test for agy-exec driver launch with a fake Antigravity CLI."""

from __future__ import annotations

import json
import os
import stat
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

from context_lock_smoke_helpers import (
    refresh,
    require_ok,
    run_pf,
    write_context_fixture,
    write_yaml,
)
from smoke_sql_project import initialize_sql_project

MODEL = "gemini-4-neon-high"
WORKER = Path(__file__).with_name("agy_exec_worker.py")


def write_fake_agy(bin_dir: Path) -> Path:
    """Write a cross-platform fake `agy` CLI speaking stream-json NDJSON."""
    fake = bin_dir / "fake_agy.py"
    fake.write_text(
        """
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

argv = sys.argv[1:]
if argv == ["models"]:
    print("Fetching available models...")
    print("gemini-4-neon-high\\tGemini 4 Neon (High)")
    raise SystemExit(0)

if "--input-format" not in argv or "stream-json" not in argv:
    raise SystemExit("missing stream-json input/output flags in agy arguments")

Path(__file__).with_name("invocation.json").write_text(
    json.dumps({"argv": argv}), encoding="utf-8"
)
raw_stdin = sys.stdin.buffer.read().decode("utf-8")
lines = [ln for ln in raw_stdin.splitlines() if ln.strip()]
req = json.loads(lines[0])
if req.get("event") != "user" or not isinstance(req.get("message"), dict):
    raise SystemExit("expected NDJSON user event on stdin")

print(
    json.dumps({"event": "init", "conversation_id": "conv-smoke-1", "init": {"argv": argv}}),
    flush=True,
)
payload = {
    "argv": argv,
    "stdin": req["message"]["content"],
    "workspace_access_file": os.environ.get("PF_WORKSPACE_ACCESS_FILE", ""),
    "agent_model": os.environ.get("PF_AGENT_MODEL", ""),
    "agent_reasoning_effort": os.environ.get("PF_AGENT_REASONING_EFFORT", ""),
    "agy_reasoning_effort": os.environ.get("PF_AGY_REASONING_EFFORT", ""),
}
print(
    json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-smoke-1",
                "status": "SUCCESS",
                "response": json.dumps(payload, indent=2, ensure_ascii=False) + "\\n",
                "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
            },
        },
        ensure_ascii=False,
    ),
    flush=True,
)
""".lstrip(),
        encoding="utf-8",
    )
    cmd = bin_dir / "agy.cmd"
    cmd.write_text(
        f'@echo off\n"{sys.executable}" -B "%~dp0fake_agy.py" %*\n', encoding="utf-8"
    )
    shell = bin_dir / "agy"
    shell.write_text(
        f'#!/usr/bin/env sh\n"{sys.executable}" -B "$(dirname "$0")/fake_agy.py" "$@"\n',
        encoding="utf-8",
    )
    shell.chmod(shell.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return cmd if os.name == "nt" else shell


def optional_text(path: Path) -> str:
    """Read a fixture output when present, or record that it was absent."""
    return (
        path.read_text(encoding="utf-8", errors="replace")
        if path.is_file()
        else "<not created>"
    )


def main() -> int:
    """Verify agy-exec driver launch with a fake Antigravity CLI."""
    with tempfile.TemporaryDirectory(prefix="pf-agy-exec-worker-") as temp:
        root = Path(temp)
        workplace = root / "workplace"
        require_ok(run_pf("workplace-init", "--workplace", str(workplace), "--apply"))
        project = root / "project"
        initialize_sql_project(project, workplace)
        write_context_fixture(project)
        shared_docs = workplace / "docs" / "joomla-core" / "5.4.5"
        shared_docs.mkdir(parents=True)
        (shared_docs / "README.md").write_text("# Shared docs\n", encoding="utf-8")
        write_yaml(
            workplace / "workplace.yaml",
            """
schema_version: 1
id: agy-exec-worker
registries:
  knowledge_roots: registries/knowledge-roots.yaml
""",
        )
        write_yaml(
            workplace / "registries" / "knowledge-roots.yaml",
            """
schema_version: 1
knowledge_roots:
  - id: shared-docs
    path: docs
    status: available
""",
        )
        write_yaml(
            project / ".pf" / "process-forge.local.yaml",
            f"""
schema_version: 1
workplace:
  manifest: "{(workplace / 'workplace.yaml').as_posix()}"
local:
  project_root: "{project.as_posix()}"
""",
        )
        package = project / ".pf" / "packages" / "docs-joomla" / "package.yaml"
        old_ref = "\n".join(
            [
                "path_ref:",
                "      package: docs-joomla",
                "      relative_path: joomla-core/5.4.5",
            ]
        )
        new_ref = "\n".join(
            [
                "path_ref:",
                "      registry: knowledge_roots",
                "      id: shared-docs",
                "      relative_path: joomla-core/5.4.5",
            ]
        )
        package.write_text(
            package.read_text(encoding="utf-8").replace(old_ref, new_ref),
            encoding="utf-8",
        )
        refresh(project)
        require_ok(
            run_pf(
                "run-create",
                "--project-root",
                str(project),
                "--id",
                "agy-run",
                "--title",
                "Antigravity fixture",
                "--process",
                "task-batch-execution",
                "--apply",
            )
        )
        require_ok(
            run_pf(
                "task-create",
                "--project-root",
                str(project),
                "--run",
                "agy-run",
                "--id",
                "agy-task",
                "--title",
                "Antigravity task",
                "--process",
                "task-batch-execution",
                "--apply",
            )
        )
        write_yaml(
            project / ".pf" / "assignments" / "agy-task.yaml",
            f"""
schema_version: 1
id: agy-task
title: Antigravity task
run_id: agy-run
process: task-batch-execution
status: open
objective: "Execute agy-exec with workspace access and verify UTF-8 payload: Проверка кириллицы в Antigravity."
allowed_files:
  - .pf/artifacts/agy-exec-report.json
workspace_access:
  knowledge_resources:
    - joomla-core
agent_model: {MODEL}
agent_reasoning_effort: high
required_capabilities: []
required_outputs:
  - id: report
    path: .pf/artifacts/agy-exec-report.json
    type: json
    required: true
expected_report:
  artifact: .pf/artifacts/agy-exec-report.json
""",
        )
        fake_bin = root / "fake-bin"
        fake_bin.mkdir()
        fake_executable = write_fake_agy(fake_bin)
        env_path = os.environ.get("PATH")
        previous_executable = os.environ.get("PF_AGY_EXECUTABLE")
        os.environ["PATH"] = str(fake_bin) + os.pathsep + (env_path or "")
        os.environ["PF_AGY_EXECUTABLE"] = str(fake_executable)
        try:
            worker = (
                "--project-root",
                str(project),
                "--task",
                "agy-task",
                "--driver",
                "agy-exec",
            )
            require_ok(
                run_pf(
                    "worker-run",
                    "prepare",
                    *worker,
                    "--model",
                    MODEL,
                    "--reasoning-effort",
                    "high",
                )
            )
            result = run_pf(
                "worker-run",
                "start",
                *worker,
                "--model",
                MODEL,
                "--reasoning-effort",
                "high",
            )
            if result.returncode != 0:
                run_dir = project / ".pf" / "runtime" / "agent-runs" / "agy-run" / "agy-task"
                raise AssertionError(
                    "\n".join(
                        [
                            result.stdout,
                            "STDOUT",
                            optional_text(run_dir / "stdout.log"),
                            "STDERR",
                            optional_text(run_dir / "stderr.log"),
                        ]
                    )
                )
        finally:
            if env_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = env_path
            if previous_executable is None:
                os.environ.pop("PF_AGY_EXECUTABLE", None)
            else:
                os.environ["PF_AGY_EXECUTABLE"] = previous_executable

        report_path = project / ".pf" / "artifacts" / "agy-exec-report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        argv = report["argv"]
        if "--add-dir" in argv:
            raise AssertionError(
                "prepared references must not become whole external directory grants"
            )
        if '"kind": "pf.prepared-input"' not in report["stdin"]:
            raise AssertionError("agy-exec did not deliver the prepared execution input")
        if (
            "immutable prepared input" not in report["stdin"]
            or "## Workspace Access File" in report["stdin"]
        ):
            raise AssertionError(
                "agy-exec must use immutable input, without a mutable sidecar instruction"
            )
        if "Проверка кириллицы в Antigravity" not in report["stdin"]:
            raise AssertionError(
                "agy-exec did not provide a UTF-8-decodable non-ASCII prompt payload"
            )
        if "Your final response is captured verbatim" not in report["stdin"]:
            raise AssertionError(
                "agy-exec prompt does not explain the output artifact delivery contract"
            )
        if "do not attempt to write the report file yourself" not in report["stdin"]:
            raise AssertionError(
                "agy-exec prompt does not distinguish read-only report delivery"
            )
        if not report.get("workspace_access_file"):
            raise AssertionError(
                "fake agy process did not receive PF_WORKSPACE_ACCESS_FILE"
            )
        if report.get("agent_model") != MODEL:
            raise AssertionError("fake agy process did not receive PF_AGENT_MODEL")
        if report.get("agent_reasoning_effort") != "high":
            raise AssertionError(
                "fake agy process did not receive PF_AGENT_REASONING_EFFORT"
            )
        if report.get("agy_reasoning_effort") != "high":
            raise AssertionError(
                "fake agy process did not receive PF_AGY_REASONING_EFFORT"
            )
        if "--effort" not in argv or "high" not in argv:
            raise AssertionError(
                "agy-exec did not pass selected high reasoning effort via --effort"
            )
        if "--sandbox" not in argv or "--disable-slash-commands" not in argv:
            raise AssertionError(
                "agy-exec did not pass --sandbox and --disable-slash-commands"
            )

        run_dir = project / ".pf" / "runtime" / "agent-runs" / "agy-run" / "agy-task"
        state = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        attempt_dir = run_dir / "attempts" / str(state["attempt"])
        exit_contract_file = attempt_dir / "exit.json"
        if not exit_contract_file.is_file():
            raise AssertionError("agy-exec did not publish exit.json")
        exit_contract = json.loads(exit_contract_file.read_text(encoding="utf-8"))
        if exit_contract.get("exit_code") != 0 or exit_contract.get("status") != "completed":
            raise AssertionError(f"unexpected exit contract content: {exit_contract}")

        heartbeat_file = attempt_dir / "heartbeat.json"
        if not heartbeat_file.is_file():
            raise AssertionError("agy-exec did not produce heartbeat.json")
        heartbeat = json.loads(heartbeat_file.read_text(encoding="utf-8"))
        if heartbeat.get("status") != "completed":
            raise AssertionError(
                f"heartbeat did not transition to completed: {heartbeat}"
            )

        usage_dirs = list(run_dir.glob("usage-attempt-*"))
        if not usage_dirs:
            raise AssertionError("agy-exec did not create usage-attempt directory")
        if not (usage_dirs[0] / "agy.jsonl").is_file():
            raise AssertionError("agy-exec did not persist agy.jsonl receipt")
        timing = json.loads((usage_dirs[0] / "timing.json").read_text(encoding="utf-8"))
        if timing.get("usage", {}).get("total_tokens") != 30:
            raise AssertionError(f"unexpected timing usage metadata: {timing}")

        direct_exit = root / "direct-worker-exit.json"
        direct_output = root / "direct-worker-output.json"
        direct_heartbeat = root / "direct-worker-heartbeat.json"
        direct_env = os.environ.copy()
        for name in (
            "PF_PREPARED_INPUT_FILE",
            "PF_PREPARED_INPUT_SHA256",
            "PF_RUN_ID",
            "PF_TASK_ID",
            "PF_WORKER_RUN_ID",
            "PF_WORKER_TASK_ID",
            "PF_WORKER_ATTEMPT",
            "PF_AGENT_RUN_DIR",
        ):
            direct_env.pop(name, None)
        direct_env["PATH"] = str(fake_bin) + os.pathsep + direct_env.get("PATH", "")
        direct_env["PF_AGY_EXECUTABLE"] = str(fake_executable)
        direct_env.update(
            {
                "PF_AGENT_MODEL": MODEL,
                "PF_AGY_REASONING_EFFORT": "high",
                "PF_AGY_SANDBOX": "read-only",
                "PF_PROJECT_ROOT": str(project),
                "PF_AGENT_EXIT_PATH": str(direct_exit),
            }
        )
        direct = subprocess.run(  # nosec B603
            [
                sys.executable,
                str(WORKER),
                "--worker-prompt",
                str(
                    project / ".pf" / "runs" / "agy-run" / "worker-prompts" / "agy-task.md"
                ),
                "--capsule",
                str(
                    project
                    / ".pf"
                    / "contexts"
                    / "assignment-capsules"
                    / "agy-task.capsule.yaml"
                ),
                "--workspace-access",
                str(run_dir / "workspace-access.json"),
                "--output",
                str(direct_output),
                "--heartbeat",
                str(direct_heartbeat),
            ],
            env=direct_env,
            check=False,
        )
        if direct.returncode != 0:
            raise AssertionError("direct agy-exec worker did not complete")
        exit_payload = json.loads(direct_exit.read_text(encoding="utf-8"))
        if exit_payload != {"schema_version": 1, "exit_code": 0, "status": "completed"}:
            raise AssertionError(
                "agy-exec worker did not publish its durable exit contract"
            )

        write_yaml(
            project / ".pf" / "assignments" / "agy-task-no-model.yaml",
            """
schema_version: 1
id: agy-task-no-model
title: Antigravity task without model
run_id: agy-run
process: task-batch-execution
status: open
objective: Confirm agy-exec does not choose a model.
allowed_files:
  - .pf/artifacts/**
agent_reasoning_effort: medium
required_capabilities: []
required_outputs:
  - id: report
    path: .pf/artifacts/agy-exec-no-model-report.json
    type: json
    required: true
expected_report:
  artifact: .pf/artifacts/agy-exec-no-model-report.json
""",
        )
        os.environ["PF_AGY_EXECUTABLE"] = str(fake_executable)
        try:
            no_model = run_pf(
                "worker-run",
                "start",
                "--project-root",
                str(project),
                "--task",
                "agy-task-no-model",
                "--driver",
                "agy-exec",
            )
        finally:
            if previous_executable is None:
                os.environ.pop("PF_AGY_EXECUTABLE", None)
            else:
                os.environ["PF_AGY_EXECUTABLE"] = previous_executable
        if no_model.returncode == 0:
            raise AssertionError(
                "agy-exec accepted a shell-agent run without an orchestrator-selected model"
            )
        no_model_report = project / ".pf" / "artifacts" / "agy-exec-no-model-report.json"
        if no_model_report.exists():
            raise AssertionError(
                "agy-exec missing-model failure still produced a worker report"
            )

    print("PASS: agy exec worker smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
