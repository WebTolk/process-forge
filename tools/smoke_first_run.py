#!/usr/bin/env python3
"""Smoke test for the ProcessForge first-run UX."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from processforge_subprocess import (
    CommandResult,
    diagnostic_text,
)
from processforge_subprocess import (
    run_command as run_processforge_command,
)

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "processforge.py"
DEFAULT_TIMEOUT = 60


def run_subprocess(
    command: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> CommandResult:
    """Run the fixture command with the configured output capture."""
    result = run_processforge_command(command, cwd=cwd, env=env, timeout=timeout)
    if result.timed_out:
        print("TIMEOUT: smoke_first_run command exceeded timeout")
        print(diagnostic_text(result))
        raise AssertionError(f"timeout after {timeout}s: {' '.join(command)}")
    return result


def run_command(
    *args: str,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    expect_success: bool = True,
) -> CommandResult:
    """Run a fixture command and report a failing exit status."""
    command = [sys.executable, str(CLI), *args]
    result = run_subprocess(command, cwd=cwd, env=env)
    if expect_success and result.returncode != 0:
        raise AssertionError(
            "command failed: " + " ".join(args) + "\n" + diagnostic_text(result)
        )
    if not expect_success and result.returncode == 0:
        raise AssertionError(
            "command unexpectedly succeeded: "
            + " ".join(args)
            + "\n"
            + diagnostic_text(result)
        )
    return result


def run_python(
    script: Path,
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    expect_success: bool = True,
) -> CommandResult:
    """Invoke the selected Python interpreter with fixture arguments."""
    command = [sys.executable, str(script), *args]
    result = run_subprocess(command, cwd=cwd, env=env)
    if expect_success and result.returncode != 0:
        raise AssertionError(
            f"python launcher failed: {script}\n{diagnostic_text(result)}"
        )
    if not expect_success and result.returncode == 0:
        raise AssertionError(
            f"python launcher unexpectedly succeeded: {script}\n{diagnostic_text(result)}"
        )
    return result


def assert_file(path: Path) -> None:
    """Require the expected first-run file to exist."""
    if not path.is_file():
        raise AssertionError(f"missing file: {path}")


def assert_no_public_absolute_paths(project: Path) -> None:
    """Assert no public absolute paths."""
    for path in [
        project / ".pf" / "process-forge.yaml",
        project / "AGENTS.md",
        project / ".pf" / "contexts" / "project-context.snapshot.yaml",
    ]:
        text = path.read_text(encoding="utf-8", errors="replace")
        if ":\\\\" in text:
            raise AssertionError(
                f"public file contains Windows absolute path marker: {path}"
            )


def main() -> int:
    """Verify the ProcessForge first-run UX."""
    with tempfile.TemporaryDirectory(prefix="processforge-first-run-") as temp:
        root = Path(temp)
        workplace = root / "pf-workplace"
        project = root / "my-project"
        project.mkdir()
        (project / "README.md").write_text("# Smoke Project\n", encoding="utf-8")

        run_command("workplace-init", "--workplace", str(workplace), "--apply")
        for rel_path in [
            "workplace.yaml",
            "terms.yaml",
            "registries/package-roots.yaml",
            "registries/knowledge-roots.yaml",
            "registries/tools.yaml",
            "registries/mcp.yaml",
            "runtime/pf-runtime-host/registry.sqlite3",
        ]:
            assert_file(workplace / rel_path)
        run_command("doctor-workplace", "--root", str(workplace))

        run_command(
            "project-onboard",
            "--project-root",
            str(project),
            "--workplace",
            str(workplace),
            "--type",
            "generic-software-project",
            "--apply",
        )
        for rel_path in [
            "AGENTS.md",
            ".pf/AGENTS.md",
            ".pf/agent-entry.json",
            ".pf/process-forge.yaml",
            ".pf/process-forge.local.yaml",
            ".pf/hooks.yaml",
            ".pf/assignments/first-assignment.yaml",
            ".pf/runtime/bin/pf.py",
            ".pf/contexts/project-context.snapshot.yaml",
            ".pf/artifacts/project-onboarding-report.md",
            ".pf/reviews/project-onboarding-review.md",
            ".pf/handoffs/project-ready-handoff.md",
            ".pf/data/pf.sqlite3",
        ]:
            assert_file(project / rel_path)
        assert_no_public_absolute_paths(project)
        start = project / ".pf" / "START_AGENT_HERE.md"
        assert not start.exists(), "new onboarding created retired START"
        if (project / ".codex" / "hooks.json").exists():
            raise AssertionError("generic first run unexpectedly installed Codex hooks")

        prompt = run_command(
            "agent-start-prompt", "--project-root", str(project)
        ).stdout
        if "Start Agent Here" not in prompt:
            raise AssertionError("agent-start-prompt did not print the start prompt")
        if "python tools/processforge.py" in prompt:
            raise AssertionError(
                "agent-start-prompt printed broken linked-project command"
            )
        assert not start.exists(), "preview created START"
        for marker in [
            "pf.context",
            "pf.search",
            "pf.resolve",
            "pf.work.start",
            "## Infrastructure Boundary",
        ]:
            assert marker in prompt, (
                f"startup preview is missing Garage-first marker: {marker}"
            )
        preferred_path = prompt.split("## Infrastructure Boundary", 1)[0]
        assert not any(
            word in preferred_path
            for word in ("doctor-project", "session-start", "install")
        ), "preview mixes operator infrastructure into the Garage path"

        run_python(
            project / ".pf" / "runtime" / "bin" / "pf.py",
            "doctor-project",
            "--project-root",
            ".",
            cwd=project,
        )
        outside_cwd = root / "outside-cwd"
        outside_cwd.mkdir()
        run_python(
            project / ".pf" / "runtime" / "bin" / "pf.py",
            "doctor-project",
            "--project-root",
            str(project),
            cwd=outside_cwd,
        )

        run_command("project-context-refresh", "--project-root", str(project))
        run_command("doctor-project", "--project-root", str(project))
        run_command(
            "hooks-dispatch",
            "--project-root",
            str(project),
            "--event-type",
            "project.onboarding.completed",
            "--outbox",
        )

        from smoke_hook_sqlite_support import events as sqlite_events

        events = json.dumps(sqlite_events(project), ensure_ascii=False)
        for marker in [
            "project.onboarding.started",
            "project.flow_root.created",
            "project.snapshot.refreshed",
            "launcher.project_runtime.created",
            "project.doctor.passed",
            "assignment.created",
            "project.onboarding.completed",
        ]:
            if marker not in events:
                raise AssertionError(f"missing project event: {marker}")

        assert "agent.start_prompt.generated" not in events, (
            "onboarding emitted a false START generation event"
        )
        assert not start.exists(), "doctor/context refresh created START"

        outbox = project / ".pf" / "runtime" / "hooks" / "outbox" / "wtaicc"
        if not any(outbox.glob("*.json")):
            raise AssertionError(
                "hooks-dispatch did not write first-run outbox payload"
            )

        local_config = project / ".pf" / "process-forge.local.yaml"
        original_local = local_config.read_text(encoding="utf-8", errors="replace")
        broken_local = (
            "\n".join(
                "  distribution_override: ./missing-processforge-distribution"
                if line.strip().startswith("distribution_override:")
                else line
                for line in original_local.splitlines()
            )
            + "\n"
        )
        local_config.write_text(broken_local, encoding="utf-8")
        env = dict(os.environ)
        env.pop("PROCESSFORGE_HOME", None)
        failed = run_python(
            project / ".pf" / "runtime" / "bin" / "pf.py",
            "doctor-project",
            "--project-root",
            ".",
            cwd=project,
            env=env,
            expect_success=False,
        )
        failed_output = failed.stdout + failed.stderr
        if (
            "FAIL: ProcessForge CLI not found" not in failed_output
            and "FAIL: ProcessForge distribution not found" not in failed_output
        ):
            raise AssertionError("broken launcher did not produce a clear FAIL message")
        local_config.write_text(original_local, encoding="utf-8")

    print("PASS: first-run smoke test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
