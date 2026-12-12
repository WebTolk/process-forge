"""Manifest-owned archive updates under operator or updater responsibility.

A cooperating updater mutex and a durable recovery journal protect the selected
files. The caller stops PF and its writers before applying or resuming an update.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import stat
import sys
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from .contracts import MaintenanceError
from .fresh_project import RECEIPT as PROJECT_INITIALIZATION_RECEIPT
from .journal_scan import _check_links
from .project_event_owner import INERT_LEGACY_PROJECT_TEMPLATE
from .release_sources import ReleaseSourcePolicy
from .update import (
    CORE_CLI_ENTRIES,
    CORE_MANIFEST_NAME,
    CoreUpdateError,
    _build_plan,
    apply_workplace_migration,
    manifest_file_map,
    preflight_archive_version,
    require_core_release_version,
)

_LEGACY_PROJECT_MANIFEST = ".pf/process-forge.yaml"
_LEGACY_BINDING_REFUSAL = (
    "cannot prove .pf/process-forge.yaml is disjoint from project binding"
)
_INERT_TEMPLATE_PIN = {
    "size": len(INERT_LEGACY_PROJECT_TEMPLATE),
    "sha256": hashlib.sha256(INERT_LEGACY_PROJECT_TEMPLATE).hexdigest(),
}
# The public v1.2.0 Core archive owned this file-only configuration.
_RELEASED_CORE_TEMPLATE_PIN = {
    "size": 5133,
    "sha256": "57b456d34fa1e08c2e6142a4aa9870f01f8896e893e62891e2b9680472664b86",
}
_PROJECT_STATE_MARKERS = (
    PROJECT_INITIALIZATION_RECEIPT,
    "data/storage-identities.json",
    "contexts/project-context.snapshot.yaml",
    "runtime/events/events.ndjson",
    "runtime/events/events.sqlite3",
    "runtime/events/events.sqlite3-wal",
    "runtime/events/events.sqlite3-shm",
    "runtime/events/events.sqlite3-journal",
)


def _marker_exists(path: Path) -> bool:
    _check_links(path, "storage_path_unsafe")
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _has_project_records(flow: Path) -> bool:
    for directory, suffixes in (
        (flow / "assignments", (".yaml", ".yml")),
        (flow / "contexts/assignment-capsules", (".capsule.yaml",)),
    ):
        if _marker_exists(directory) and any(
            child.name.casefold().endswith(suffixes) for child in directory.iterdir()
        ):
            return True
    runs = flow / "runs"
    if _marker_exists(runs):
        for child in runs.iterdir():
            _check_links(child, "storage_path_unsafe")
            if stat.S_ISDIR(child.lstat().st_mode) and _marker_exists(
                child / "run.yaml"
            ):
                return True
    return False


def _owns_released_core_template(manifest: dict[str, Any]) -> bool:
    row = manifest_file_map(manifest).get(_LEGACY_PROJECT_MANIFEST, {})
    return all(
        row.get(key) == value for key, value in _RELEASED_CORE_TEMPLATE_PIN.items()
    )


def _require_disjoint_legacy_project_manifest(
    root: Path,
    live: dict[str, Any] | None,
    saved: dict[str, Any] | None,
    release_owned: bool,
) -> None:
    """Qualify the observed and sealed preimages at the exact update target."""
    allowed: tuple[dict[str, Any] | None, ...] = (None, _INERT_TEMPLATE_PIN)
    if release_owned:
        allowed += (_RELEASED_CORE_TEMPLATE_PIN,)
    if live not in allowed or saved not in allowed:
        raise CoreUpdateError("plan_blocked", _LEGACY_BINDING_REFUSAL)
    flow = root / ".pf"
    try:
        bound = _marker_exists(flow / "process-forge.local.yaml")
        released = _RELEASED_CORE_TEMPLATE_PIN in (live, saved)
        if not bound and released:
            bound = any(
                _marker_exists(flow / marker) for marker in _PROJECT_STATE_MARKERS
            ) or _has_project_records(flow)
    except (MaintenanceError, OSError) as error:
        raise CoreUpdateError("plan_blocked", _LEGACY_BINDING_REFUSAL) from error
    if bound:
        raise CoreUpdateError("plan_blocked", _LEGACY_BINDING_REFUSAL)


def _target_root(core_root: Path) -> Path:
    """Read the actual root; an inaccessible path is never absence."""
    root = core_root.absolute()
    try:
        for node in (root, *root.parents):
            info = node.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise CoreUpdateError(
                    "plan_blocked", "file update root contains a link"
                )
        root = root.resolve(strict=True)
        try:
            runtime = (root / "runtime").lstat()
        except FileNotFoundError:
            pass
        else:
            if (
                not stat.S_ISDIR(runtime.st_mode)
                or getattr(runtime, "st_file_attributes", 0) & 0x400
            ):
                raise CoreUpdateError(
                    "plan_blocked", "file update runtime is not a directory"
                )
    except OSError as error:
        raise CoreUpdateError(
            "plan_blocked", "file update root cannot be inspected"
        ) from error
    return root


def require_update_target(core_root: Path) -> Path:
    """Validate the physical target; old enrollment markers grant no authority."""
    return _target_root(core_root)


def file_update_candidate(core_root: Path) -> bool:
    """Select a separate verified installer for the manifest-owned target."""
    from pf_native_control import current_entry

    entry = current_entry()
    if (
        entry is None
        or entry.control is not None
        or entry.publication is None
        or entry.image is None
    ):
        return False
    root = _target_root(core_root)
    if root == entry.root or root in entry.root.parents or entry.root in root.parents:
        raise CoreUpdateError("plan_blocked", "installer and target roots overlap")
    return (root / CORE_MANIFEST_NAME).is_file()


class _Failure(Exception):
    """Carry errors through generator scopes without frozen exception mutation."""

    def __init__(self, code: str, message: str) -> None:
        self.code, self.message = code, message
        super().__init__(message)


def installer_writer_identity(root: Path, archive_sha256: str) -> dict[str, str]:
    """Read the native identity of the current Core update writer."""
    from pf_native_control import native_job_session

    return {
        "kind": "core-file-maintenance",
        "root": str(root),
        "archive_sha256": archive_sha256,
        "host": socket.gethostname(),
        "platform": sys.platform,
        "session": native_job_session(),
    }


_WRITER_RECEIPT = "runtime/core-update/.file-maintenance.writer.json"
_WRITER_UNKNOWN = "core_subprocess_exit_unconfirmed"


def _writer_receipt(root: Path) -> dict[str, Any] | None:
    from pf_native_control import HEX, _pairs, _read_regular

    try:
        raw = _read_regular(root, _WRITER_RECEIPT, 16 * 1024)
        facts = json.loads(raw, object_pairs_hook=_pairs)
        fields = {"schema_version", "pid", "birth_id", "job_name", "identity"}
        if (
            not isinstance(facts, dict)
            or facts.keys() != fields
            or type(facts["schema_version"]) is not int
            or facts["schema_version"] != 1
            or type(facts["pid"]) is not int
            or not 1 <= facts["pid"] <= 0xFFFFFFFF
        ):
            raise ValueError
        identity = facts["identity"]
        digest = identity.get("archive_sha256") if isinstance(identity, dict) else None
        if (
            not isinstance(digest, str)
            or not HEX.fullmatch(digest)
            or identity != installer_writer_identity(root, digest)
        ):
            raise ValueError
        return facts
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        raise _Failure(
            _WRITER_UNKNOWN, "cannot verify the Core installer writer receipt"
        ) from error


def _maintenance_lock_file(root: Path, name: str) -> Path:
    from pf_native_control import _update_target

    path = _update_target(root, f"runtime/core-update/{name}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _Failure("plan_blocked", "file maintenance lock is not regular")
    return path


def _retire_writer_receipt(root: Path, receipt: Path) -> None:
    from pf_native_control import reopen_job

    facts = _writer_receipt(root)
    if facts is None:
        return
    try:
        owner = reopen_job(
            facts,
            pid=facts["pid"],
            identity=facts["identity"],
            allow_previous_linux_boot=True,
        )
        if owner is not None:
            try:
                active = owner.active()
            finally:
                owner.close()
            if active != 0:
                raise _Failure(
                    "plan_blocked",
                    "the previous Core installer still owns file maintenance",
                )
        receipt.unlink()
    except OSError as error:
        raise _Failure(
            _WRITER_UNKNOWN, "cannot confirm Core installer tree cessation"
        ) from error


class _FileMaintenanceLease(NamedTuple):
    """Report the receipt path and the native ownership verified for this writer."""

    receipt: Path
    delegated: bool


@contextmanager
def file_maintenance(
    root: Path,
    *,
    installer_launch: bool = False,
    archive_sha256: str = "",
    require_managed_writer: bool = False,
) -> Iterator[_FileMaintenanceLease]:
    """Serialize file writers and preserve a launched installer's native lease."""
    from pf_native_control import _update_target, is_current_native_owner

    from ..runtime.execution_admission import (
        _open_registry_guard,
        _registry_lock_try_os_lock,
        registry_file_lock,
    )

    try:
        receipt = _update_target(root, _WRITER_RECEIPT)
        lock = _update_target(root, "runtime/core-update/file-maintenance")
        for name in (".file-maintenance.lock", ".file-maintenance.lock.guard"):
            _maintenance_lock_file(root, name)
        facts = _writer_receipt(root) if not installer_launch else None
        try:
            delegated = (
                facts is not None
                and facts["identity"] == installer_writer_identity(root, archive_sha256)
                and is_current_native_owner(facts)
            )
        except OSError as error:
            raise _Failure(
                _WRITER_UNKNOWN, "cannot verify the Core installer writer"
            ) from error
        if require_managed_writer and not delegated:
            raise _Failure(
                "plan_blocked", "Core installer has no confirmed writer lease"
            )
        with ExitStack() as scope:
            if not delegated:
                # The controller retains this OS guard through native teardown.
                # The pre-launch receipt remains authoritative after a crash.
                admission = _maintenance_lock_file(root, ".file-maintenance.admission")
                admission.parent.mkdir(parents=True, exist_ok=True)
                fd = scope.enter_context(_open_registry_guard(admission))
                if not _registry_lock_try_os_lock(fd):
                    raise _Failure(
                        "plan_blocked", "file maintenance exclusion is unavailable"
                    )
                _retire_writer_receipt(root, receipt)
            if not installer_launch:
                try:
                    scope.enter_context(
                        registry_file_lock(
                            lock, timeout_seconds=30, stale_after_seconds=0
                        )
                    )
                except SystemExit as error:
                    if (
                        getattr(error, "registry_lock_reason", None)
                        != "contention_timeout"
                    ):
                        raise
                    raise _Failure(
                        "plan_blocked", "file maintenance exclusion is unavailable"
                    ) from error
            try:
                yield _FileMaintenanceLease(receipt, delegated)
            except CoreUpdateError as error:
                raise _Failure(error.code, error.message) from error
    except _Failure as error:
        raise CoreUpdateError(error.code, error.message) from error
    except OSError as error:
        raise CoreUpdateError(
            "plan_blocked", "file maintenance exclusion is unavailable"
        ) from error


