"""Live project metadata reads through concrete Core document infrastructure."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..common.ids import safe_id
from ..common.yaml_io import _parse_simple_yaml
from ..documents.reader import YamlDocumentReader

PROJECT_FLOW_ROOT = ".pf"


def declared_workplace_id(manifest: Path) -> str | None:
    """Read the explicit identifier from a workplace manifest."""
    return read_workplace_identity(manifest)[1]


def read_workplace_identity(manifest: Path) -> tuple[bool, str | None]:
    """Distinguish a missing optional manifest from a read without an ID."""
    if not manifest.is_file():
        return False, None
    document = YamlDocumentReader(_parse_simple_yaml).load_bytes(manifest.read_bytes())
    section = document.get("workplace")
    owner = section.get("id") if isinstance(section, dict) else document.get("id")
    return True, owner if isinstance(owner, str) and owner.strip() else None


@dataclass(frozen=True)
class ProjectMetadataReader:
    """Read project metadata and resolve its file references."""

    project_root: Path
    documents: YamlDocumentReader = field(
        default_factory=lambda: YamlDocumentReader(_parse_simple_yaml),
    )

    def flow_root(self, *, prefer_pf: bool = True) -> Path:
        """Locate the project's canonical flow directory."""
        return self.project_root / PROJECT_FLOW_ROOT

    def manifest(self) -> dict[str, Any]:
        """Read the project's ProcessForge manifest."""
        return self.documents.load(self.flow_root() / "process-forge.yaml")

    def resolve_reference(self, value: str) -> Path:
        """Resolve a project metadata path reference."""
        path = Path(value)
        if path.is_absolute():
            return path
        return (self.flow_root() / path).resolve()

    def manifest_path_refs(
        self, key: str, *, manifest: dict[str, Any] | None = None
    ) -> list[Path]:
        """Resolve references from the caller's checked document or a live read."""
        data = self.manifest() if manifest is None else manifest
        refs = data.get(key) if isinstance(data, dict) else None
        paths: list[Path] = []
        if not isinstance(refs, list):
            return paths
        for item in refs:
            if isinstance(item, dict) and item.get("path"):
                paths.append(self.resolve_reference(str(item["path"])))
        return paths

    def project_id(self) -> str:
        """Read the configured project identifier."""
        data = self.manifest()
        project = data.get("project") if isinstance(data, dict) else None
        if isinstance(project, dict) and project.get("id"):
            return str(project["id"])
        return safe_id(self.project_root.name, "project")

    def workplace_manifest(self) -> Path | None:
        """Resolve the workplace manifest from the project's local metadata."""
        local_config = self.flow_root() / "process-forge.local.yaml"
        if not local_config.is_file():
            return None
        data = self.documents.load(local_config)
        workplace = data.get("workplace") if isinstance(data, dict) else {}
        manifest = workplace.get("manifest") if isinstance(workplace, dict) else None
        if not manifest:
            return None
        path = Path(str(manifest)).expanduser()
        if path.is_absolute():
            return path
        project_path = (self.project_root / path).resolve()
        if project_path.is_file():
            return project_path
        # Older local configurations stored paths relative to their own directory.
        config_path = self.resolve_reference(str(path))
        return config_path if config_path.is_file() else project_path
