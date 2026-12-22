"""Live project package discovery and its legacy public root representation."""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.values import as_list, list_value
from ..common.yaml_io import _parse_simple_yaml, yaml_error
from ..documents.reader import YamlDocumentReader
from ..process_catalog.official_read import OfficialProcessPackReader
from ..project.metadata import ProjectMetadataReader
from ..work.context_documents import ContextContractInputs
from .context_dependencies import (
    CatalogAccess,
    CatalogUnavailable,
    PackageCatalog,
    catalog_publications,
)
from .snapshot import WorkspacePathReferenceReader, _PackageRootResolution


def _checked_manifests(root: Path, *, required: bool) -> Iterator[Path]:
    """Preserve glob order without hiding directory enumeration failures."""
    try:
        entries = sorted(root.iterdir())
    except FileNotFoundError:
        if required:
            raise
        return
    for pattern in ("*.yaml", "*.yml"):
        yield from (path for path in entries if path.match(pattern))
    folders = [path for path in entries if stat.S_ISDIR(path.stat().st_mode)]
    for name in ("package.yaml", "package.yml"):
        for folder in folders:
            path = folder / name
            try:
                path.stat()
            except FileNotFoundError:
                continue
            yield path


@dataclass
class PackageRootResolution:
    """Report a package root's resolved path, status and warnings."""

    root_id: str
    original_path: str
    resolved_path: Path
    status: str
    warnings: list[str]
    fallback: bool = False
    entry: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProjectPackageCatalogReader:
    """Read the package roots and packages available to a project."""

    distribution_root: Path

    def root_from_entry(
        self, workplace_root: Path, entry: dict[str, Any]
    ) -> PackageRootResolution:
        """Resolve a workplace package root from a registry entry."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        root = paths.package_root_resolution_from_entry(workplace_root, entry)
        return self._public_root(root)

    def _public_root(self, root: _PackageRootResolution) -> PackageRootResolution:
        return PackageRootResolution(
            root_id=root.root_id,
            original_path=root.original_path,
            resolved_path=root.resolved_path,
            status=root.status,
            warnings=root.warnings,
            fallback=root.fallback,
            entry=root.entry,
        )

    def root_entries(self, workplace_root: Path) -> list[dict[str, Any]]:
        """Read package root entries from the workplace registry."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        return paths.package_root_entries(workplace_root)

    def resolve_root(
        self,
        workplace_root: Path,
        package_root_id: str | None = None,
        *,
        mode: str = "read",
    ) -> PackageRootResolution:
        """Resolve the package root with the requested identifier."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        return self._public_root(
            paths.resolve_package_root(workplace_root, package_root_id, mode=mode)
        )

    def path_candidates(self, root_path: Path, package_id: str) -> list[Path]:
        """Enumerate paths that may provide the requested knowledge package."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            root_path,
            root_path,
            inputs=ContextContractInputs(documents=documents),
        )
        return paths.package_path_candidates(root_path, package_id)

    def resolve_path(
        self,
        workplace_root: Path,
        package_id: str,
        package_root_id: str | None = None,
        *,
        mode: str = "read",
    ) -> tuple[PackageRootResolution, Path]:
        """Resolve the package path from its declaration and workspace scope."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        root, path = paths.resolve_package_path(
            workplace_root, package_id, package_root_id, mode=mode
        )
        return self._public_root(root), path

    def find_manifests(
        self, workplace_root: Path, package_id: str
    ) -> list[tuple[PackageRootResolution, Path]]:
        """Discover eligible package manifests beneath the selected roots."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        manifests = paths.find_workplace_package_manifests(workplace_root, package_id)
        public_roots: dict[int, PackageRootResolution] = {}
        public_manifests: list[tuple[PackageRootResolution, Path]] = []
        for root, path in manifests:
            identity = id(root)
            if identity not in public_roots:
                public_roots[identity] = self._public_root(root)
            public_manifests.append((public_roots[identity], path))
        return public_manifests

    def load_manifest(
        self,
        workplace_root: Path,
        package_id: str,
        package_root_id: str | None = None,
        *,
        mode: str = "read",
    ) -> tuple[Path, dict[str, Any], PackageRootResolution]:
        """Read and validate the package's manifest."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            inputs=ContextContractInputs(documents=documents),
        )
        path, data, root = paths.load_workplace_package_manifest(
            workplace_root, package_id, package_root_id, mode=mode
        )
        return path, data, self._public_root(root)

    def workplace_roots(
        self, workplace_manifest: Path | None, *, require_complete: bool = False
    ) -> list[PackageRootResolution]:
        """Resolve enabled workplace package roots from its manifest."""
        if not workplace_manifest or (
            not require_complete and not workplace_manifest.is_file()
        ):
            return []
        workplace_root = workplace_manifest.parent
        documents = YamlDocumentReader(_parse_simple_yaml)
        if require_complete:
            manifest = documents.load_bytes(workplace_manifest.read_bytes())
            if not manifest or yaml_error(manifest):
                raise CatalogUnavailable("catalog_workplace_unavailable")
        paths = WorkspacePathReferenceReader(
            workplace_root,
            workplace_root,
            workplace_manifest=workplace_manifest,
            inputs=ContextContractInputs(documents=documents),
        )
        return [
            self.root_from_entry(workplace_root, entry)
            for entry in paths.package_root_entries(
                workplace_root, require_complete=require_complete
            )
        ]

    def workplace_root_paths(self, workplace_manifest: Path | None) -> list[Path]:
        """Return the resolved paths of available workplace package roots."""
        return [root.resolved_path for root in self.workplace_roots(workplace_manifest)]

    def candidates(
        self,
        project_root: Path,
        distribution_root: Path | None,
        workplace_manifest: Path | None = None,
    ) -> list[Path]:
        """Enumerate knowledge packages visible to the project."""
        return list(
            self._candidates(
                project_root,
                distribution_root,
                workplace_manifest,
                self.workplace_roots(workplace_manifest),
            )
        )

    def _candidates(
        self,
        project_root: Path,
        distribution_root: Path | None,
        workplace_manifest: Path | None,
        workplace_roots: list[PackageRootResolution],
        *,
        access: CatalogAccess | None = None,
    ) -> dict[Path, str | None]:
        """Map each candidate to its expected ID when provided by a process pack."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        project = ProjectMetadataReader(project_root, documents=documents)
        flow_root = project.flow_root()
        checked = access is not None
        manifest = project.manifest()
        candidates = project.manifest_path_refs("packages", manifest=manifest)
        if access is not None:
            declared = manifest.get("project")
            if (
                yaml_error(manifest)
                or not isinstance(declared, dict)
                or declared.get("id") != access.project_id
            ):
                raise CatalogUnavailable("catalog_project_mismatch")
            selected = tuple(
                (root.root_id, root.resolved_path.resolve(), root.status)
                for root in workplace_roots
            )
            references = tuple(path.resolve() for path in candidates)
            if selected != access.workplace_roots or references != access.project_paths:
                raise CatalogUnavailable("catalog_selection_mismatch")
            candidates = list(references)
        roots: list[Path | None] = [
            flow_root / "packages",
            distribution_root / "packages" if distribution_root else None,
            (distribution_root or self.distribution_root)
            / "seeds"
            / "knowledge-packages",
        ]
        required = {
            item.resolved_path for item in workplace_roots if item.status == "available"
        }
        roots.extend(item.resolved_path for item in workplace_roots)
        for root in roots:
            if root and checked:
                candidates.extend(_checked_manifests(root, required=root in required))
            elif root and root.is_dir():
                candidates.extend(sorted(root.glob("*.yaml")))
                candidates.extend(sorted(root.glob("*.yml")))
                candidates.extend(sorted(root.glob("*/package.yaml")))
                candidates.extend(sorted(root.glob("*/package.yml")))
        unique: dict[Path, str | None] = dict.fromkeys(
            path.resolve() for path in candidates
        )
        packs = OfficialProcessPackReader(
            workplace_manifest,
            distribution_root=self.distribution_root,
            documents=documents,
        )
        records = packs.active_records(require_complete=checked)
        for process_pack_path, process_pack in records:
            provided_value = process_pack.get("provides")
            provided = provided_value if isinstance(provided_value, dict) else {}
            packages = provided.get("knowledge_packages", [])
            if checked and (
                (provided_value is not None and not isinstance(provided_value, dict))
                or not isinstance(packages, list)
                or any(
                    not isinstance(item, str) or not item or Path(item).name != item
                    for item in packages
                )
            ):
                raise CatalogUnavailable("catalog_provided_invalid")
            for package_id in as_list(packages):
                if not package_id:
                    continue
                package_path = (
                    process_pack_path.parent
                    / "knowledge-packages"
                    / f"{package_id}.yaml"
                )
                if checked or package_path.is_file():
                    resolved = package_path.resolve()
                    if checked and unique.get(resolved) not in (None, package_id):
                        raise CatalogUnavailable("catalog_provided_mismatch")
                    unique[resolved] = str(package_id)
        return unique

    def index(
        self,
        project_root: Path,
        distribution_root: Path | None,
        workplace_manifest: Path | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Index visible packages by their package identifiers."""
        documents = YamlDocumentReader(_parse_simple_yaml)
        roots = self.workplace_roots(workplace_manifest)
        paths = self._candidates(
            project_root, distribution_root, workplace_manifest, roots
        )
        return self._index(roots, ((path, documents.load(path)) for path in paths))

    def checked_index(
        self,
        project_root: Path,
        distribution_root: Path | None,
        workplace_manifest: Path | None = None,
        *,
        current: Callable[[], CatalogAccess],
        previous: PackageCatalog | None = None,
    ) -> PackageCatalog:
        """Reuse only an equivalent catalog after consulting the owner again.

        The normal snapshot builder still uses index(). Neither publication
        checks nor the caller's current access decision come from the cache.
        """
        workplace = workplace_manifest.parent if workplace_manifest else None
        with catalog_publications(
            workplace, self.distribution_root, distribution_root
        ) as generations:
            evidence = current()
            with evidence.verified(
                project_root,
                self.distribution_root,
                distribution_root,
                workplace_manifest,
            ) as access:
                return self._checked_catalog(evidence, generations, access, previous)

    def _checked_catalog(
        self,
        evidence: CatalogAccess,
        generations: tuple[tuple[Path, str], ...],
        access: tuple[str, ...],
        previous: PackageCatalog | None,
    ) -> PackageCatalog:
        project_root = evidence.project_root
        distribution_root = evidence.distribution_root
        workplace_manifest = evidence.workplace_manifest
        documents = YamlDocumentReader(_parse_simple_yaml)
        roots = self.workplace_roots(workplace_manifest, require_complete=True)
        if any(
            root.warnings or root.status not in {"available", "optional"}
            for root in roots
        ):
            raise CatalogUnavailable("catalog_root_unavailable")
        paths = self._candidates(
            project_root,
            distribution_root,
            workplace_manifest,
            roots,
            access=evidence,
        )
        captured = [(path, path.read_bytes()) for path in paths]
        dependencies = (
            project_root.resolve(),
            self.distribution_root.resolve(),
            distribution_root,
            workplace_manifest,
            generations,
            access,
            evidence.project_paths,
            tuple(
                (root.root_id, root.original_path, root.resolved_path, root.status)
                for root in roots
            ),
            tuple(
                (path, paths[path], hashlib.sha256(raw).digest())
                for path, raw in captured
            ),
        )
        if previous is not None and previous.dependencies == dependencies:
            return previous
        records = self._index(
            roots,
            ((path, documents.load_bytes(raw)) for path, raw in captured),
            required=paths,
        )
        return PackageCatalog(dependencies, records)

    @staticmethod
    def _index(
        workplace_roots: list[PackageRootResolution],
        manifests: Iterable[tuple[Path, dict[str, Any]]],
        *,
        required: dict[Path, str | None] | None = None,
    ) -> dict[str, dict[str, Any]]:
        index: dict[str, dict[str, Any]] = {}
        duplicates: dict[str, list[str]] = {}
        for path, data in manifests:
            package_id = data.get("id")
            if not package_id or yaml_error(data):
                if required is not None:
                    raise CatalogUnavailable("catalog_manifest_invalid")
                continue
            if required is not None and required[path] not in (None, package_id):
                raise CatalogUnavailable("catalog_provided_mismatch")
            record = dict(data)
            record["__manifest_path"] = path
            for root in workplace_roots:
                try:
                    path.relative_to(root.resolved_path)
                    record["__package_root_id"] = root.root_id
                    break
                except ValueError:
                    continue
            if str(package_id) in index:
                duplicates.setdefault(
                    str(package_id),
                    [index[str(package_id)]["__manifest_path"].as_posix()],
                ).append(path.as_posix())
            index[str(package_id)] = record
        if duplicates:
            index["__duplicates__"] = {"packages": duplicates}
        return index

    def dependencies(self, manifest: dict[str, Any]) -> list[str]:
        """Read the required package dependencies from the manifest."""
        dependencies = set(list_value(manifest.get("dependencies")))
        requires_value = manifest.get("requires")
        requires = requires_value if isinstance(requires_value, dict) else {}
        dependencies.update(list_value(requires.get("knowledge_packages")))
        return sorted(item for item in dependencies if item)
