"""Read and resolve admitted process definitions from local catalogs."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

from processforge_core.common import rel, safe_id, yaml_error
from processforge_core.common.yaml_io import _parse_simple_yaml
from processforge_core.documents.reader import YamlDocumentReader

from ..maintenance.package_publication import PackageUnavailable, package_read
from .models import ProcessCatalogContext, ProcessDefinitionRef

_documents = YamlDocumentReader(fallback=_parse_simple_yaml)
load_yaml_document = _documents.load
read_yaml_file = _documents.read


PROCESS_CATALOG_CLASSIFICATIONS = {
    "PUBLIC_STABLE",
    "PUBLIC_EXPERIMENTAL",
    "INTERNAL_MAINTENANCE",
    "EXAMPLE_ONLY",
    "DEPRECATED",
}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def process_catalog_metadata(process: dict[str, Any]) -> dict[str, Any]:
    """Read the normalized catalog fields of a process definition."""
    catalog_value = process.get("catalog")
    catalog = catalog_value if isinstance(catalog_value, dict) else {}
    status = str(process.get("status") or "draft")
    classification = str(catalog.get("classification") or "").upper()
    if classification not in PROCESS_CATALOG_CLASSIFICATIONS:
        if status == "active":
            classification = "PUBLIC_STABLE"
        elif status == "experimental":
            classification = "PUBLIC_EXPERIMENTAL"
        elif status == "internal":
            classification = "INTERNAL_MAINTENANCE"
        elif status == "deprecated":
            classification = "DEPRECATED"
        else:
            classification = "PUBLIC_EXPERIMENTAL"
    public_surface = catalog.get(
        "public_surface",
        process.get("public_surface", classification != "INTERNAL_MAINTENANCE"),
    )
    return {
        "classification": classification,
        "public_surface": bool(public_surface),
        "status": status,
    }


def process_catalog_role(process: dict[str, Any]) -> str:
    """Read the declared process role from its catalog metadata."""
    catalog_value = process.get("catalog")
    catalog = catalog_value if isinstance(catalog_value, dict) else {}
    role = str(catalog.get("role") or "").strip()
    if role:
        return safe_id(role, "canonical")
    meta = process_catalog_metadata(process)
    if meta["classification"] == "INTERNAL_MAINTENANCE":
        return "internal"
    if meta["classification"] == "DEPRECATED":
        return "legacy_alias"
    return "canonical"


def _process_override_declared(
    process: dict[str, Any], overridden_process_id: str
) -> bool:
    override_value = process.get("process_override")
    override = override_value if isinstance(override_value, dict) else {}
    return str(override.get("overrides") or "") == overridden_process_id and bool(
        str(override.get("reason") or "").strip()
    )


def official_pack_manifest_records(
    distribution_root: Path,
    *,
    documents: YamlDocumentReader | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    """One owner for the existing ordered official-pack manifest traversal."""
    distribution_root = distribution_root.resolve()
    reader = documents if documents is not None else _documents
    # Native entry provides the admitted image. The catalog also runs from
    # an isolated copy of src/ without the entry module or tools directory.
    native = sys.modules.get("pf_native_control")
    owned = native.captured_core_files(distribution_root) if native else None
    packs = distribution_root / "packs" / "official"
    paths = set(packs.glob("*/package.yaml"))
    if native is not None:
        paths.update(
            receipt.with_name("package.yaml")
            for receipt in packs.glob(f"*/{native.OFFICIAL_PACK_RECEIPT}")
        )
    records: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(paths):
        try:
            data = _official_manifest(distribution_root, path, reader, native, owned)
        except (OSError, ValueError, PackageUnavailable) as error:
            _report_unavailable_pack(path.parent, error)
            continue
        if (
            isinstance(data, dict)
            and not yaml_error(data)
            and data.get("kind") == "processforge.pack"
            and data.get("origin") == "official"
            and data.get("id")
        ):
            records.append((path, data))
    return records


def _report_unavailable_pack(path: Path, error: Exception) -> None:
    reason = (
        str(error)
        if isinstance(error, (ValueError, PackageUnavailable))
        else type(error).__name__
    )
    logging.getLogger(__name__).warning(
        "Official pack %s unavailable: %s", path.name, reason
    )


def _installed_yaml(
    native: ModuleType, root: Path, path: Path, reader: YamlDocumentReader
) -> dict[str, Any]:
    raw = native.read_installed_official_pack(root, path.relative_to(root).as_posix())
    return reader.load_text(raw.decode("utf-8"))


def _official_manifest(
    root: Path,
    path: Path,
    reader: YamlDocumentReader,
    native: ModuleType | None,
    owned: Mapping[str, bytes] | None,
) -> dict[str, Any]:
    if native is None or (
        owned is not None and path.relative_to(root).as_posix() in owned
    ):
        return reader.load(path)
    with package_read(root):
        installed = native.installed_official_pack_receipt(root, path.parent.name)
        if installed is None:
            if owned is not None:
                raise ValueError("official_pack_unregistered")
            return reader.load(path)
        _, receipt = installed
        data = _installed_yaml(native, root, path, reader)
        if any(data.get(key) != receipt[key] for key in ("id", "version")):
            raise ValueError("official_pack_manifest_receipt_mismatch")
        return data


def _official_pack_manifest_records(
    context: ProcessCatalogContext,
) -> list[tuple[Path, dict[str, Any]]]:
    return official_pack_manifest_records(context.distribution_root)


def _official_process_definition_refs(
    context: ProcessCatalogContext,
    *,
    include_available: bool = False,
) -> list[ProcessDefinitionRef]:
    active_ids = set(context.active_official_pack_ids)
    entries: list[ProcessDefinitionRef] = []
    for manifest_path, manifest in _official_pack_manifest_records(context):
        pack_id = str(manifest.get("id") or "")
        active = pack_id in active_ids
        if not active and not include_available:
            continue
        process_root = manifest_path.parent / "processes"
        provided_value = manifest.get("provides")
        provided = provided_value if isinstance(provided_value, dict) else {}
        declared = {
            str(item) for item in _as_list(provided.get("processes")) if str(item)
        }
        try:
            definitions = _official_process_documents(
                context.distribution_root, manifest_path, manifest, process_root
            )
        except (OSError, ValueError, PackageUnavailable) as error:
            _report_unavailable_pack(manifest_path.parent, error)
            continue
        for path, data in definitions:
            if yaml_error(data) or not isinstance(data, dict):
                continue
            process_id = str(data.get("id") or path.stem)
            if declared and process_id not in declared:
                continue
            entries.append(
                ProcessDefinitionRef(
                    process_id=process_id,
                    path=path,
                    process=data,
                    origin="official",
                    root=manifest_path.parent,
                    catalog_role=process_catalog_role(data),
                    warnings=[],
                    pack_id=pack_id,
                    active=active,
                    available=True,
                    production_ready=bool(manifest.get("production_ready")),
                )
            )
    return entries


def _official_process_documents(
    root: Path, manifest_path: Path, manifest: dict[str, Any], process_root: Path
) -> list[tuple[Path, dict[str, Any]]]:
    root = root.resolve()
    native = sys.modules.get("pf_native_control")
    owned = native.captured_core_files(root) if native else None
    if native is None or (
        owned is not None and manifest_path.relative_to(root).as_posix() in owned
    ):
        return [
            (path, load_yaml_document(path))
            for path in sorted(process_root.glob("*.yaml"))
            if owned is None or path.relative_to(root).as_posix() in owned
        ]
    with package_read(root):
        installed = native.installed_official_pack_receipt(
            root, manifest_path.parent.name
        )
        if installed is None:
            if owned is not None:
                raise ValueError("official_pack_unregistered")
            return [
                (path, load_yaml_document(path))
                for path in sorted(process_root.glob("*.yaml"))
            ]
        if _installed_yaml(native, root, manifest_path, _documents) != manifest:
            raise PackageUnavailable()
        _, receipt = installed
        paths = sorted(
            manifest_path.parent / name
            for name in receipt["files"]
            if Path(name).parent.as_posix() == "processes" and name.endswith(".yaml")
        )
        return [
            (path, _installed_yaml(native, root, path, _documents)) for path in paths
        ]


def official_process_definition_refs(
    context: ProcessCatalogContext,
    *,
    include_available: bool = False,
) -> list[ProcessDefinitionRef]:
    """List the process definition references exposed by official packs."""
    return _official_process_definition_refs(
        context,
        include_available=include_available,
    )


def _process_root_candidates(
    context: ProcessCatalogContext,
) -> list[tuple[Path, str, bool]]:
    candidates = [
        (context.flow_root / "processes" / "user", "user", False),
        (context.flow_root / "processes" / "custom", "custom", False),
        (context.project_root / "processes" / "user", "user", False),
        (context.project_root / "processes" / "custom", "custom", False),
        (context.distribution_root / "processes" / "user", "user", False),
        (context.distribution_root / "processes" / "custom", "custom", False),
        (context.project_root / "processes" / "core", "core", False),
        (context.distribution_root / "processes" / "core", "core", False),
        (context.flow_root / "processes", "legacy_flat", True),
        (context.project_root / "processes", "legacy_flat", True),
        (context.distribution_root / "processes", "legacy_flat", True),
    ]
    seen: set[Path] = set()
    unique: list[tuple[Path, str, bool]] = []
    for path, origin, legacy in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append((path, origin, legacy))
    return unique


def process_root_candidates(
    context: ProcessCatalogContext,
) -> list[tuple[Path, str, bool]]:
    """Enumerate eligible roots for process discovery."""
    return _process_root_candidates(context)


def _process_root_yaml_files(root: Path, *, legacy_flat: bool) -> list[Path]:
    if not root.is_dir():
        return []
    if legacy_flat:
        return sorted([*root.glob("*.yaml"), *root.glob("*.yml")])
    return sorted(
        [
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in {".yaml", ".yml"}
            and not any(
                re.fullmatch(r"\.pf-package-[0-9a-f]{32}", part)
                for part in path.relative_to(root).parts
            )
        ]
    )


def process_root_yaml_files(root: Path, *, legacy_flat: bool) -> list[Path]:
    """List process YAML files in the selected process root."""
    return _process_root_yaml_files(root, legacy_flat=legacy_flat)


def process_catalog_entries(
    context: ProcessCatalogContext,
    *,
    strict: bool = False,
    include_available_official: bool = False,
) -> list[ProcessDefinitionRef]:
    """Read the applicable catalog entries under package read admission."""
    with package_read(context.workplace_root, context.package_generation):
        return _process_catalog_entries(
            context,
            strict=strict,
            include_available_official=include_available_official,
        )


def _process_catalog_entries(
    context: ProcessCatalogContext,
    *,
    strict: bool = False,
    include_available_official: bool = False,
) -> list[ProcessDefinitionRef]:
    selected: dict[str, ProcessDefinitionRef] = {}
    order: list[str] = []
    duplicate_messages: dict[str, list[str]] = {}

    def register(entry: ProcessDefinitionRef) -> None:
        process_id = entry.process_id
        if process_id not in selected:
            selected[process_id] = entry
            order.append(process_id)
            return
        current = selected[process_id]
        message = (
            f"duplicate process_id {process_id}: {rel(current.path, context.project_root)} "
            f"wins over {rel(entry.path, context.project_root)}"
        )
        if (
            current.origin in {"user", "custom"}
            and entry.origin in {"core", "official"}
            and not _process_override_declared(current.process, process_id)
        ):
            message += f"; user/custom override of {entry.origin} process requires process_override.reason"
        duplicate_messages.setdefault(process_id, []).append(message)
        if strict:
            current.warnings.append("STRICT: " + message)

    official_added = False
    for root, origin, legacy_flat in _process_root_candidates(context):
        if origin == "core" and not official_added:
            for official_entry in _official_process_definition_refs(
                context,
                include_available=include_available_official,
            ):
                register(official_entry)
            official_added = True
        for path in _process_root_yaml_files(root, legacy_flat=legacy_flat):
            data = load_yaml_document(path)
            if yaml_error(data) or not isinstance(data, dict):
                continue
            process_id = str(data.get("id") or path.stem)
            warnings: list[str] = []
            if legacy_flat:
                warnings.append(
                    f"Legacy flat process path detected: {rel(path, context.project_root)}. Move built-ins to processes/core/ and user processes to processes/user/."
                )
            entry = ProcessDefinitionRef(
                process_id=process_id,
                path=path,
                process=data,
                origin=origin,
                root=root,
                catalog_role=process_catalog_role(data),
                warnings=warnings,
            )
            register(entry)
    for process_id, messages in duplicate_messages.items():
        selected[process_id].warnings.extend(messages)
    return [selected[process_id] for process_id in order]


def resolve_process_definition(
    context: ProcessCatalogContext,
    process_or_path: str,
    *,
    include_available_official: bool = False,
) -> ProcessDefinitionRef:
    """Resolve the process definition under package read admission."""
    with package_read(context.workplace_root, context.package_generation):
        return _resolve_process_definition(
            context,
            process_or_path,
            include_available_official=include_available_official,
        )


def _resolve_process_definition(
    context: ProcessCatalogContext,
    process_or_path: str,
    *,
    include_available_official: bool = False,
) -> ProcessDefinitionRef:
    candidate = Path(process_or_path)
    if candidate.suffix in {".yaml", ".yml"}:
        path = (
            candidate if candidate.is_absolute() else context.project_root / candidate
        )
        if path.is_file():
            for official_entry in _official_process_definition_refs(
                context, include_available=True
            ):
                if official_entry.path.resolve() == path.resolve():
                    return official_entry
            data = read_yaml_file(path)
            process_id = (
                str(data.get("id") or path.stem)
                if isinstance(data, dict)
                else path.stem
            )
            origin = "legacy_flat"
            root = path.parent
            parts = path.parts
            if "processes" in parts:
                try:
                    index = parts.index("processes")
                    if len(parts) > index + 1 and parts[index + 1] in {
                        "core",
                        "user",
                        "custom",
                    }:
                        origin = parts[index + 1]
                        root = Path(*parts[: index + 2])
                except ValueError:
                    pass
            return ProcessDefinitionRef(
                process_id,
                path,
                data,
                origin,
                root,
                process_catalog_role(data) if isinstance(data, dict) else "canonical",
                [],
            )
    process_id = safe_id(process_or_path, "process")
    for entry in process_catalog_entries(
        context,
        include_available_official=include_available_official,
    ):
        if entry.process_id == process_id:
            return entry
    for entry in _official_process_definition_refs(context, include_available=True):
        if entry.process_id == process_id and not entry.active:
            raise SystemExit(
                f"FAIL: process {process_id} is available in official pack {entry.pack_id} "
                "but is not active in this workplace.\n"
                "Fix: run "
                f"python bin/pf.py pack-activate --id {entry.pack_id} --workplace <path> --apply"
            )
    raise SystemExit(f"FAIL: process not found: {process_id}")


def require_official_process_active(
    context: ProcessCatalogContext, process_id: str
) -> None:
    """Require the process's official pack to be active."""
    normalized = safe_id(process_id, "process")
    effective = next(
        (
            entry
            for entry in process_catalog_entries(
                context,
                include_available_official=True,
            )
            if entry.process_id == normalized
        ),
        None,
    )
    if (
        effective is not None
        and effective.origin == "official"
        and not effective.active
    ):
        raise SystemExit(
            f"FAIL: process {normalized} is available in official pack {effective.pack_id} "
            "but is not active in this workplace.\n"
            "Fix: run "
            f"python bin/pf.py pack-activate --id {effective.pack_id} --workplace <path> --apply"
        )


