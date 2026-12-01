"""Verify a channel's Core release and hand it to its sealed external installer."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

from pf_native_control import (
    MAX_MANIFEST,
    MAX_TOTAL,
    Build,
    _freeze_update_archive,
    _unique_paths,
    parse_manifest,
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


def run_update_python(
    args: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> int:
    """Wait for the exact Python process without connecting pipes to descendants."""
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
    process = subprocess.Popen(
        [executable, *args],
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
        if manage_runtime:
            options.append("--manage-runtime")
        # Publish both locations before replacement, even if the parent is interrupted.
        print(f"CORE_INSTALLER: {installer}\nCORE_ARCHIVE: {pinned}", flush=True)
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE"}
    }
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONNOUSERSITE"] = "1"
    with tempfile.TemporaryFile() as output:
        try:
            status = run_update_python(
                [*args, "--help"],
                cwd=installer,
                env=environment,
                stdout=output.fileno(),
                timeout=_INSTALLER_HELP_TIMEOUT,
            )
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
    _check_target_version(core_root, expected_installed_version)
    operation = "plan" if dry_run else "apply"
    try:
        return run_update_python(
            [*args, *options],
            cwd=installer,
            env=environment,
            timeout=_INSTALLER_PLAN_TIMEOUT if dry_run else _INSTALLER_APPLY_TIMEOUT,
        )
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
    from .file_update import require_update_target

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
            status = _run_installer(
                directory,
                target,
                workplace,
                expected,
                dry_run=dry_run,
                manage_runtime=manage_runtime,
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
