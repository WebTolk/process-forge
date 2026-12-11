"""Publish complete package payloads under the installed-subject writer lock."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from processforge_platforms.file_security import native_file_security

from ..common.ids import safe_id
from .package_publication import legacy_pending, publication_path, publication_state
from .temporary_disposal import atomic_staging
from .update_metadata import SubjectMetadataBackup, _read, _write


def _copy_security(source: Path, target: Path) -> None:
    security = native_file_security()
    descriptor = security.descriptor(source)
    if descriptor is not None and descriptor != security.descriptor(target):
        security.restore(target, descriptor)


def copy_payload(source: Path, target: Path, *, file_mode: bool) -> None:
    """Copy the preimage with POSIX mode bits and Windows security descriptors."""
    if file_mode:
        shutil.copy2(source, target)
    else:
        shutil.copytree(source, target, symlinks=True)
    if os.name == "nt":
        if not file_mode:
            for folder, directories, files in os.walk(source, topdown=False):
                for name in files + directories:
                    item = Path(folder) / name
                    if not item.is_symlink():
                        _copy_security(item, target / item.relative_to(source))
        _copy_security(source, target)


def _remove_workspace(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except PermissionError as error:
        if os.name == "nt" and getattr(error, "winerror", None) != 5:
            raise
        # Cleanup owns these displaced/incomplete trees. Never follow a link
        # while making a read-only preimage removable.
        for folder, _, files in os.walk(path, topdown=True):
            directory = Path(folder)
            directory.chmod(directory.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
            if sys.platform == "win32":
                for name in files:
                    member = directory / name
                    if (
                        not member.is_symlink()
                        and member.stat().st_file_attributes
                        & stat.FILE_ATTRIBUTE_READONLY
                    ):
                        member.chmod(stat.S_IWRITE)
        shutil.rmtree(path)


def _owned(path: Path) -> Path:
    if path.resolve() != path:
        raise ValueError("package_workspace_path_changed")
    return path


def recovery_actions(workplace: Path) -> Iterator[tuple[str, str]]:
    """Describe retained updates even when discovery and the update server are absent."""
    runtime = workplace / "runtime/update"
    _, pending = publication_state(workplace)
    if pending:
        yield (
            "FAIL",
            f"package_temporarily_unavailable: update rollback --candidate {pending}",
        )
    for path in sorted((runtime / "preparing").glob("*/workspace.yaml")):
        candidate = path.parent.name
        if candidate == pending or safe_id(candidate) != candidate:
            continue
        operation = _read(path).get("operation")
        backup = runtime / "backups" / candidate / "installed-subject.yaml"
        if backup.exists() and _read(backup).get("phase") == "backup_ready":
            operation = "rollback"
        if (
            path.parent / "backup/installed-subject.yaml"
        ).is_file() or operation == "rollback":
            yield (
                "WARN",
                f"package preparation incomplete: update rollback --candidate {candidate}",
            )
        elif operation == "apply":
            yield (
                "WARN",
                f"package preparation incomplete: retry update apply --candidate {candidate} --confirm",
            )


class PackageActivation:
    """One recoverable switch. Its caller serializes apply and rollback."""

    def __init__(
        self, workplace: Path, candidate: str, *, core_root: Path | None = None
    ) -> None:
        """Initialize the activation record for a validated candidate."""
        if not candidate or safe_id(candidate) != candidate:
            raise ValueError("package_rollback_candidate_id_invalid")
        self.workplace = workplace
        self.candidate = candidate
        self.core_root = core_root
        self.core_candidate = hashlib.sha256(
            f"{workplace.as_posix()}\n{candidate}".encode("utf-8")
        ).hexdigest()
        runtime = (workplace / "runtime/update").resolve()
        self.work = _owned(runtime / "preparing" / candidate)
        self.backup = _owned(runtime / "backups" / candidate)

    def admit(self, *, rollback: bool) -> None:
        """Check for interrupted publication affecting the selected workplace."""
        for root, candidate in self._publications():
            _, pending = publication_state(root)
            if pending and not (rollback and pending == candidate):
                raise ValueError(
                    f"package backup requires rollback before reapply: {pending}"
                )
        # A previous, already rolled-back history is parked only while installing
        # its fully built replacement. No active payload changes in this window.
        retired = _owned(self.work / "retired-backup")
        if not self.backup.exists() and retired.is_dir():
            retired.rename(self.backup)

    def _publications(self) -> Iterator[tuple[Path, str]]:
        yield self.workplace, self.candidate
        if self.core_root is not None and self.core_root != self.workplace:
            yield self.core_root, self.core_candidate

    def _record(self, pending: str) -> None:
        switching = pending == self.candidate
        publications = list(self._publications())
        # Fence the shared Core first and release it last. A crash between
        # writes cannot leave a switch available to another Workplace writer.
        if switching:
            publications.reverse()
        for root, candidate in publications:
            path = publication_path(root)
            remaining = pending if root == self.workplace else ""
            state = {
                "schema_version": 1,
                "generation": uuid.uuid4().hex,
                "pending": candidate if switching else remaining,
            }
            with atomic_staging(path) as staging:
                with staging.open("w", encoding="utf-8") as stream:
                    json.dump(state, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(staging, path)

    def _scratch_parent(self, destination: Path) -> Path:
        if self.core_root is None:
            return destination.parent
        return _owned(self.core_root / "runtime/update/official-pack-staging")

    def _scratch(self, destination: Path) -> Path | None:
        owner = _owned(self.work / "workspace.yaml")
        if not owner.exists():
            return None
        record = _read(owner)
        token = record.get("token")
        if (
            record.get("destination") != str(destination)
            or not isinstance(token, str)
            or not re.fullmatch("[0-9a-f]{32}", token)
        ):
            raise ValueError("package_workspace_identity_changed")
        scratch = _owned(self._scratch_parent(destination) / (".pf-package-" + token))
        if scratch.exists():
            identity = scratch.stat()
            if (identity.st_dev, identity.st_ino) != (
                record.get("device"),
                record.get("inode"),
            ):
                raise ValueError("package_workspace_identity_changed")
        return scratch

    def cleanup(self, destination: Path) -> None:
        """Dispose of the activation scratch owned by the selected destination."""
        scratch = self._scratch(destination)
        if scratch is not None and scratch.exists():
            _remove_workspace(scratch)
        if self.work.is_dir():
            _remove_workspace(self.work)

    def prepare(self, destination: Path, *, rollback: bool = False) -> Path:
        """Prepare the recorded package activation for the selected destination."""
        destination = _owned(destination)
        runtime = self.work.parent.parent
        if destination.is_relative_to(runtime) or runtime.is_relative_to(destination):
            raise ValueError("package_install_path_invalid")
        self.cleanup(destination)
        self.work.mkdir(mode=0o700, parents=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        scratch_parent = self._scratch_parent(destination)
        scratch_parent.mkdir(parents=True, exist_ok=True)
        if scratch_parent.stat().st_dev != destination.parent.stat().st_dev:
            raise ValueError("package_workspace_volume_mismatch")
        scratch = scratch_parent / (".pf-package-" + token)
        if scratch.exists() or scratch.is_symlink():
            raise ValueError("package_workspace_collision")
        scratch.mkdir()
        identity = scratch.stat()
        _write(
            self.work / "workspace.yaml",
            {
                "destination": str(destination),
                "token": token,
                "operation": "rollback" if rollback else "apply",
                "device": identity.st_dev,
                "inode": identity.st_ino,
            },
        )
        return scratch

    def prepare_update(
        self,
        destination: Path,
        candidate: dict[str, Any],
        artifact: Path,
        registry: Path,
        install_path_value: str,
        *,
        file_mode: bool,
        extract: Callable[[Path, Path], Any],
        verified_sha256: str,
        unpack_zip: bool = False,
    ) -> tuple[Path, SubjectMetadataBackup]:
        """Build the new generation and preimage before touching the installed path."""
        # Validate a retained history before deleting any earlier preparation.
        name = "installed-subject.yaml"
        if self.backup.exists():
            previous = SubjectMetadataBackup.load(
                registry, self.backup / name, candidate, destination
            )
            if previous.data["phase"] != "rolled_back":
                raise ValueError("package backup requires rollback before reapply")
        scratch = self.prepare(destination)
        fresh = self.work / "backup"
        metadata = SubjectMetadataBackup.capture(
            registry,
            fresh / name,
            candidate,
            destination,
            install_path_value,
            payload_kind="file" if file_mode else "tree",
            package_publication=True,
        )
        incoming = scratch / "next"
        source = scratch / "artifact"
        shutil.copy2(artifact, source)
        if verified_sha256:
            with source.open("rb") as stream:
                if (
                    hashlib.file_digest(stream, "sha256").hexdigest()
                    != verified_sha256.lower()
                ):
                    raise ValueError("sha256 mismatch")
        if file_mode:
            source.rename(incoming)
            if os.name == "nt" and destination.is_file():
                _copy_security(destination, incoming)
        else:
            incoming.mkdir()
            if os.name == "nt" and destination.is_dir():
                _copy_security(destination, incoming)
            if unpack_zip or artifact.suffix.lower() == ".zip":
                extract(source, incoming)
            else:
                source.rename(incoming / artifact.name)

        if metadata.data["payload_existed"]:
            copy_payload(
                destination,
                fresh / ("previous-file" if file_mode else "previous"),
                file_mode=file_mode,
            )
        metadata.phase("backup_ready")
        self.backup.parent.mkdir(parents=True, exist_ok=True)
        if self.backup.exists():
            # The old receipt belongs to a completed rollback. The current verified
            # stage binds recovery until this attempt writes its own receipt.
            receipt = (
                self.work.parent.parent
                / "applied"
                / self.candidate
                / "apply-record.yaml"
            )
            _owned(receipt).unlink(missing_ok=True)
            self.backup.rename(self.work / "retired-backup")
        fresh.rename(self.backup)
        metadata.path = self.backup / name
        return scratch, metadata

    def switch(self, destination: Path, scratch: Path, *, present: bool) -> None:
        """Fence readers before either rename, including a rollback to absence."""
        self._record(self.candidate)
        if destination.exists() and (
            destination.is_dir()
            or not present
            or (
                sys.platform == "win32"
                and destination.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            )
        ):
            destination.rename(scratch / "displaced")
        if present:
            os.replace(scratch / "next", destination)

    def finish(self, destination: Path) -> None:
        """Release readers only after registry, invalidations and receipt exist."""
        self.cleanup(destination)
        self._record(
            next((candidate for candidate, _ in legacy_pending(self.workplace)), "")
        )