def process_definition_exists(context: ProcessCatalogContext, process_id: str) -> bool:
    """Check whether the given process can be resolved."""
    try:
        resolve_process_definition(context, process_id)
        return True
    except SystemExit:
        return False


def process_is_public_stable(process: dict[str, Any]) -> bool:
    """Check whether the catalog declares the process public and stable."""
    meta = process_catalog_metadata(process)
    return (
        meta["classification"] == "PUBLIC_STABLE"
        and meta["public_surface"]
        and meta["status"] == "active"
    )


def process_catalog_contexts(process: dict[str, Any]) -> dict[str, str]:
    """Describe the coordination contexts supported by the process."""
    coordination_value = process.get("coordination_requirements")
    coordination = coordination_value if isinstance(coordination_value, dict) else {}
    mode = str(coordination.get("mode") or "")
    runtime_requirements_value = process.get("runtime_requirements")
    runtime_requirements = (
        runtime_requirements_value
        if isinstance(runtime_requirements_value, dict)
        else {}
    )
    return {
        "simple": "not_applicable" if mode == "organized_required" else "pass",
        "organized": "pass",
        "runtime": "pass"
        if runtime_requirements.get("supervisor_required")
        or runtime_requirements.get("runtime_driver_required")
        else "not_applicable",
    }
