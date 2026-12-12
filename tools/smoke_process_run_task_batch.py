#!/usr/bin/env python3
"""Smoke test for ProcessForge Process Run / Task Batch MVP."""

from __future__ import annotations

import re
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
from pathlib import Path

import processforge as core
from processforge_subprocess import (
    CommandResult,
    diagnostic_text,
)
from processforge_subprocess import (
    run_command as run_processforge_command,
)

from processforge_core.work.worker_assignment import WorkerAssignmentService

_worker_assignment_service = WorkerAssignmentService()


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "processforge.py"
DEFAULT_TIMEOUT = 60
PRIVATE_PATH_PATTERN = re.compile(r"[A-Za-z]:[\\/]|/[Uu]sers/|/[Hh]ome/")


def run_cmd(
    command: list[str],
    cwd: Path = ROOT,
    timeout: int = DEFAULT_TIMEOUT,
    expect: int = 0,
) -> CommandResult:
    """Execute the supplied argument vector and capture diagnostics."""
    result = run_processforge_command(command, cwd=cwd, timeout=timeout)
    if result.timed_out:
        print("FAIL smoke_process_run_task_batch: timeout")
        print(diagnostic_text(result))
        raise AssertionError(f"timeout after {timeout}s: {' '.join(command)}")
    if result.returncode != expect:
        print("FAIL smoke_process_run_task_batch: unexpected command exit")
        print(f"Expected exit code: {expect}")
        print(diagnostic_text(result))
        raise AssertionError(
            f"expected exit {expect}, got {result.returncode}: {' '.join(command)}"
        )
    return result


def pf(*args: str, expect: int = 0) -> CommandResult:
    """Run the fixture's ProcessForge command and check the expected result."""
    return run_cmd([sys.executable, str(CLI), *args], expect=expect)


def assert_file(path: Path) -> None:
    """Require the expected task batch artifact to exist."""
    if not path.is_file():
        raise AssertionError(f"missing file: {path}")


