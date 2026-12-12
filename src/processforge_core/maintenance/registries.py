"""Live update subject discovery and registry lookup through Core owners."""

from __future__ import annotations

import stat
import sys
from pathlib import Path
from typing import Any

from ..common.ids import safe_id
from ..common.values import as_dict, as_list
from ..process_catalog.service import official_pack_manifest_records
from ..resources.project_packages import ProjectPackageCatalogReader
from ..resources.snapshot import WorkspacePathReferenceReader
from .documents import UpdateDocumentReader
from .package_publication import package_read
from .sites import UpdateSitePolicy
from .source_contracts import UPDATE_SUBJECT_TYPES, UpdateSourceContractPolicy
from .update import (
    CoreUpdateError,
    ensure_inside,
    installed_manifest,
    manifest_file_map,
    sha256_bytes,
)

_DISTRIBUTION_INDEX = "updates/processforge-update-index.yaml"


class UpdateRegistryReader:
    """Read current workplace update records without retaining document state."""

    def __init__(self, distribution_root: Path) -> None:
        """Bind update discovery to the selected Core distribution."""
        self.distribution_root = distribution_root
        self.documents = UpdateDocumentReader(distribution_root)
        self.packages = ProjectPackageCatalogReader(distribution_root)
        self.sites = UpdateSitePolicy()

    def _references(self, workplace_root: Path) -> WorkspacePathReferenceReader:
        return WorkspacePathReferenceReader(
            workplace_root, workplace_root, inputs=self.documents.inputs
        )

    def _installed_index(
        self, core_root: Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        entry = manifest_file_map(manifest).get(_DISTRIBUTION_INDEX)
        if entry is None:
            raise ValueError("installed Core does not own its update index")
        size = entry.get("size")
        if type(size) is not int or size < 0:
            raise ValueError("invalid installed Core update index size")

        try:
            path = ensure_inside(core_root, _DISTRIBUTION_INDEX)
            # Avoid allocating the declared size for a short or non-regular file.
            file_stat = path.stat()
            if not stat.S_ISREG(file_stat.st_mode) or size > file_stat.st_size:
                raise ValueError(
                    "installed Core update index differs from its manifest"
                )
            with path.open("rb") as stream:
                contents = stream.read(size + 1)
        except CoreUpdateError as error:
            raise ValueError(
                "installed Core update index is outside its root"
            ) from error
        except OSError as error:
            raise ValueError("cannot read installed Core update index") from error

        if len(contents) != size or sha256_bytes(contents) != entry["sha256"]:
            raise ValueError("installed Core update index differs from its manifest")
        return self.documents.text(contents.decode("utf-8"))

    def _distribution_entity(
        self, workplace: Path, selected_root: Path | None
    ) -> dict[str, Any] | None:
        """Use the operator's explicitly scoped bootstrap sites or the Core's own declaration."""
        core_root = selected_root or self.distribution_root
        try:
            manifest = installed_manifest(core_root)
        except CoreUpdateError as error:
            raise ValueError("invalid installed Core manifest") from error
        if selected_root is not None and manifest is None:
            raise ValueError("selected Core has no installed manifest")

        source_path = self.documents.source_registry(workplace)
        sites: list[dict[str, Any]] = []
        default_trust: dict[str, Any] = {}
        if source_path.is_file():
            registry = self.documents.yaml(source_path)
            checks = UpdateSourceContractPolicy().validate_registry(
                registry, source_path
            )
            if any(item.level == "FAIL" for item in checks):
                raise ValueError("invalid Workplace update source registry")
            defaults = registry.get("defaults", {})
            if not isinstance(defaults, dict):
                raise ValueError("invalid Workplace update source defaults")
            default_trust = {
                key: defaults[key]
                for key in (
                    "require_https",
                    "require_sha256_for_install",
                    "require_signature_for_install",
                )
                if key in defaults
            }
            for source in registry["sources"]:
                subjects = source.get("subjects")
                if isinstance(subjects, list) and any(
                    isinstance(subject, dict)
                    and subject.get("type") == "processforge_distribution"
                    and isinstance(subject.get("ids"), list)
                    and "processforge" in subject["ids"]
                    for subject in subjects
                ):
                    sites.append(source)
        if not sites:
            source_path = core_root / _DISTRIBUTION_INDEX
            if manifest is None:
                if not source_path.is_file():
                    return None
                index = self.documents.yaml(source_path)
            else:
                index = self._installed_index(core_root, manifest)
            product = index.get("product")
            if not isinstance(product, dict) or product.get("id") != "processforge":
                raise ValueError("invalid installed Core update index")
            sites = index.get("update_sites", [])

        if not isinstance(sites, list):
            raise ValueError("invalid installed Core update sites")
        for index_number, source in enumerate(sites):
            if not isinstance(source, dict) or not isinstance(
                source.get("trust", {}), dict
            ):
                raise ValueError("invalid Core update source trust settings")
            if default_trust:
                sites[index_number] = {
                    **source,
                    "trust": {**default_trust, **source.get("trust", {})},
                }

        version: object
        if manifest is None:
            # A source distribution has VERSION before release packaging adds its manifest.
            version = (
                (core_root / "VERSION").read_text(encoding="utf-8").removesuffix("\n")
            )
        else:
            version = manifest.get("version")
        if not isinstance(version, str) or not version:
            raise ValueError("installed Core version is missing")
        return {
            "type": "processforge_distribution",
            "id": "processforge",
            "scope": "global",
            "version": version,
            "manifest_path": source_path,
            "data": {"update_sites": sites},
        }

    def entities(
        self, workplace_root: Path, *, core_root: Path | None = None
    ) -> list[dict[str, Any]]:
        """Read update subjects under the Workplace package publication lock."""
        with package_read(workplace_root):
            return self._entities(workplace_root, core_root=core_root)

    def _entities(
        self, workplace_root: Path, *, core_root: Path | None
    ) -> list[dict[str, Any]]:
        manifest = workplace_root / "workplace.yaml"
        records: list[dict[str, Any]] = []
        seen: set[Path] = set()

        package_roots = self.packages.workplace_root_paths(
            manifest if manifest.is_file() else None
        )
        if not package_roots:
            package_roots = [
                self._references(workplace_root).path_resolution_to_path(
                    self._references(workplace_root).workplace_path_resolution(
                        workplace_root, "${PF_WORKPLACE}/packages"
                    )
                )
            ]
        for root in package_roots:
            for path in self.documents.manifest_candidates(
                root, ["*.yaml", "*.yml", "*/package.yaml", "*/package.yml"]
            ):
                if path in seen:
                    continue
                seen.add(path)
                data = self.documents.yaml(path)
                if not data.get("id"):
                    continue
                subject_type = str(data.get("type") or "knowledge_package")
                if subject_type not in UPDATE_SUBJECT_TYPES:
                    subject_type = "knowledge_package"
                records.append(
                    {
                        "type": subject_type,
                        "id": str(data.get("id")),
                        "scope": str(data.get("scope") or "global"),
                        "version": str(data.get("version") or ""),
                        "manifest_path": path,
                        "data": data,
                    }
                )

        distribution_root = (core_root or self.distribution_root).resolve()
        native = sys.modules.get("pf_native_control")
        managed_packs = {}
        if native is not None:
            owned = native.captured_core_files(distribution_root) or {}
            managed_packs = {
                data["id"]: (path, data)
                for path, data in official_pack_manifest_records(distribution_root)
                if (path.parent / native.OFFICIAL_PACK_RECEIPT).is_file()
                and path.relative_to(distribution_root).as_posix() not in owned
            }
        records = [
            record
            for record in records
            if record["type"] != "process_package" or record["id"] not in managed_packs
        ]
        for pack_id, (path, data) in managed_packs.items():
            records.append(
                {
                    "type": "process_package",
                    "id": pack_id,
                    "scope": "global",
                    "version": data["version"],
                    "manifest_path": path,
                    "data": data,
                    "managed_official_pack": True,
                }
            )

        process_root = self._references(workplace_root).path_resolution_to_path(
            self._references(workplace_root).workplace_path_resolution(
                workplace_root, "${PF_WORKPLACE}/processes"
            )
        )
        for path in self.documents.manifest_candidates(
            process_root, ["*.yaml", "*.yml"]
        ):
            data = self.documents.yaml(path)
            if data.get("id"):
                subject_type = str(data.get("type") or "process_definition")
                if subject_type not in UPDATE_SUBJECT_TYPES:
                    subject_type = "process_definition"
                records.append(
                    {
                        "type": subject_type,
                        "id": str(data.get("id")),
                        "scope": "global",
                        "version": str(data.get("version") or ""),
                        "manifest_path": path,
                        "data": data,
                    }
                )

        template_roots = self.documents.registry_paths(
            workplace_root, "templates.yaml", "template_roots"
        )
        if not template_roots:
            template_roots = [
                self._references(workplace_root).path_resolution_to_path(
                    self._references(workplace_root).workplace_path_resolution(
                        workplace_root, "${PF_TEMPLATES}"
                    )
                )
            ]
        for root in template_roots:
            for path in self.documents.manifest_candidates(
                root, ["*.yaml", "*.yml", "*/template.yaml", "*/template.yml"]
            ):
                data = self.documents.yaml(path)
                if data.get("id"):
                    subject_type = str(data.get("type") or "reusable_template")
                    if subject_type not in UPDATE_SUBJECT_TYPES:
                        subject_type = "reusable_template"
                    records.append(
                        {
                            "type": subject_type,
                            "id": str(data.get("id")),
                            "scope": str(data.get("scope") or "global"),
                            "version": str(data.get("version") or ""),
                            "manifest_path": path,
                            "data": data,
                        }
                    )

        platform_roots = self.documents.registry_paths(
            workplace_root, "platform-contract-roots.yaml", "platform_contract_roots"
        )
        if not platform_roots:
            platform_roots = [
                self._references(workplace_root).path_resolution_to_path(
                    self._references(workplace_root).workplace_path_resolution(
                        workplace_root, "${PF_PLATFORM_CONTRACTS}"
                    )
                ),
                self._references(workplace_root).path_resolution_to_path(
                    self._references(workplace_root).workplace_path_resolution(
                        workplace_root, "${PF_WORKPLACE}/platforms"
                    )
                ),
            ]
        for root in platform_roots:
            for path in self.documents.manifest_candidates(
                root,
                [
                    "*.yaml",
                    "*.yml",
                    "*/platform.yaml",
                    "*/platform.yml",
                    "*/platform-contract.yaml",
                    "*/platform-contract.yml",
                ],
            ):
                data = self.documents.yaml(path)
                if data.get("id") and data.get("type") == "platform_contract":
                    records.append(
                        {
                            "type": "platform_contract",
                            "id": str(data.get("id")),
                            "scope": "global",
                            "version": str(data.get("version") or ""),
                            "manifest_path": path,
                            "data": data,
                        }
                    )

        tools_path = workplace_root / "registries" / "tools.yaml"
        tools_data = self.documents.yaml(tools_path)
        for entry in (
            tools_data.get("tools", [])
            if isinstance(tools_data.get("tools"), list)
            else []
        ):
            if isinstance(entry, dict) and entry.get("id"):
                subject_type = str(entry.get("type") or "tool_definition")
                if subject_type not in UPDATE_SUBJECT_TYPES:
                    subject_type = "tool_definition"
                records.append(
                    {
                        "type": subject_type,
                        "id": str(entry.get("id")),
                        "scope": str(entry.get("scope") or "global"),
                        "version": str(entry.get("version") or ""),
                        "manifest_path": tools_path,
                        "data": entry,
                    }
                )

        mcp_path = workplace_root / "registries" / "mcp.yaml"
        mcp_data = self.documents.yaml(mcp_path)
        for entry in (
            mcp_data.get("mcp_servers", [])
            if isinstance(mcp_data.get("mcp_servers"), list)
            else []
        ):
            if isinstance(entry, dict) and entry.get("id"):
                records.append(
                    {
                        "type": "mcp_definition",
                        "id": str(entry.get("id")),
                        "scope": str(entry.get("scope") or "global"),
                        "version": str(entry.get("version") or ""),
                        "manifest_path": mcp_path,
                        "data": entry,
                    }
                )
        # Component manifests can declare their own sources, never the installed Core's.
        records = [record for record in records if not self.sites.core_subject(record)]
        distribution = self._distribution_entity(workplace_root, core_root)
        if distribution is not None:
            records.append(distribution)
        return records

    def overrides(self, workplace_root: Path) -> dict[str, dict[str, Any]]:
        """Index current and legacy override declarations by their site identity."""
        path = self.documents.overrides_path(workplace_root)
        data = self.documents.yaml(path)
        overrides = as_list(data.get("overrides"))
        result: dict[str, dict[str, Any]] = {}
        for item in overrides:
            if not isinstance(item, dict):
                continue
            key = item.get("site_id") if isinstance(item.get("site_id"), str) else None
            subject = as_dict(item.get("subject"))
            update_site_id = item.get("update_site_id") or item.get("source_id")
            if (
                not key
                and isinstance(update_site_id, str)
                and subject.get("type")
                and subject.get("id")
            ):
                key = self.sites.stable_key(
                    str(subject.get("type")), str(subject.get("id")), update_site_id
                )
            if not key and isinstance(item.get("subject_id"), str):
                key = str(item.get("subject_id"))
            if not key and subject.get("type") and subject.get("id"):
                key = f"{subject.get('type')}:{subject.get('id')}"
            if key:
                result[key] = item
        return result

    def installed_subjects(
        self, workplace_root: Path
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Read installed subject records indexed by their type and ID."""
        data = self.documents.yaml(self.documents.installed_registry(workplace_root))
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for subject in (
            data.get("subjects", []) if isinstance(data.get("subjects"), list) else []
        ):
            if (
                isinstance(subject, dict)
                and isinstance(subject.get("type"), str)
                and isinstance(subject.get("id"), str)
            ):
                result[(str(subject["type"]), str(subject["id"]))] = subject
        return result

    def install_path(self, workplace_root: Path, candidate: dict[str, Any]) -> Path:
        """Resolve the destination from the update policy or the installed subject."""
        policy = as_dict(candidate.get("update_policy"))
        install_path = policy.get("install_path")
        if isinstance(install_path, str) and install_path.strip():
            return self._references(workplace_root).path_resolution_to_path(
                self._references(workplace_root).workplace_path_resolution(
                    workplace_root, install_path
                )
            )
        installed = self.installed_subjects(workplace_root)
        subject = as_dict(candidate.get("subject"))
        installed_subject = installed.get(
            (str(subject.get("type")), str(subject.get("id"))), {}
        )
        if (
            isinstance(installed_subject.get("install_path"), str)
            and str(installed_subject["install_path"]).strip()
        ):
            return self._references(workplace_root).path_resolution_to_path(
                self._references(workplace_root).workplace_path_resolution(
                    workplace_root, str(installed_subject["install_path"])
                )
            )
        return (
            workplace_root / "packages" / safe_id(str(subject.get("id") or "package"))
        )

    def installed_versions(self, workplace_root: Path) -> dict[tuple[str, str], str]:
        """Return known nonempty versions for installed update subjects."""
        data = self.documents.yaml(self.documents.installed_registry(workplace_root))
        subjects = as_list(data.get("subjects"))
        result: dict[tuple[str, str], str] = {}
        for subject in subjects:
            if not isinstance(subject, dict):
                continue
            subject_type = subject.get("type")
            subject_id = subject.get("id")
            version = subject.get("version")
            if (
                isinstance(subject_type, str)
                and isinstance(subject_id, str)
                and isinstance(version, str)
                and version
            ):
                result[(subject_type, subject_id)] = version
        return result
