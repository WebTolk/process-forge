"""Identity, archive and ownership checks for optional official process packs."""

from __future__ import annotations

import json
import re
import stat
import zipfile
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from pf_native_control import (
    MAX_FILE,
    MAX_MANIFEST,
    MAX_TOTAL,
    OFFICIAL_PACK_RECEIPT,
    captured_core_files,
    digest,
    installed_official_pack_receipt,
    safe_path,
)

from ..common.release_identity import release_key

_PACK_ID = re.compile(r"processforge\.official\.([a-z][a-z0-9-]*)\Z")


def official_pack_target(core: Path, subject_id: object) -> Path:
    """Derive a single directory without granting writes to a release-owned path."""
    match = _PACK_ID.fullmatch(str(subject_id))
    if match is None:
        raise ValueError("official_pack_id_invalid")
    core = core.resolve()
    relative = f"packs/official/{match[1]}"
    safe_path(relative)
    target = core / relative
    owned = captured_core_files(core) or {}
    if any(name.startswith(relative + "/") for name in owned):
        raise ValueError("official_pack_owned_by_core_release")
    for path in (target, target.parent, target.parent.parent):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise ValueError("official_pack_path_invalid")
    if target.exists() and installed_official_pack_receipt(core, target.name) is None:
        raise ValueError("official_pack_path_unowned")
    return target


def bootstrap_pack_source(registry: dict[str, Any], pack_id: str) -> dict[str, Any]:
    """Find the configured source used to bootstrap official process packs."""
    sources = [
        source
        for source in registry.get("sources", [])
        if isinstance(source, dict)
        and source.get("enabled")
        and isinstance(source.get("subjects"), list)
        and any(
            isinstance(subject, dict)
            and subject.get("type") == "process_package"
            and isinstance(subject.get("ids"), list)
            and pack_id in subject.get("ids", [])
            for subject in source.get("subjects", [])
        )
    ]
    if len(sources) != 1:
        raise ValueError("official_pack_requires_one_enabled_bootstrap_source")
    return sources[0]


def _archive_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    members = []
    seen = set()
    total = 0
    for info in archive.infolist():
        name = safe_path(info.filename.removesuffix("/"))
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (
            name.casefold() in seen
            or name.casefold() == OFFICIAL_PACK_RECEIPT.casefold()
            or name == "processforge-core.manifest.json"
            or info.flag_bits & 1
            or mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
            or info.file_size > MAX_FILE
        ):
            raise ValueError("official_pack_archive_member_invalid")
        seen.add(name.casefold())
        total += info.file_size
        if total > MAX_TOTAL:
            raise ValueError("official_pack_archive_limit")
        if not info.is_dir():
            members.append(info)
    return members


def prepare_official_pack(
    artifact: Path,
    core: Path,
    candidate: dict[str, Any],
    destination: Path | None = None,
) -> None:
    """Validate the verified archive, and optionally stage its payload and receipt."""
    subject = candidate.get("subject", {})
    version = candidate.get("available_version")
    sha256 = candidate.get("sha256") or candidate.get("artifact_sha256")
    if (
        subject.get("type") != "process_package"
        or release_key(version) is None
        or not re.fullmatch(r"[a-fA-F0-9]{64}", str(sha256 or ""))
    ):
        raise ValueError("official_pack_candidate_invalid")
    try:
        with zipfile.ZipFile(artifact) as archive:
            members = _archive_members(archive)
            if not any(member.filename == "package.yaml" for member in members):
                raise ValueError("official_pack_manifest_missing")
            manifest = yaml.safe_load(archive.read("package.yaml"))
            schema = json.loads(
                (core / "schemas/process-pack-manifest.schema.json").read_bytes()
            )
            error = next(Draft202012Validator(schema).iter_errors(manifest), None)
            if error is not None:
                field = (
                    ".".join(str(item) for item in error.absolute_path)
                    or "package.yaml"
                )
                raise ValueError(
                    f"official_pack_manifest_invalid: {field} ({error.validator})"
                )
            if (
                manifest.get("type") != subject["type"]
                or manifest.get("id") != subject["id"]
                or manifest.get("version") != version
            ):
                raise ValueError("official_pack_manifest_invalid")
            declared = set(manifest["provides"]["processes"])
            found = set()
            for member in members:
                path = Path(member.filename)
                if path.parent.as_posix() != "processes" or path.suffix != ".yaml":
                    continue
                process = yaml.safe_load(archive.read(member))
                if isinstance(process, dict) and isinstance(process.get("id"), str):
                    if process["id"] in found:
                        raise ValueError("official_pack_process_id_duplicate")
                    found.add(process["id"])
            if not declared or not declared <= found:
                raise ValueError("official_pack_process_definition_missing")
            if destination is None:
                return
            files = {}
            for member in members:
                content = archive.read(member)
                path = destination / member.filename
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(content)
                files[member.filename] = {
                    "size": len(content),
                    "sha256": digest(content),
                }
            receipt = {
                "schema_version": 1,
                "id": subject["id"],
                "version": version,
                "archive_sha256": str(sha256).lower(),
                "files": files,
            }
            receipt_bytes = (json.dumps(receipt, sort_keys=True) + "\n").encode("utf-8")
            if len(receipt_bytes) > MAX_MANIFEST:
                raise ValueError("official_pack_receipt_limit")
            (destination / OFFICIAL_PACK_RECEIPT).write_bytes(receipt_bytes)
    except (zipfile.BadZipFile, yaml.YAMLError, KeyError) as error:
        raise ValueError("official_pack_archive_invalid") from error
