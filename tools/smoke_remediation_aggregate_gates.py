#!/usr/bin/env python3
"""Regression smoke for aggregate authoring and release gate selection."""

from __future__ import annotations

import argparse
import contextlib
import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import processforge

from processforge_core.maintenance.release_commands import ReleaseCommand
from processforge_core.maintenance.release_plan import ReleaseCommandPlanBuilder
from processforge_core.project.report_read import ReportProjectionReader


def authoring_args(project_root: Path) -> argparse.Namespace:
    """Provide CLI arguments for the fixture's aggregate authoring audit."""
    return argparse.Namespace(project_root=str(project_root))


def release_args(root: Path, *, only: list[str]) -> argparse.Namespace:
    """Select named release checks and keep fixture cleanup under its owner."""
    return argparse.Namespace(
        root=str(root),
        timeout_scale=1.0,
        no_clean=True,
        clean_first=False,
        public=False,
        only=only,
        skip=[],
        list=False,
        fail_fast=False,
        trace_smokes=False,
    )


def test_authoring_aggregate_exit(root: Path) -> None:
    """Propagate a failed resource parity check to the summary and exit code."""
    project = root / "project"
    (project / ".pf").mkdir(parents=True)
    (project / ".pf" / "process-forge.yaml").write_text(
        "\n".join(
            ["schema_version: 1", "project:", "  id: aggregate-gate-fixture", ""]
        ),
        encoding="utf-8",
    )

    def resource_status(
        _self: ReportProjectionReader, _project: Path, kind: str, _resource: str
    ) -> tuple[str, str]:
        return ("FAIL" if kind == "template" else "PASS", "fixture-review.md")

    with (
        patch.object(processforge, "command_process_parity_check_all", return_value=0),
        patch.object(processforge, "command_template_parity_check", return_value=1),
        patch.object(
            processforge, "command_knowledge_package_parity_check", return_value=0
        ),
        patch.object(processforge, "command_platform_parity_check", return_value=0),
        patch.object(ReportProjectionReader, "resource_status", new=resource_status),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        code = processforge.command_authoring_parity_check_all(authoring_args(project))
    if code == 0:
        raise AssertionError(
            "authoring-parity-check-all returned zero for a resource FAIL"
        )
    summary = processforge.read_yaml_file(
        project / ".pf" / "artifacts" / "parity" / "summary.yaml"
    )
    if summary.get("result") != "FAIL":
        raise AssertionError(f"unexpected aggregate summary: {summary}")


def fake_result(
    command: ReleaseCommand, *, fail: bool = False
) -> processforge.ReleaseCommandResult:
    """Build a reproducible result for one selected release command."""
    return processforge.ReleaseCommandResult(
        label=command.label,
        status="FAIL" if fail else "PASS",
        code=1 if fail else 0,
        output="intentional failure" if fail else "",
        started_at="2026-07-30T00:00:00Z",
        finished_at="2026-07-30T00:00:01Z",
        elapsed_seconds=1.0,
        timeout_seconds=command.timeout,
        command=command.command,
        layer=command.layer,
        public_gate=command.public_gate,
    )


def test_public_gate_expansion(root: Path) -> None:
    """Run every command marked as a public gate in declared order."""
    commands = [
        ReleaseCommand("public-a", ["public-a"], 10, public_gate=True),
        ReleaseCommand(
            "internal", ["internal"], 10, layer="development", public_gate=False
        ),
        ReleaseCommand("public-b", ["public-b"], 10, public_gate=True),
    ]
    executed: list[str] = []

    def run(
        label: str,
        _command: list[str],
        _cwd: Path,
        timeout: int,
        allow_warn: bool = False,
        *,
        layer: str = "public",
        public_gate: bool = True,
    ) -> processforge.ReleaseCommandResult:
        command = next(item for item in commands if item.label == label)
        executed.append(label)
        return fake_result(command)

    with (
        patch.object(
            ReleaseCommandPlanBuilder,
            "release_test_commands",
            return_value=list(commands),
        ),
        patch.object(processforge, "run_release_command", new=run),
        patch.object(
            processforge,
            "public_release_checks",
            return_value=[processforge.check("PASS", "fixture public checks")],
        ),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        code = processforge.command_release_test(
            release_args(root, only=["public-gate"])
        )
    if code != 0:
        raise AssertionError(f"public-gate fixture returned {code}")
    if executed != ["public-a", "public-b"]:
        raise AssertionError(f"public-gate selected wrong commands: {executed}")


def test_public_gate_failure_and_empty_selection(root: Path) -> None:
    """Fail the release gate for a failed command or an empty public selection."""
    public = ReleaseCommand("public-fail", ["public-fail"], 10, public_gate=True)
    internal = ReleaseCommand(
        "internal", ["internal"], 10, layer="development", public_gate=False
    )
    with (
        patch.object(
            ReleaseCommandPlanBuilder, "release_test_commands", return_value=[public]
        ) as plan,
        patch.object(
            processforge,
            "run_release_command",
            return_value=fake_result(public, fail=True),
        ) as run,
        patch.object(
            processforge,
            "public_release_checks",
            return_value=[processforge.check("PASS", "fixture public checks")],
        ),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        code = processforge.command_release_test(
            release_args(root, only=["public-gate"])
        )
        if code == 0:
            raise AssertionError(
                "public-gate hid an intentional public command failure"
            )
        run.reset_mock()
        plan.return_value = [internal]
        code = processforge.command_release_test(
            release_args(root, only=["public-gate"])
        )
        if code == 0:
            raise AssertionError("public-gate accepted an empty command selection")
        run.assert_not_called()


def main() -> int:
    """Run the aggregate gate scenarios in an isolated temporary project."""
    with tempfile.TemporaryDirectory(prefix="pf-remediation-gates-") as raw:
        root = Path(raw)
        test_authoring_aggregate_exit(root)
        test_public_gate_expansion(root)
        test_public_gate_failure_and_empty_selection(root)
    print("PASS: remediation aggregate gates")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
