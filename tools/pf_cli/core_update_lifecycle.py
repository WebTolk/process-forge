"""Compose existing Runtime stop, Core file update and target Runtime start."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import subprocess  # nosec B404
import tempfile
from pathlib import Path
from typing import Any

from processforge_core.common.properties import DistributionMetadataReader
from processforge_core.maintenance.core_candidate import run_update_python
from processforge_core.maintenance.update import (
    CoreUpdateError,
    apply_update,
    build_plan,
    read_archive_manifest,
    resume_file_update,
    validate_archive_payload,
)

_RUNTIME_LAUNCH_GRACE = 5.0


def managed_core_update(
    args: argparse.Namespace, core: Any, *, resume: bool = False
) -> tuple[dict[str, Any], int]:
    """Run only the explicitly selected lifecycle; never migrate project data."""
    if getattr(args, "require_managed_writer", False):
        raise CoreUpdateError(
            "plan_blocked",
            "the channel controller manages Runtime before launching its file writer",
        )
    if not args.confirm:
        raise CoreUpdateError(
            "confirm_required", "Runtime management requires --confirm"
        )
    if not args.workplace_root:
        raise CoreUpdateError(
            "workplace_required", "Runtime management requires --workplace-root"
        )
    if not args.archive:
        raise CoreUpdateError(
            "archive_required", "Runtime management requires --archive"
        )
    timeout = float(args.runtime_timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise CoreUpdateError(
            "invalid_timeout", "Runtime timeout must be finite and positive"
        )

    from processforge_core.maintenance.file_update import (
        file_update_candidate,
        require_update_target,
    )

    target = Path(args.core_root).expanduser().absolute()
    archive = Path(args.archive).expanduser().absolute()
    workplace = Path(args.workplace_root).expanduser().absolute()
    if not file_update_candidate(target):
        raise CoreUpdateError(
            "plan_blocked", "Runtime management requires an external verified updater"
        )
    target = require_update_target(target)
    # Preflight before contacting the service. The file updater revalidates its
    # frozen input and takes the existing singleton mutex after the guarded stop.
    expected_version = getattr(args, "expected_installed_version", None)
    if resume:
        manifest = read_archive_manifest(archive)
        validate_archive_payload(archive, manifest)
    else:
        require_update_plan(
            target,
            archive,
            expected_installed_version=expected_version,
        )
    stop_runtime_for_update(workplace, core, timeout=timeout)

    try:
        if resume:
            result = resume_file_update(
                target, archive, confirm=True, workplace_root=workplace
            )
        else:
            result = apply_update(
                target,
                archive,
                confirm=True,
                workplace_root=workplace,
                force_local_modifications=bool(args.force_local_modifications),
                expected_installed_version=expected_version,
            )
    except CoreUpdateError as error:
        raise CoreUpdateError(
            error.code,
            error.message
            + "; automatic Runtime restart was not attempted; inspect Core repair status",
        ) from None

    return start_updated_runtime(result, target, workplace, core, timeout=timeout)


def require_update_plan(
    target: Path, archive: Path, *, expected_installed_version: str | None
) -> None:
    """Require a valid Core update plan and report its blockers."""
    plan = build_plan(
        target, archive, expected_installed_version=expected_installed_version
    )
    if plan["status"] == "blocked":
        raise CoreUpdateError(
            "plan_blocked",
            "Core update preflight blockers: "
            + json.dumps(plan.get("blockers", []), sort_keys=True),
        )


def stop_runtime_for_update(workplace: Path, core: Any, *, timeout: float) -> None:
    """Stop the owned Runtime before a confirmed Core update."""
    from pf_runtime import service

    stop_args = argparse.Namespace(
        command="server", workplace=str(workplace), force=False, timeout=timeout
    )
    try:
        # This is a single CLI invocation, not a shared server stdout capture.
        with contextlib.redirect_stdout(io.StringIO()):
            stopped = service.command_stop(stop_args, core)
        if stopped:
            raise CoreUpdateError(
                "runtime_stop_failed", "Runtime stop did not complete"
            )
    except SystemExit as error:
        raise CoreUpdateError("runtime_stop_failed", str(error)) from None


def start_updated_runtime(
    result: dict[str, Any], target: Path, workplace: Path, core: Any, *, timeout: float
) -> tuple[dict[str, Any], int]:
    """Start the updated Runtime through the supported entry point."""
    from pf_runtime import service

    # The target CLI starts the replacement service outside installer containment.
    lifecycle: dict[str, Any] = {"stop": "stopped", "start": "failed"}
    result["runtime_lifecycle"] = lifecycle
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            status = run_update_python(
                [
                    "-B",
                    str(target / "tools/processforge.py"),
                    "runtime",
                    "start",
                    "--workplace",
                    str(workplace),
                    "--timeout",
                    str(timeout),
                    "--json",
                ],
                cwd=target,
                stdout=output.fileno(),
                stderr=errors.fileno(),
                timeout=timeout + _RUNTIME_LAUNCH_GRACE,
            )
            output.seek(0)
            stdout = output.read().decode("utf-8", errors="replace")
            errors.seek(0)
            stderr = errors.read().decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        lifecycle["start"] = "timed_out"
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    except CoreUpdateError as error:
        lifecycle["diagnostic"] = error.code
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    except OSError as error:
        lifecycle["diagnostic"] = str(error)
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    if status:
        lifecycle["exit_code"] = status
        lifecycle["diagnostic"] = (stdout + stderr).strip()
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    try:
        response = json.loads(stdout)
    except ValueError:
        response = {}
    if not isinstance(response, dict) or response.get("status") not in {
        "started",
        "already_running",
    }:
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    observed = service.inspect_lifecycle(workplace, core)
    identity_report = observed["state"].get("core_identity")
    identity = (
        identity_report.get("loaded") if isinstance(identity_report, dict) else None
    )
    installed = DistributionMetadataReader(target).read()
    if (
        observed["kind"] != "ready"
        or not isinstance(identity, dict)
        or installed.build_id == "unknown"
        or identity.get("build_id") != installed.build_id
        or observed["state"].get("pid") != response.get("pid")
    ):
        lifecycle["start"] = "identity_unverified"
        lifecycle["required_action"] = "inspect_runtime_status_and_start"
        return result, 2
    lifecycle["start"] = response
    lifecycle["instance_id"] = observed["state"].get("instance_id")
    return result, 0