def assert_contains(path: Path, needle: str) -> None:
    """Assert contains."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if needle not in text:
        raise AssertionError(f"{path} does not contain {needle!r}")


def assert_no_private_paths(paths: list[Path]) -> None:
    """Assert no private paths."""
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        if PRIVATE_PATH_PATTERN.search(text):
            raise AssertionError(f"private absolute path marker found in {path}")


def make_project(root: Path, name: str) -> Path:
    """Create the project used by the smoke scenario."""
    workplace = root / f"{name}-workplace"
    project = root / name
    project.mkdir(parents=True)
    (project / "README.md").write_text(f"# {name}\n", encoding="utf-8")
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
    return project


def event_types(project: Path) -> list[str]:
    """List the event types recorded for the fixture project."""
    from smoke_hook_sqlite_support import events

    return [str(row.get("event_type", "")) for row in events(project)]


def positive_workflow(root: Path) -> None:
    """Exercise the successful task batch workflow."""
    project = make_project(root, "positive")
    run_id = "release-prep"
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        run_id,
        "--title",
        "Release preparation",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    start = project / ".pf" / "START_AGENT_HERE.md"
    assert not start.exists(), "new project created START"
    preview = pf("agent-start-prompt", "--project-root", str(project))
    assert not start.exists(), "preview created START"
    assert "release-prep" not in preview.stdout and "pf.work.start" in preview.stdout
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        "task-001-fix",
        "--title",
        "First task",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-fix",
        "--kind",
        "work",
        "--summary",
        "Implemented first fix.",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-fix",
        "--kind",
        "debug",
        "--status",
        "failed",
        "--summary",
        "Initial debug failed.",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-fix",
        "--kind",
        "fix",
        "--summary",
        "Adjusted the fix.",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-fix",
        "--kind",
        "debug",
        "--status",
        "passed",
        "--summary",
        "Debug passed.",
        "--apply",
    )
    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        "task-001-fix",
        "--summary",
        "Fix complete.",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        "task-002-test",
        "--title",
        "Second task",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-002-test",
        "--kind",
        "work",
        "--summary",
        "Prepared test.",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-002-test",
        "--kind",
        "debug",
        "--status",
        "passed",
        "--summary",
        "Test passed.",
        "--apply",
    )
    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        "task-002-test",
        "--summary",
        "Test complete.",
        "--apply",
    )
    pf("run-summary", "--project-root", str(project), "--run", run_id, "--apply")
    pf("run-doctor", "--project-root", str(project), "--run", run_id)
    pf("task-doctor", "--project-root", str(project), "--task", "task-001-fix")
    pf("run-complete", "--project-root", str(project), "--run", run_id, "--apply")
    pf("run-doctor", "--project-root", str(project), "--run", run_id)
    status = pf("run-status", "--project-root", str(project), "--run", run_id).stdout
    if "STATUS: completed" not in status:
        raise AssertionError("run-status did not report completed")
    assert_file(project / ".pf" / "runs" / run_id / "summary.md")
    assert_file(project / ".pf" / "handoffs" / "runs" / f"{run_id}-handoff.md")
    assert_no_private_paths(
        [
            project / ".pf" / "runs" / run_id / "run.yaml",
            project / ".pf" / "assignments" / "task-001-fix.yaml",
            project / ".pf" / "assignments" / "task-002-test.yaml",
        ]
    )
    events = event_types(project)
    for expected in [
        "run.created",
        "task.created",
        "assignment.created",
        "iteration.added",
        "task.completed",
        "assignment.completed",
        "run.summary.created",
        "run.completed",
    ]:
        if expected not in events:
            raise AssertionError(f"missing event: {expected}")
    outbox = project / ".pf" / "runtime" / "hooks" / "outbox" / "wtaicc"
    if not any(
        "run.completed" in path.read_text(encoding="utf-8", errors="replace")
        for path in outbox.glob("*.json")
    ):
        raise AssertionError("run.completed was not written to hooks outbox")


def negative_workflow(root: Path) -> None:
    """Exercise validation failures in the task batch workflow."""
    project = make_project(root, "negative")
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        "missing-run",
        "--id",
        "task-001",
        "--title",
        "Missing run",
        "--process",
        "task-batch-execution",
        "--apply",
        expect=1,
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "missing-task",
        "--kind",
        "work",
        "--summary",
        "Missing task",
        "--apply",
        expect=1,
    )
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        "negative-run",
        "--title",
        "Negative run",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        "negative-run",
        "--id",
        "task-001-dup",
        "--title",
        "Duplicate",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        "negative-run",
        "--id",
        "task-001-dup",
        "--title",
        "Duplicate",
        "--process",
        "task-batch-execution",
        "--apply",
        expect=1,
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-dup",
        "--id",
        "iter-010",
        "--kind",
        "work",
        "--summary",
        "First iteration.",
        "--apply",
    )
    pf(
        "iteration-add",
        "--project-root",
        str(project),
        "--task",
        "task-001-dup",
        "--id",
        "iter-010",
        "--kind",
        "work",
        "--summary",
        "Duplicate iteration.",
        "--apply",
        expect=1,
    )
    pf(
        "run-complete",
        "--project-root",
        str(project),
        "--run",
        "negative-run",
        "--apply",
        expect=1,
    )
    task_path = project / ".pf" / "assignments" / "task-001-dup.yaml"
    text = task_path.read_text(encoding="utf-8")
    text = text.replace("status: open", "status: done")
    text = text.replace('summary: ""', 'summary: ""')
    task_path.write_text(text, encoding="utf-8")
    pf(
        "task-doctor",
        "--project-root",
        str(project),
        "--task",
        "task-001-dup",
        expect=1,
    )
    run_path = project / ".pf" / "runs" / "negative-run" / "run.yaml"
    private_probe = "C" + ":" + "\\\\Temp\\\\secret.txt"
    run_path.write_text(
        run_path.read_text(encoding="utf-8") + f"\nprivate_probe: {private_probe}\n",
        encoding="utf-8",
    )
    pf("run-doctor", "--project-root", str(project), "--run", "negative-run", expect=1)


def required_output_check_matrix(root: Path) -> None:
    """Exercise required output validation across the supported cases."""
    existing = root / "existing.md"
    existing.write_text("# Existing output\n", encoding="utf-8")
    cases = [
        ({"id": "report"}, {}, True, "FAIL", "required output has no path: report"),
        ({"id": "report"}, {}, False, "FAIL", "required output has no path: report"),
        (
            {"id": "report", "path": " "},
            {},
            True,
            "FAIL",
            "required output has no path: report",
        ),
        (
            {"id": "report", "path": None},
            {},
            True,
            "FAIL",
            "required output has no path: report",
        ),
        ("report", {}, True, "FAIL", "required output has no path: report"),
        (
            "id=report,required=true",
            {},
            True,
            "FAIL",
            "required output has no path: report",
        ),
        (
            {"id": "report"},
            {"report": "accepted"},
            True,
            "WARN",
            "required output without path waived: report (accepted)",
        ),
        (
            {"id": "report", "path": "existing.md"},
            {},
            True,
            "PASS",
            "required output exists: existing.md",
        ),
        (
            {"id": "report", "path": "missing.md"},
            {},
            True,
            "FAIL",
            "required output missing: missing.md",
        ),
        (
            {"id": "report", "path": "missing.md"},
            {},
            False,
            "WARN",
            "required output pending: missing.md",
        ),
        (
            {"id": "report", "path": "missing.md"},
            {"report": "accepted"},
            True,
            "WARN",
            "required output waived: report (accepted)",
        ),
        (
            {"id": "report", "required": False},
            {},
            True,
            "PASS",
            "required output optional: report",
        ),
        (
            {"id": "report", "path": "missing.md", "required": False},
            {},
            True,
            "PASS",
            "required output optional: report",
        ),
    ]
    for output, waivers, enforce_missing, level, message in cases:
        from processforge_core.work.outputs import WorkOutputPolicy

        checks = WorkOutputPolicy().checks(
            root, {"required_outputs": [output]}, waivers, enforce_missing
        )
        actual = [(item.level, item.message) for item in checks]
        if actual != [(level, message)]:
            raise AssertionError(f"unexpected checks for {output!r}: {actual!r}")

    for artifact, waivers, enforce_missing, level, message in [
        ("existing.md", {}, True, "PASS", "expected report exists: existing.md"),
        ("missing.md", {}, True, "FAIL", "expected report missing: missing.md"),
        ("missing.md", {}, False, "WARN", "expected report pending: missing.md"),
        (
            "missing.md",
            {"expected-report": "accepted"},
            True,
            "WARN",
            "expected report waived: missing.md (accepted)",
        ),
        (
            "missing.md",
            {"expected_report": "accepted"},
            True,
            "WARN",
            "expected report waived: missing.md (accepted)",
        ),
    ]:
        from processforge_core.work.outputs import WorkOutputPolicy

        checks = WorkOutputPolicy().checks(
            root, {"expected_report": {"artifact": artifact}}, waivers, enforce_missing
        )
        actual = [(item.level, item.message) for item in checks]
        if actual != [(level, message)]:
            raise AssertionError(f"unexpected expected_report checks: {actual!r}")


def missing_path_workflow(project: Path, run_id: str) -> None:
    """Exercise a task batch with an absent output path."""
    task_id = "missing-path-task"
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        task_id,
        "--title",
        "Missing output path",
        "--process",
        "task-batch-execution",
        "--required-output",
        "id=report,path=report.md,type=markdown,required=true",
        "--apply",
    )
    # task-create rejects missing paths; emulate an existing file-first assignment.
    task = _worker_assignment_service.load(project, task_id)
    task["required_outputs"][0].pop("path")
    core.save_task(project, task)
    task_path = project / ".pf" / "assignments" / f"{task_id}.yaml"
    run_path = project / ".pf" / "runs" / run_id / "run.yaml"
    task_before, run_before = task_path.read_bytes(), run_path.read_bytes()
    events_before = event_types(project)
    result = pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--summary",
        "Must reject missing path.",
        "--apply",
        expect=1,
    )
    output = result.stdout + result.stderr
    expected = "FAIL: task required outputs are not complete: required output has no path: report"
    if expected not in output or "Traceback" in output or "NameError" in output:
        raise AssertionError(f"expected controlled validation failure:\n{output}")
    if task_path.read_bytes() != task_before or run_path.read_bytes() != run_before:
        raise AssertionError("rejected completion mutated assignment or run")
    if event_types(project) != events_before:
        raise AssertionError("rejected completion emitted process events")

    result = pf(
        "task-doctor", "--project-root", str(project), "--task", task_id, expect=1
    )
    if (
        "FAIL: required output has no path: report" not in result.stdout
        or "Traceback" in result.stderr
    ):
        raise AssertionError(diagnostic_text(result))
    # run-doctor checks run/assignment consistency, not task output completeness.
    pf("run-doctor", "--project-root", str(project), "--run", run_id)

    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--summary",
        "Missing path explicitly waived.",
        "--waive-required-output",
        "report:accepted",
        "--apply",
    )
    task = _worker_assignment_service.load(project, task_id)
    if task["status"] != "done" or task["result"]["waivers"] != {"report": "accepted"}:
        raise AssertionError(f"waived result was not persisted: {task['result']!r}")
    run_task = next(
        item
        for item in core.load_run(project, run_id)["tasks"]
        if item["id"] == task_id
    )
    if run_task["status"] != "done":
        raise AssertionError("waived completion did not update the run task status")
    result = pf("task-doctor", "--project-root", str(project), "--task", task_id)
    if (
        "WARN: required output without path waived: report (accepted)"
        not in result.stdout
    ):
        raise AssertionError(diagnostic_text(result))
    pf("run-doctor", "--project-root", str(project), "--run", run_id)


def required_output_workflow(root: Path) -> None:
    """Verify that task completion requires the declared output."""
    project = make_project(root, "required-output")
    run_id = "required-output-run"
    report_rel = ".pf/artifacts/required-output-report.md"
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        run_id,
        "--title",
        "Required output run",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        "required-output-task",
        "--title",
        "Required output task",
        "--process",
        "task-batch-execution",
        "--required-output",
        f"id=report,path={report_rel},type=markdown,required=true",
        "--expected-report-artifact",
        report_rel,
        "--apply",
    )
    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        "required-output-task",
        "--summary",
        "Should fail without output.",
        "--apply",
        expect=1,
    )
    (project / report_rel).parent.mkdir(parents=True, exist_ok=True)
    (project / report_rel).write_text(
        "# Required Output Report\n\nPASS\n", encoding="utf-8"
    )
    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        "required-output-task",
        "--summary",
        "Required output present.",
        "--artifact",
        report_rel,
        "--apply",
    )
    pf("task-doctor", "--project-root", str(project), "--task", "required-output-task")
    missing_path_workflow(project, run_id)
    pf("run-complete", "--project-root", str(project), "--run", run_id, "--apply")
    pf("run-doctor", "--project-root", str(project), "--run", run_id)
    assert_file(project / ".pf" / "runs" / run_id / "summary.md")
    assert_file(project / ".pf" / "handoffs" / "runs" / f"{run_id}-handoff.md")
    if (project / ".pf" / "runs" / run_id / "artifacts").exists():
        raise AssertionError(
            "run-create created deprecated run-local artifacts directory"
        )
    if (project / ".pf" / "runs" / run_id / "reviews").exists():
        raise AssertionError(
            "run-create created deprecated run-local reviews directory"
        )


def concurrent_artifact_workflow(root: Path) -> None:
    """Check task artifact state after competing worker operations."""
    project = make_project(root, "artifact-consistency")
    run_id = "artifact-consistency-run"
    task_id = "artifact-consistency-task"
    pf(
        "run-create",
        "--project-root",
        str(project),
        "--id",
        run_id,
        "--title",
        "Artifact consistency",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-create",
        "--project-root",
        str(project),
        "--run",
        run_id,
        "--id",
        task_id,
        "--title",
        "Complete the run",
        "--process",
        "task-batch-execution",
        "--apply",
    )
    pf(
        "task-complete",
        "--project-root",
        str(project),
        "--task",
        task_id,
        "--summary",
        "Task complete.",
        "--apply",
    )

    commands = [
        [
            sys.executable,
            str(CLI),
            "run-summary",
            "--project-root",
            str(project),
            "--run",
            run_id,
            "--apply",
        ],
        [
            sys.executable,
            str(CLI),
            "run-complete",
            "--project-root",
            str(project),
            "--run",
            run_id,
            "--apply",
        ],
    ]
    processes = [
        # The child uses the fixture's fixed executable and task arguments.
        subprocess.Popen(  # nosec B603
            command,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for command in commands
    ]
    for command, process in zip(commands, processes):
        stdout, stderr = process.communicate(timeout=DEFAULT_TIMEOUT)
        if process.returncode != 0:
            raise AssertionError(
                f"concurrent command failed ({process.returncode}): {' '.join(command)}\nstdout:\n{stdout}\nstderr:\n{stderr}"
            )

    artifacts = [
        project / ".pf" / "runs" / run_id / "run.yaml",
        project / ".pf" / "runs" / run_id / "summary.md",
        project / ".pf" / "runs" / run_id / "task-index.md",
        project / ".pf" / "handoffs" / "runs" / f"{run_id}-handoff.md",
    ]
    for artifact in artifacts:
        assert_contains(artifact, "completed")
    pf("run-doctor", "--project-root", str(project), "--run", run_id)

    summary = project / ".pf" / "runs" / run_id / "summary.md"
    summary.write_text(
        summary.read_text(encoding="utf-8").replace(
            "- status: `completed`", "- status: `in_progress`"
        ),
        encoding="utf-8",
    )
    pf("run-doctor", "--project-root", str(project), "--run", run_id, expect=1)
    pf("run-summary", "--project-root", str(project), "--run", run_id, "--apply")
    pf("run-doctor", "--project-root", str(project), "--run", run_id)


def main() -> int:
    """Verify ProcessForge Process Run / Task Batch MVP."""
    with tempfile.TemporaryDirectory(prefix="pf-run-task-smoke-") as temp:
        root = Path(temp)
        required_output_check_matrix(root)
        positive_workflow(root)
        negative_workflow(root)
        required_output_workflow(root)
        concurrent_artifact_workflow(root)
    print("PASS: smoke_process_run_task_batch")
    return 0


if __name__ == "__main__":
    sys.exit(main())
