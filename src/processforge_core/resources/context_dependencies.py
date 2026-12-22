"""Live evidence for one read of the project package catalog."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..maintenance.package_publication import package_read
from ..project.context_read import _parse_snapshot_timestamp, _stale_marker_path
from ..project.metadata import ProjectMetadataReader
from ..project.snapshot import ProjectSnapshotReadService


class CatalogUnavailable(ValueError):
    """Refuse to supply a derived index with incomplete dependencies."""


@dataclass(frozen=True, slots=True)
class CatalogAccess:
    """Bind the owner's current decision and full context check to one request.

    The caller owns authorization and resource selection. A previous catalog
    cannot supply this evidence, even for an unchanged snapshot.
    """

    project_id: str
    project_root: Path
    source_root: Path
    distribution_root: Path | None
    workplace_manifest: Path | None
    policy_revision: str
    resource_revision: str
    allowed: bool
    check: dict[str, Any] = field(repr=False)
    workplace_roots: tuple[tuple[str, Path, str], ...]
    project_paths: tuple[Path, ...]

    @contextmanager
    def verified(
        self,
        project_root: Path,
        source_root: Path,
        distribution_root: Path | None,
        workplace_manifest: Path | None,
    ) -> Iterator[tuple[str, ...]]:
        """Check the owner's decision once and fence both hits and fresh builds."""
        if (
            self.allowed is not True
            or self.project_root != project_root
            or self.source_root != source_root
            or self.distribution_root != distribution_root
            or self.workplace_manifest != workplace_manifest
            or not all(
                isinstance(value, str) and value.strip()
                for value in (
                    self.project_id,
                    self.policy_revision,
                    self.resource_revision,
                )
            )
        ):
            raise CatalogUnavailable("catalog_access_unverified")
        check = self.check
        status = check.get("status")
        action = check.get("policy_action")
        resources = check.get("resource_readiness")
        execution = check.get("execution_readiness")
        if (
            (status, action)
            not in (
                ("fresh", "continue"),
                ("fresh_with_updates", "continue"),
                ("fresh_with_updates", "notify"),
            )
            or check.get("fresh") is not True
            or check.get("stale") is not False
            or check.get("broken") is not False
            or check.get("broken_refs") != []
            or check.get("stale_resources") != []
            or not isinstance(resources, dict)
            or resources.get("status") != "fresh"
            or resources.get("blockers") != []
            or not isinstance(execution, dict)
            or execution.get("status") != "ready"
            or execution.get("blockers") != []
        ):
            raise CatalogUnavailable("catalog_context_unverified")
        project = ProjectMetadataReader(project_root)
        snapshot = ProjectSnapshotReadService(project_root)
        path = snapshot.snapshot_path()
        raw = path.read_bytes()
        digest = "sha256:" + snapshot.digests.sha256_bytes(raw)
        saved = snapshot.documents.load_bytes(raw)
        meta = saved.get("snapshot")
        owner = saved.get("project")
        if (
            digest != check.get("snapshot_sha256")
            or not isinstance(meta, dict)
            or not meta.get("id")
            or meta["id"] != check.get("snapshot_id")
            or not isinstance(owner, dict)
            or owner.get("id") != self.project_id
        ):
            raise CatalogUnavailable("catalog_snapshot_mismatch")
        expires = _parse_snapshot_timestamp(meta.get("valid_until"))

        def check_freshness() -> None:
            if expires is None or expires <= datetime.now(timezone.utc):
                raise CatalogUnavailable("catalog_snapshot_expired")
            try:
                _stale_marker_path(project.flow_root()).stat()
            except FileNotFoundError:
                return
            raise CatalogUnavailable("catalog_snapshot_stale")

        check_freshness()
        yield (
            self.project_id,
            self.policy_revision,
            self.resource_revision,
            meta["id"],
            digest,
            str(status),
            str(action),
        )
        if path.read_bytes() != raw:
            raise CatalogUnavailable("catalog_snapshot_mismatch")
        check_freshness()


@contextmanager
def catalog_publications(*roots: Path | None) -> Iterator[tuple[tuple[Path, str], ...]]:
    """Fence both the live decision and all package reads in one generation."""
    with ExitStack() as stack:
        unique = dict.fromkeys(path.resolve() for path in roots if path is not None)
        yield tuple((root, stack.enter_context(package_read(root))) for root in unique)


@dataclass(frozen=True, slots=True)
class PackageCatalog:
    """Keep only one independent result, explicitly retained by the caller."""

    dependencies: tuple[object, ...] = field(repr=False)
    _records: dict[str, dict[str, Any]] = field(repr=False)

    def index(self) -> dict[str, dict[str, Any]]:
        """Give each consumer its own mutable projection, including nested values."""
        return deepcopy(self._records)