def apply_file_update(
    core_root: Path,
    archive_path: Path,
    *,
    workplace_root: Path | None,
    resume: bool = False,
    force_local_modifications: bool = False,
    expected_installed_version: str | None = None,
    require_managed_writer: bool = False,
) -> dict[str, Any]:
    """Apply a frozen release archive using the existing ownership contract."""
    from pf_native_control import (
        _PHYSICAL_OPEN,
        MAX_FILE,
        MAX_MANIFEST,
        Refusal,
        _freeze_update_archive,
        _read_regular,
        _update_now,
        _update_target,
    )

    from ..runtime.execution_admission import registry_file_lock

    if not file_update_candidate(core_root):
        raise CoreUpdateError(
            "plan_blocked",
            "file update requires an external sealed file-only installer",
        )
    root = require_update_target(core_root)
    offline_records: tuple[dict[str, Any], dict[str, Any], bool] | None = None

    def atomic(
        path: Path, content: bytes, *, preserve_access_bits: bool = False
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_name(f".{path.name}.{uuid.uuid4().hex}.pf-update-tmp")
        created = False
        try:
            with _PHYSICAL_OPEN(staging, "xb") as stream:
                created = True
                stream.write(content)
                stream.flush()
                if sys.platform != "win32" and preserve_access_bits:
                    mode = path.lstat().st_mode
                    if stat.S_ISREG(mode):
                        os.fchmod(stream.fileno(), mode & 0o777)
                        # Ownership can change which mode bits apply to the updater.
                        with _PHYSICAL_OPEN(staging, "rb"):
                            pass
                os.fsync(stream.fileno())
            os.replace(staging, path)
        finally:
            if created:
                staging.unlink(missing_ok=True)

    def write_json(path: Path, value: dict[str, Any]) -> None:
        atomic(path, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode())

    def require_offline() -> None:
        nonlocal offline_records
        if workplace_root is None:
            return
        from pf_runtime.service import (
            classify_lifecycle,
            lock_path,
            read_json,
            service_path,
        )

        from ..runtime.observation_inputs import WorkerObservationInputService

        # Offline admission uses the shared classifier without endpoint readiness.
        # A stopped service record is not proof that its process is absent.
        state = read_json(service_path(workplace_root))
        lock = read_json(lock_path(workplace_root))
        records = (state, lock, lock_path(workplace_root).exists())
        # The existing Runtime singleton mutex is held throughout this update.
        # An unchanged record whose process was observed absent stays historical:
        # probing its PID again can mistake PID reuse for a restarted Runtime.
        if records == offline_records:
            return
        for pid in (state.get("pid"), lock.get("pid")):
            if isinstance(
                pid, int
            ) and WorkerObservationInputService().process_pid_running(pid):
                raise CoreUpdateError(
                    "plan_blocked", "stop the Workplace App Server before file update"
                )
        kind = classify_lifecycle(
            state,
            lock,
            lock_exists=records[2],
            pid_running=False,
            state_pid_running=False,
            ready=False,
        )
        if kind not in {"stopped", "not_running", "stale"}:
            raise CoreUpdateError(
                "plan_blocked", "stop the Workplace App Server before file update"
            )
        offline_records = records

    # Read the archive once. Subsequent path replacement cannot change the bytes
    # whose manifest, seal, inventory and every member are verified below.
    try:
        with _PHYSICAL_OPEN(archive_path, "rb") as stream:
            archive_raw = stream.read()
    except OSError as error:
        raise CoreUpdateError(
            "plan_blocked", "file update archive cannot be read"
        ) from error
    archive_sha256 = hashlib.sha256(archive_raw).hexdigest()

    def read(relative: str, limit: int = MAX_FILE) -> bytes:
        return _read_regular(root, relative, limit)

    def physical_digest(path: Path) -> str:
        return hashlib.sha256(read(path.relative_to(root).as_posix())).hexdigest()

    def checked_paths(
        manifest: dict[str, Any], *, installed_legacy: bool = False
    ) -> None:
        policy = ReleaseSourcePolicy()
        public_pf = {".pf/agents.md", _LEGACY_PROJECT_MANIFEST, ".pf/hooks.yaml"}
        for relative in manifest_file_map(manifest):
            folded = relative.casefold()
            # Older manifests owned these entry templates. Permit their
            # existing backup/removal, never new private target payload.
            legacy_entry = installed_legacy and folded in public_pf
            if (
                folded.startswith("runtime/")
                or (folded.startswith(".pf/") and not legacy_entry)
                or (not legacy_entry and policy.release_path_is_forbidden(folded))
            ):
                raise CoreUpdateError(
                    "plan_blocked", "manifest claims private or runtime data"
                )
            _update_target(root, relative)

    def pin(raw: bytes) -> dict[str, Any]:
        return {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}

    def current(relative: str) -> bytes | None:
        try:
            target = _update_target(root, relative)
            try:
                target.lstat()
            except FileNotFoundError:
                return None
            except NotADirectoryError:
                # A child of an owned file is absent until the planned removal
                # permits its parent directory.
                if relative.casefold() != _LEGACY_PROJECT_MANIFEST:
                    return None
                raise
            return read(relative)
        except (OSError, Refusal, RuntimeError) as error:
            if relative.casefold() == _LEGACY_PROJECT_MANIFEST:
                raise CoreUpdateError(
                    "plan_blocked", _LEGACY_BINDING_REFUSAL
                ) from error
            raise

    def check_legacy_manifest(
        relative: str, release_owned: bool, saved: dict[str, Any] | None = None
    ) -> bytes | None:
        raw = current(relative)
        if relative != _LEGACY_PROJECT_MANIFEST and current(
            _LEGACY_PROJECT_MANIFEST
        ) not in (None, INERT_LEGACY_PROJECT_TEMPLATE):
            raise CoreUpdateError("plan_blocked", _LEGACY_BINDING_REFUSAL)
        _require_disjoint_legacy_project_manifest(
            root,
            pin(raw) if raw is not None else None,
            saved,
            release_owned and relative == _LEGACY_PROJECT_MANIFEST,
        )
        return raw

    def check_legacy_removals(
        removed: list[str],
        release_owned: bool,
        initial: dict[str, Any] | None = None,
    ) -> None:
        for relative in removed:
            if relative.casefold() == _LEGACY_PROJECT_MANIFEST:
                check_legacy_manifest(
                    relative,
                    release_owned,
                    initial[relative] if initial is not None else None,
                )

    def delete_legacy_manifest(
        relative: str, initial: dict[str, Any] | None, release_owned: bool
    ) -> None:
        from .project_event_owner import project_event_binding_writer_guard

        with ExitStack() as guard:
            try:
                try:
                    (root / ".pf").lstat()
                except FileNotFoundError:
                    # A missing flow root has no writer lock. There is no
                    # pathname to unlink, even if a writer creates it later.
                    if check_legacy_manifest(relative, release_owned, initial) is None:
                        return
                    raise CoreUpdateError("plan_blocked", _LEGACY_BINDING_REFUSAL)
                guard.enter_context(project_event_binding_writer_guard(root))
            except (MaintenanceError, OSError, RuntimeError, SystemExit) as error:
                raise CoreUpdateError(
                    "plan_blocked", _LEGACY_BINDING_REFUSAL
                ) from error

            try:
                raw = check_legacy_manifest(relative, release_owned, initial)
                if raw is not None:
                    if pin(raw) != initial:
                        refuse()
                    (root / relative).unlink(missing_ok=True)
            except CoreUpdateError as error:
                raise _Failure(error.code, error.message) from error

    def binding() -> dict[str, Any]:
        info = require_update_target(root).stat()
        result: dict[str, Any] = {
            "core_root": str(root),
            "identity": [info.st_dev, info.st_ino],
            "workplace": None,
        }
        if workplace_root is not None:
            workplace = _target_root(workplace_root)
            info = workplace.stat()
            result["workplace"] = {
                "root": str(workplace),
                "identity": [info.st_dev, info.st_ino],
                "manifest": pin(
                    _read_regular(workplace, "workplace.yaml", MAX_MANIFEST)
                ),
            }
        return result

    def refuse() -> NoReturn:
        raise CoreUpdateError(
            "plan_blocked", "file recovery proof or target state differs"
        )

    def resume_inputs() -> tuple[
        dict[str, Any], dict[str, Any], Any, dict[str, Any], bool
    ]:
        progress = json.loads(
            read("runtime/core-update/in-progress.json", MAX_MANIFEST)
        )
        if not isinstance(progress, dict):
            refuse()
        if not isinstance(progress.get("completed_operations"), list) or not all(
            isinstance(op, dict) for op in progress["completed_operations"]
        ):
            refuse()
        if (
            not isinstance(progress.get("pending_operations"), list)
            or not isinstance(progress.get("backed_up"), dict)
            or not isinstance(progress.get("failure_history", []), list)
            or not all(
                isinstance(item, dict) for item in progress.get("failure_history", [])
            )
        ):
            refuse()
        update_id = progress["update_id"]
        if (
            not isinstance(update_id, str)
            or not update_id.startswith("core-update-")
            or any(
                c
                not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-."
                for c in update_id
            )
            or progress.get("status") not in {"failed", "applying"}
            or progress.get("maintenance_mode") != "file_only"
            or progress.get("core_root") != str(root)
            or any(
                op.get("op") == "write_manifest"
                for op in progress["completed_operations"]
            )
        ):
            refuse()
        prefix = f"runtime/core-update/backups/{update_id}"
        if progress["backup_dir"] != str(_update_target(root, prefix)):
            refuse()
        proof_raw = read(prefix + "/control/recovery-proof.json", MAX_MANIFEST)
        proof = json.loads(proof_raw)
        if not isinstance(proof, dict):
            refuse()
        proof_version = proof.get("version")
        if (
            type(proof_version) is not int
            or proof_version not in (1, 2)
            or progress.get("recovery_evidence")
            != {"version": proof_version, **pin(proof_raw)}
            or proof["binding"] != binding()
            or proof["update_id"] != update_id
            or proof["archive"] != pin(archive_raw)
            or progress["archive_sha256"] != pin(archive_raw)["sha256"]
        ):
            refuse()
        controls = {}
        for name in ("old-manifest", "new-manifest", "plan"):
            raw = read(prefix + f"/control/{name}.json", MAX_MANIFEST)
            if pin(raw) != proof["controls"][name]:
                refuse()
            controls[name] = raw
        if read(CORE_MANIFEST_NAME, MAX_MANIFEST) != controls["old-manifest"]:
            refuse()
        old, new = (
            json.loads(controls[name]) for name in ("old-manifest", "new-manifest")
        )
        checked_paths(old, installed_legacy=True)
        checked_paths(new)
        plan = json.loads(controls["plan"])
        if not isinstance(plan, dict) or not isinstance(proof["initial"], dict):
            refuse()
        frozen = _freeze_update_archive(archive_raw, {"new_manifest": new})
        if frozen.manifest != controls["new-manifest"]:
            refuse()
        if CORE_CLI_ENTRIES.issubset(frozen.payload):
            require_core_release_version(
                frozen.payload.get("VERSION"), new.get("version")
            )
        old_files, new_files = manifest_file_map(old), manifest_file_map(new)
        common = old_files.keys() & new_files.keys()
        changed, restored = set(plan["changed"]), set(plan["restored"])
        if (
            plan["blockers"]
            or plan["core_root"] != str(root)
            or plan["added"] != sorted(new_files.keys() - old_files.keys())
            or plan["removed"] != sorted(old_files.keys() - new_files.keys())
            or not changed <= common
            or not restored <= common - changed
            or plan["unchanged"] != sorted(common - changed)
            or any(
                old_files[p]["sha256"] != new_files[p]["sha256"]
                for p in common - changed
            )
        ):
            refuse()
        paths = sorted(set(plan["removed"]) | changed | restored)
        writes = sorted(set(plan["added"]) | changed | restored)
        operations = (
            [{"op": "backup", "path": p} for p in paths]
            + [{"op": "delete", "path": p} for p in plan["removed"]]
            + [{"op": "write", "path": p} for p in writes]
            + [{"op": "write_manifest", "path": CORE_MANIFEST_NAME}]
        )
        completed = [
            {"op": op["op"], "path": op["path"]}
            for op in progress["completed_operations"]
        ]
        if (
            completed + progress["pending_operations"] != operations
            or len(completed) < len(paths)
            or set(progress["backed_up"]) != set(paths)
            or set(proof["initial"]) != set(paths) | set(writes)
        ):
            refuse()
        for relative, initial in proof["initial"].items():
            if relative in plan["added"] and initial is not None:
                refuse()
            if relative in paths:
                saved = progress["backed_up"][relative]
                if initial is None:
                    if saved is not None:
                        refuse()
                else:
                    if saved != "files/" + relative:
                        refuse()
                    preimage = read(prefix + "/" + saved)
                    if pin(preimage) != initial:
                        refuse()
        release_owned = _owns_released_core_template(old)
        check_legacy_removals(plan["removed"], release_owned, proof["initial"])
        validate_current(proof, plan, frozen)
        return progress, plan, frozen, proof, release_owned

    def replaced_by_directory(relative: str, frozen: Any) -> bool:
        if not any(name.startswith(relative + "/") for name in frozen.payload):
            return False
        try:
            info = _update_target(root, relative).lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & 0x400
        )

    def validate_current(
        proof: dict[str, Any], plan: dict[str, Any], frozen: Any
    ) -> None:
        require_update_target(root)
        require_offline()
        if proof["binding"] != binding():
            refuse()
        for relative, initial in proof["initial"].items():
            raw = (
                None
                if relative in plan["removed"]
                and replaced_by_directory(relative, frozen)
                else current(relative)
            )
            actual = pin(raw) if raw is not None else None
            intended = (
                pin(frozen.payload[relative]) if relative in frozen.payload else None
            )
            if actual != initial and actual != intended:
                refuse()
        for relative, content in frozen.payload.items():
            if relative not in proof["initial"] and current(relative) != content:
                refuse()

    def run(delegated_writer: bool) -> dict[str, Any]:
        require_update_target(root)
        require_offline()
        if resume:
            progress, plan, frozen, proof, release_owned = resume_inputs()
            return execute(
                progress,
                plan,
                frozen,
                proof,
                release_owned,
                resuming=True,
                delegated_writer=delegated_writer,
            )
        old_raw = read(CORE_MANIFEST_NAME, MAX_MANIFEST)
        old = json.loads(old_raw)
        checked_paths(old, installed_legacy=True)
        # Existing planner accepts a pathname. Freeze its input in an owned
        # runtime control file and use exactly those validated bytes thereafter.
        frozen_path = _update_target(
            root, f"runtime/core-update/archive-{uuid.uuid4().hex}.zip"
        )
        created = False
        try:
            with _PHYSICAL_OPEN(frozen_path, "xb") as stream:
                created = True
                stream.write(archive_raw)
                stream.flush()
                os.fsync(stream.fileno())
            plan = _build_plan(
                root,
                frozen_path,
                workplace_root=workplace_root,
                read_installed=lambda: json.loads(old_raw),
                sha256_owned=physical_digest,
                expected_installed_version=expected_installed_version,
            )
        finally:
            if created:
                frozen_path.unlink(missing_ok=True)
        if plan["blockers"]:
            raise CoreUpdateError("plan_blocked", "core update plan has blockers")
        checked_paths(plan["new_manifest"])
        frozen = _freeze_update_archive(archive_raw, plan)
        require_update_target(root)
        if read(CORE_MANIFEST_NAME, MAX_MANIFEST) != old_raw:
            raise CoreUpdateError(
                "plan_blocked", "installed manifest changed during planning"
            )
        release_owned = _owns_released_core_template(old)
        check_legacy_removals(plan["removed"], release_owned)

        update_id = (
            "core-update-"
            + _update_now().replace(":", "").replace("-", "")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        prefix = f"runtime/core-update/backups/{update_id}"
        backup = _update_target(root, prefix)
        backup.mkdir(parents=True, exist_ok=False)
        paths = sorted(
            set(plan["removed"]) | set(plan["changed"]) | set(plan["restored"])
        )
        writes = sorted(
            set(plan["added"]) | set(plan["changed"]) | set(plan["restored"])
        )
        operations = (
            [{"op": "backup", "path": p} for p in paths]
            + [{"op": "delete", "path": p} for p in plan["removed"]]
            + [{"op": "write", "path": p} for p in writes]
            + [{"op": "write_manifest", "path": CORE_MANIFEST_NAME}]
        )
        progress = dict(
            schema_version=1,
            update_id=update_id,
            status="applying",
            started_at=_update_now(),
            core_root=str(root),
            archive=str(archive_path.resolve()),
            backup_dir=str(backup),
            installed_version=plan["installed_version"],
            target_version=plan["available_version"],
            counts=plan["counts"],
            completed_operations=[],
            pending_operations=operations,
            backed_up={},
            maintenance_mode="file_only",
            archive_sha256=hashlib.sha256(archive_raw).hexdigest(),
        )
        journal = _update_target(root, "runtime/core-update/in-progress.json")

        atomic(_update_target(root, prefix + "/control/old-manifest.json"), old_raw)
        atomic(
            _update_target(root, prefix + "/control/new-manifest.json"), frozen.manifest
        )
        write_json(
            _update_target(root, prefix + "/control/plan.json"),
            {k: v for k, v in plan.items() if k != "new_manifest"},
        )
        write_json(journal, progress)
        return execute(
            progress,
            plan,
            frozen,
            None,
            release_owned,
            resuming=False,
            delegated_writer=delegated_writer,
        )

    def execute(
        progress: dict[str, Any],
        plan: dict[str, Any],
        frozen: Any,
        proof: dict[str, Any] | None,
        release_owned: bool,
        *,
        resuming: bool,
        delegated_writer: bool,
    ) -> dict[str, Any]:
        prefix = "runtime/core-update/backups/" + progress["update_id"]
        backup = _update_target(root, prefix)
        journal = _update_target(root, "runtime/core-update/in-progress.json")
        paths = sorted(
            set(plan["removed"]) | set(plan["changed"]) | set(plan["restored"])
        )
        writes = sorted(
            set(plan["added"]) | set(plan["changed"]) | set(plan["restored"])
        )

        def complete(op: str, relative: str) -> None:
            item = dict(op=op, path=relative)
            if item in progress["pending_operations"]:
                progress["completed_operations"].append(
                    {**item, "completed_at": _update_now()}
                )
                progress["pending_operations"].remove(item)
                write_json(journal, progress)

        try:
            if resuming:
                # Retain the exact prior journal, including the original failure.
                receipt = _update_target(
                    root, prefix + f"/control/resume-{uuid.uuid4().hex}.json"
                )
                with _PHYSICAL_OPEN(receipt, "xb") as stream:
                    stream.write(
                        read("runtime/core-update/in-progress.json", MAX_MANIFEST)
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
            initial: dict[str, Any] = {}
            for relative in [] if resuming else paths:
                require_update_target(root)
                preimage = current(relative)
                if preimage is not None:
                    atomic(
                        _update_target(root, prefix + "/files/" + relative), preimage
                    )
                    if read(prefix + "/files/" + relative) != preimage:
                        raise OSError("backup verification failed")
                progress["backed_up"][relative] = (
                    "files/" + relative if preimage is not None else None
                )
                initial[relative] = pin(preimage) if preimage is not None else None
                complete("backup", relative)
            if not resuming:
                for relative in plan["added"]:
                    if current(relative) is not None:
                        refuse()
                    initial[relative] = None
                # Legacy recovery checks version 1 before writing any file.
                proof = {
                    "version": 2 if delegated_writer else 1,
                    "update_id": progress["update_id"],
                    "binding": binding(),
                    "archive": pin(archive_raw),
                    "initial": initial,
                    "controls": {
                        name: pin(read(prefix + f"/control/{name}.json", MAX_MANIFEST))
                        for name in ("old-manifest", "new-manifest", "plan")
                    },
                }
                proof_path = _update_target(
                    root, prefix + "/control/recovery-proof.json"
                )
                write_json(proof_path, proof)
                progress["recovery_evidence"] = {
                    "version": proof["version"],
                    **pin(read(prefix + "/control/recovery-proof.json", MAX_MANIFEST)),
                }
                write_json(journal, progress)
            if proof is None:
                refuse()
            check_legacy_removals(plan["removed"], release_owned, proof["initial"])
            validate_current(proof, plan, frozen)
            for relative in plan["removed"]:
                require_update_target(root)
                require_offline()
                if proof["binding"] != binding():
                    refuse()
                if relative.casefold() == _LEGACY_PROJECT_MANIFEST:
                    delete_legacy_manifest(
                        relative, proof["initial"][relative], release_owned
                    )
                    complete("delete", relative)
                    continue
                if replaced_by_directory(relative, frozen):
                    complete("delete", relative)
                    continue
                raw = current(relative)
                target = _update_target(root, relative)
                if raw is not None and pin(raw) != proof["initial"][relative]:
                    refuse()
                target.unlink(missing_ok=True)
                parent = target.parent
                while parent != root:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
                complete("delete", relative)
            for relative in writes:
                require_update_target(root)
                require_offline()
                if proof["binding"] != binding():
                    refuse()
                raw = current(relative)
                if raw != frozen.payload[relative]:
                    if (pin(raw) if raw is not None else None) != proof["initial"][
                        relative
                    ]:
                        refuse()
                    atomic(
                        _update_target(root, relative),
                        frozen.payload[relative],
                        preserve_access_bits=raw is not None,
                    )
                complete("write", relative)
            # Verify every new payload before publishing the new manifest.
            for relative, content in frozen.payload.items():
                if read(relative) != content:
                    raise OSError("installed payload verification failed")
            require_update_target(root)
            require_offline()
            if (
                read(CORE_MANIFEST_NAME, MAX_MANIFEST)
                != read(prefix + "/control/old-manifest.json", MAX_MANIFEST)
                or proof["binding"] != binding()
            ):
                refuse()
            for relative in plan["removed"]:
                if relative.casefold() == _LEGACY_PROJECT_MANIFEST:
                    # After the guarded deletion, a supported writer may
                    # publish a new manifest at this now-unowned path.
                    continue
                if (
                    not replaced_by_directory(relative, frozen)
                    and current(relative) is not None
                ):
                    refuse()
            atomic(_update_target(root, CORE_MANIFEST_NAME), frozen.manifest)
            if read(CORE_MANIFEST_NAME, MAX_MANIFEST) != frozen.manifest:
                raise OSError("installed manifest verification failed")
            complete("write_manifest", CORE_MANIFEST_NAME)
            migration = plan.get("workplace_migration") or {}
            migration_record = None
            if migration.get("operations"):
                require_offline()
                if workplace_root is None or proof["binding"] != binding():
                    refuse()
                # Supplemental Workplace files use the same frozen archive.
                # Journal/SQL migration remains an explicit, separate operation.
                migration_record = apply_workplace_migration(
                    io.BytesIO(archive_raw), workplace_root, migration, backup
                )
            record = dict(
                schema_version=1,
                update_id=progress["update_id"],
                status="applied",
                applied_at=_update_now(),
                available_version=plan["available_version"],
                backup_dir=str(backup),
                backed_up=progress["backed_up"],
                counts=plan["counts"],
                workplace_migration=migration_record,
                maintenance_mode="file_only",
                archive_sha256=progress["archive_sha256"],
                recovery_evidence=progress["recovery_evidence"],
                failure_history=progress.get("failure_history", []),
                resumed=resuming,
            )
            write_json(
                _update_target(root, "runtime/core-update/last-apply.json"), record
            )
            journal.unlink()
            return record
        except Exception as error:
            message = (
                error.message
                if isinstance(error, (CoreUpdateError, _Failure))
                else "file update operation failed"
            )
            failure = dict(
                code=getattr(error, "code", "file_operation_failed"),
                message=message,
                errno=getattr(error, "errno", None),
                winerror=getattr(error, "winerror", None),
            )
            progress.setdefault("failure_history", []).append(
                {"failed_at": _update_now(), **failure}
            )
            progress.update(
                status="failed",
                failed_at=_update_now(),
                error=failure,
            )
            try:
                write_json(journal, progress)
            except OSError as cleanup:
                error.add_note(f"journal publication failed: {type(cleanup).__name__}")
            raise _Failure(str(failure["code"]), message) from error

    try:
        # A fresh apply must reject an inconsistent release before creating
        # even the maintenance lock in the target. Recovery verifies its proof first.
        if not resume:
            with io.BytesIO(archive_raw) as archive:
                preflight_archive_version(archive)
        with file_maintenance(
            root,
            archive_sha256=archive_sha256,
            require_managed_writer=require_managed_writer,
        ) as writer:
            with ExitStack() as lifecycle:
                try:
                    if workplace_root is not None:
                        from pf_runtime.service import lock_path

                        workplace_root = _target_root(workplace_root)
                        runtime_lock = lock_path(workplace_root)
                        for path in (
                            runtime_lock,
                            runtime_lock.with_name(f".{runtime_lock.name}.lock"),
                            runtime_lock.with_name(f".{runtime_lock.name}.lock.guard"),
                        ):
                            _update_target(
                                workplace_root,
                                path.relative_to(workplace_root).as_posix(),
                            )
                            try:
                                info = path.lstat()
                            except FileNotFoundError:
                                continue
                            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                                raise CoreUpdateError(
                                    "plan_blocked",
                                    "Runtime singleton lock is not regular",
                                )
                        lifecycle.enter_context(
                            registry_file_lock(
                                runtime_lock,
                                timeout_seconds=30,
                                stale_after_seconds=0,
                            )
                        )
                    return run(writer.delegated)
                except CoreUpdateError as error:
                    raise _Failure(error.code, error.message) from error
    except _Failure as error:
        raise CoreUpdateError(error.code, error.message) from error
    except SystemExit as error:
        raise CoreUpdateError(
            "plan_blocked", "file maintenance exclusion is unavailable"
        ) from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CoreUpdateError(
            "plan_blocked", "file update could not qualify its target or archive"
        ) from error
