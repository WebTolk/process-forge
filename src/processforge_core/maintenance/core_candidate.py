"""Verify a channel's Core release and hand it to its sealed external installer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess  # nosec B404
import sys
import tempfile
import time
import zipfile
import zlib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pf_native_control import (
    MAX_MANIFEST,
    MAX_TOTAL,
    Build,
    NativeControlError,
    _freeze_update_archive,
    _unique_paths,
    parse_manifest,
    spawn_owned,
)

from .sites import UpdateSitePolicy
from .update import (
    CORE_MANIFEST_NAME,
    CoreUpdateError,
    installed_manifest,
    require_core_release_version,
    require_installed_version,
)
from .versions import UpdateVersionSelectionPolicy

# The normal bin/pf.py launcher re-execs Python without the isolation flags.
# Invoke its verified CLI entry with the target's tools as the sole script path.
_ISOLATED_CLI = (
    "import pathlib, runpy, sys; "
    "sys.argv = sys.argv[1:]; "
    "sys.path.insert(0, str(pathlib.Path(sys.argv[0]).parent)); "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)
_INSTALLER_HELP_TIMEOUT = 30.0
_INSTALLER_PLAN_TIMEOUT = 120.0
_INSTALLER_APPLY_TIMEOUT = 600.0
_PROCESS_EXIT_TIMEOUT = 5.0
_CHANNEL_RUNTIME_TIMEOUT = 10.0
# This published installer holds the same file-maintenance mutex during every
# write, but predates native writer delegation. Only its sealed bytes qualify.
_LEGACY_FILE_LOCK_ARCHIVE_SHA256 = (
    "464329c6ad2da66ccc6a73bba2321f9df5fbea99215154732d2037015589f29a"
)


def _update_python_command(
    args: list[str], env: dict[str, str] | None
) -> tuple[list[str], dict[str, str] | None]:
    executable = sys.executable
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # A Windows venv executable redirects to a second process. Start the
        # interpreter itself with the same venv selector so our handle owns it.
        base_executable = getattr(sys, "_base_executable", None)
        if not isinstance(base_executable, str) or not base_executable:
            raise OSError("cannot locate the interpreter behind the venv launcher")
        executable = base_executable
        env = dict(os.environ if env is None else env)
        env["__PYVENV_LAUNCHER__"] = sys.executable
    return [executable, *args], env


def run_update_python(
    args: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> int:
    """Wait for the launcher whose detached Runtime has its own lifecycle."""
    command, env = _update_python_command(args, env)
    # Keep the interpreter and its argument vector from the verified update path.
    process = subprocess.Popen(  # nosec B603
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
    )
    try:
        return process.wait(timeout=timeout)
    except BaseException as error:
        try:
            process.kill()
            process.wait(timeout=_PROCESS_EXIT_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as cleanup:
            if isinstance(error, subprocess.TimeoutExpired):
                raise CoreUpdateError(
                    "core_subprocess_exit_unconfirmed",
                    "cannot confirm that the Core update subprocess exited",
                ) from cleanup
            error.add_note("Core update subprocess exit could not be confirmed")
        raise


def _run_installer_python(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    stdout: int | None,
    receipt: Path | None,
    identity: dict[str, str] | None,
    single_process: bool = False,
) -> int:
    if os.name != "nt" and not sys.platform.startswith("linux"):
        raise CoreUpdateError(
            "core_installer_containment_unavailable",
            "cannot contain Core installer descendants",
        )
    command, environment = _update_python_command(args, env)
    deadline = time.monotonic() + timeout
    try:
        process = spawn_owned(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            receipt_path=receipt,
            identity=identity,
            independent=receipt is None,
            preserve_filesystem_permissions=True,
            single_process=single_process,
        )
    except OSError as error:
        if getattr(error, "code", None) != "execution_activity_unknown":
            raise
        raise CoreUpdateError(
            "core_installer_containment_unavailable",
            "cannot contain Core installer descendants",
        ) from error
    owner = getattr(process, "native_job")
    primary: BaseException | None = None
    try:
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            try:
                stop_deadline = time.monotonic() + _PROCESS_EXIT_TIMEOUT
                if owner.active() and not owner.stop(deadline=stop_deadline):
                    raise NativeControlError()
                process.wait(timeout=max(0, stop_deadline - time.monotonic()))
            finally:
                owner.close()
            if receipt is not None:
                receipt.unlink()
        except (OSError, subprocess.TimeoutExpired) as cleanup:
            message = "cannot confirm that the Core installer process tree exited"
            if primary is None or isinstance(primary, subprocess.TimeoutExpired):
                raise CoreUpdateError(
                    "core_subprocess_exit_unconfirmed", message
                ) from cleanup
            primary.add_note(message)


def _verified_archive(archive: Path, candidate: dict[str, Any]) -> tuple[bytes, Build]:
    if not UpdateSitePolicy.core_subject(candidate.get("subject")):
        raise CoreUpdateError(
            "core_subject_mismatch", "expected the ProcessForge Core subject"
        )

    expected_hash = candidate.get("sha256") or candidate.get("artifact_sha256")
    if not isinstance(expected_hash, str) or len(expected_hash) != 64:
        raise CoreUpdateError(
            "core_sha256_required", "Core release SHA-256 is required"
        )
    try:
        with archive.open("rb") as stream:
            raw = stream.read(MAX_TOTAL + MAX_MANIFEST + 1)
    except OSError as exc:
        raise CoreUpdateError(
            "archive_read_failed", "cannot read staged Core archive"
        ) from exc
    if len(raw) > MAX_TOTAL + MAX_MANIFEST:
        raise CoreUpdateError(
            "archive_invalid", "Core archive exceeds the release size limit"
        )
    if hashlib.sha256(raw).hexdigest() != expected_hash.lower():
        raise CoreUpdateError(
            "archive_checksum_mismatch", "Core release SHA-256 differs"
        )

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            entry = bundle.getinfo(CORE_MANIFEST_NAME)
            if entry.file_size > MAX_MANIFEST:
                raise CoreUpdateError(
                    "invalid_core_manifest", "Core manifest exceeds size limit"
                )
            manifest = parse_manifest(bundle.read(entry))
            if manifest["version"] != candidate.get("available_version"):
                raise CoreUpdateError(
                    "core_version_mismatch", "Core release version differs"
                )
            sizes = {row["relative_path"]: row["size"] for row in manifest["files"]}
            sizes[CORE_MANIFEST_NAME] = entry.file_size
            _unique_paths(list(sizes))
            members = bundle.infolist()
            if len(members) != len(sizes) or set(bundle.namelist()) != sizes.keys():
                raise CoreUpdateError(
                    "archive_invalid", "Core archive membership differs"
                )
            for member in members:
                if (
                    member.orig_filename != member.filename
                    or member.file_size != sizes[member.filename]
                    or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
                    or member.flag_bits & 1
                ):
                    raise CoreUpdateError(
                        "archive_invalid", "invalid Core archive member"
                    )
        # The native verifier checks the seal, checksum inventory and every payload.
        build = _freeze_update_archive(raw, {"new_manifest": manifest})
        if "tools/processforge.py" not in build.payload:
            raise CoreUpdateError("archive_invalid", "Core CLI is missing")
        require_core_release_version(build.payload.get("VERSION"), manifest["version"])
    except (
        KeyError,
        OSError,
        ValueError,
        EOFError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
    ) as exc:
        raise CoreUpdateError(
            "archive_invalid", "Core archive verification failed"
        ) from exc
    return raw, build


def verify_core_candidate(archive: Path, candidate: dict[str, Any]) -> None:
    """Verify the staged bytes without changing the installation or staging records."""
    _verified_archive(archive, candidate)


def _check_target_version(core_root: Path, expected_version: str) -> None:
    try:
        manifest = installed_manifest(core_root)
    except (OSError, UnicodeError) as exc:
        raise CoreUpdateError(
            "invalid_core_manifest", "cannot read the installed Core manifest"
        ) from exc
    require_installed_version(manifest, expected_version)


def _prepare_installer(directory: Path, raw: bytes, build: Build) -> None:
    installer = directory / "installer"
    installer.mkdir()
    (directory / "release.zip").write_bytes(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        for name, data in build.payload.items():
            path = installer / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(data)
            if os.name == "posix":
                mode = bundle.getinfo(name).external_attr >> 16
                path.chmod(0o700 if mode & 0o111 else 0o600)
    (installer / CORE_MANIFEST_NAME).write_bytes(build.manifest)


def _run_installer(
    directory: Path,
    core_root: Path,
    workplace: Path,
    expected_installed_version: str,
    *,
    dry_run: bool,
    manage_runtime: bool,
    receipt: Path | None,
    identity: dict[str, str] | None,
) -> int:
    installer = directory / "installer"
    pinned = directory / "release.zip"
    args = [
        "-I",
        "-B",
        "-c",
        _ISOLATED_CLI,
        str(installer / "tools" / "processforge.py"),
        "core-update",
        "plan" if dry_run else "apply",
    ]
    options = [
        "--core-root",
        str(core_root),
        "--workplace-root",
        str(workplace),
        "--archive",
        str(pinned),
    ]
    if not dry_run:
        options.append("--confirm")
        # Publish both locations before replacement, even if the parent is interrupted.
        print(f"CORE_INSTALLER: {installer}\nCORE_ARCHIVE: {pinned}", flush=True)
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE"}
    }
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONNOUSERSITE"] = "1"

    single_process = False

    def run(command: list[str], timeout: float, stdout: int | None = None) -> int:
        return _run_installer_python(
            command,
            cwd=installer,
            env=environment,
            timeout=timeout,
            stdout=stdout,
            receipt=receipt,
            identity=identity,
            single_process=single_process,
        )

    with tempfile.TemporaryFile() as output:
        try:
            status = run([*args, "--help"], _INSTALLER_HELP_TIMEOUT, output.fileno())
        except subprocess.TimeoutExpired as exc:
            raise CoreUpdateError(
                "core_installer_help_timeout", "Core installer help timed out"
            ) from exc
        if status != 0:
            return status
        output.seek(0)
        help_options = output.read().split()
    # Older sealed releases accept the physical preflight only. New writers
    # compare the same baseline again under their existing file-update lock.
    if b"--expected-installed-version" in help_options:
        options.extend(["--expected-installed-version", expected_installed_version])
    if not dry_run:
        if b"--require-managed-writer" in help_options:
            options.append("--require-managed-writer")
        elif (
            receipt is not None
            and identity is not None
            and identity["archive_sha256"] == _LEGACY_FILE_LOCK_ARCHIVE_SHA256
        ):
            # A previous CLI sees the old mutex only. Bind all legacy writes to
            # its holder, so its death cannot leave another writer behind.
            single_process = True
        else:
            raise CoreUpdateError(
                "core_installer_writer_unsupported",
                "target Core installer does not support managed writer exclusion",
            )
    _check_target_version(core_root, expected_installed_version)
    operation = "plan" if dry_run else "apply"
    try:
        command = [*args, *options]
        if dry_run:
            return run(command, _INSTALLER_PLAN_TIMEOUT)
        if not manage_runtime:
            return run(command, _INSTALLER_APPLY_TIMEOUT)

        from pf_cli.core_update_lifecycle import (
            require_update_plan,
            start_updated_runtime,
            stop_runtime_for_update,
        )

        from ..runtime.execution_admission import registry_file_lock

        runtime = SimpleNamespace(
            resolve_workplace_root=lambda _: workplace,
            registry_file_lock=registry_file_lock,
        )
        require_update_plan(
            core_root, pinned, expected_installed_version=expected_installed_version
        )
        stop_runtime_for_update(workplace, runtime, timeout=_CHANNEL_RUNTIME_TIMEOUT)
        with tempfile.TemporaryFile() as output:
            status = run(command, _INSTALLER_APPLY_TIMEOUT, output.fileno())
            output.seek(0)
            response = output.read().decode("utf-8", errors="replace")
        if status:
            print(response, end="")
            return status
        try:
            result = json.loads(response)
            if not isinstance(result, dict) or result.get("status") != "applied":
                raise ValueError
        except ValueError as exc:
            raise CoreUpdateError(
                "core_installer_result_invalid", "cannot read the applied Core result"
            ) from exc
        result, status = start_updated_runtime(
            result, core_root, workplace, runtime, timeout=_CHANNEL_RUNTIME_TIMEOUT
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return status
    except subprocess.TimeoutExpired as exc:
        message = f"Core installer {operation} timed out"
        if not dry_run:
            message += (
                "; inspect Core repair status using the saved installer and archive"
            )
        raise CoreUpdateError(f"core_installer_{operation}_timeout", message) from exc


def apply_core_candidate(
    archive: Path,
    candidate: dict[str, Any],
    core_root: Path,
    workplace: Path,
    *,
    dry_run: bool,
    manage_runtime: bool,
) -> int:
    """Run the target release's plan or apply against an explicitly selected Core."""
    raw, build = _verified_archive(archive, candidate)
    from .file_update import (
        file_maintenance,
        installer_writer_identity,
        require_update_target,
    )

    target = require_update_target(core_root)
    workplace = require_update_target(workplace)
    expected = candidate.get("installed_version") or candidate.get("current_version")
    if not isinstance(expected, str) or not expected:
        raise CoreUpdateError(
            "installed_version_missing", "Core candidate has no installed baseline"
        )
    if candidate.get("current_version") not in (None, "", expected):
        raise CoreUpdateError(
            "installed_version_mismatch", "Core candidate baselines disagree"
        )
    _check_target_version(target, expected)
    newer, _ = UpdateVersionSelectionPolicy().select(
        [{"version": candidate["available_version"]}], expected
    )
    if newer is None:
        raise CoreUpdateError(
            "core_update_not_newer",
            "channel candidate must be newer than installed Core",
        )
    parent = Path(tempfile.gettempdir()).resolve() if dry_run else workplace
    if parent.is_relative_to(target):
        raise CoreUpdateError(
            "plan_blocked", "external installer would overlap installed Core"
        )
    try:
        directory = Path(tempfile.mkdtemp(prefix="pf-core-release-", dir=parent))
        keep = False
        try:
            _prepare_installer(directory, raw, build)
            keep = not dry_run
            admission = (
                nullcontext(None)
                if dry_run
                else file_maintenance(target, installer_launch=True)
            )
            with admission as writer:
                receipt = writer.receipt if writer else None
                identity = (
                    installer_writer_identity(target, hashlib.sha256(raw).hexdigest())
                    if receipt
                    else None
                )
                status = _run_installer(
                    directory,
                    target,
                    workplace,
                    expected,
                    dry_run=dry_run,
                    manage_runtime=manage_runtime,
                    receipt=receipt,
                    identity=identity,
                )
            keep = keep and status != 0
            return status
        finally:
            if not keep:
                try:
                    shutil.rmtree(directory)
                except OSError:
                    # A completed update keeps its result if staging cleanup fails.
                    print(
                        f"WARNING: Core installer cleanup incomplete: {directory}",
                        file=sys.stderr,
                    )
    except OSError as exc:
        raise CoreUpdateError(
            "core_installer_failed", "cannot prepare or run Core installer"
        ) from exc
