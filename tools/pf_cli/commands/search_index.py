"""Execute the existing Search Index CLI operations."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from processforge_core.resources.index_maintenance import (
    IndexMaintenanceError,
    WorkplaceIndexMaintenanceService,
)
from processforge_core.resources.index_observation import IndexObservationService

if TYPE_CHECKING:
    from processforge_core.resources.local_search import ResourceSearchIndex


def _print_status(payload: dict[str, Any]) -> None:
    sqlite_info = (
        cast(dict[str, Any], payload.get("sqlite"))
        if isinstance(payload.get("sqlite"), dict)
        else {}
    )
    print(f"STATUS: {payload.get('status')}")
    print(f"GENERATION: {payload.get('generation') or 'none'}")
    print(f"SQLITE_VERSION: {sqlite_info.get('sqlite_version') or 'unknown'}")
    print(
        f"FTS5: {'available' if sqlite_info.get('fts5_available') else 'unavailable'}"
    )
    print(f"RESOURCES: {payload.get('resource_count')}")
    print(f"DOCUMENTS: {payload.get('document_count')}")
    print(f"STALE_RESOURCES: {payload.get('stale_resource_count')}")
    print(f"FAILED_FILES: {payload.get('failed_file_count')}")
    print(
        f"LAST_SUCCESSFUL_REFRESH: {payload.get('last_successful_refresh') or 'none'}"
    )
    print(
        f"LAST_FULL_RECONCILIATION: {payload.get('last_full_reconciliation') or 'none'}"
    )
    if payload.get("error"):
        print(f"ERROR: {payload.get('error')}")
    if payload.get("path"):
        print(f"INDEX: {payload.get('path')}")


class SearchIndexStatusCommand:
    """Adapt the published status operation."""

    def __init__(
        self,
        *,
        index_factory: Callable[[Path, dict[str, Any], Path], ResourceSearchIndex],
        snapshot_reader: Callable[[Path, Path], tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        """Bind the context reader and read-only index status service."""
        self._index_factory = index_factory
        self._snapshot_reader = snapshot_reader

    def execute(self, args: argparse.Namespace) -> int:
        """Report index status for the selected project and workplace."""
        project_root = Path(args.project_root).expanduser().resolve()
        workplace_root = Path(args.workplace).expanduser().resolve()
        _context, snapshot = self._snapshot_reader(project_root, workplace_root)
        status = IndexObservationService(workplace_root).observe_status(
            lambda: self._index_factory(project_root, snapshot, workplace_root).status(
                verify_files=bool(getattr(args, "verify_files", False))
            )
        )
        _print_status(status)
        return 1 if status.get("status") == "degraded" else 0


class SearchIndexRefreshCommand:
    """Adapt the published refresh operation."""

    def __init__(
        self,
        *,
        index_factory: Callable[[Path, dict[str, Any], Path], ResourceSearchIndex],
        snapshot_reader: Callable[[Path, Path], tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        """Bind the context reader and incremental index refresh service."""
        self._index_factory = index_factory
        self._snapshot_reader = snapshot_reader

    def execute(self, args: argparse.Namespace) -> int:
        """Refresh the index using a current project context."""
        project_root = Path(args.project_root).expanduser().resolve()
        workplace_root = Path(args.workplace).expanduser().resolve()
        context, snapshot = self._snapshot_reader(project_root, workplace_root)
        if str(context.get("status") or "") not in {"fresh", "fresh_with_updates"}:
            print(f"FAIL: project context is not fresh: {context.get('status')}")
            return 1
        try:
            result = WorkplaceIndexMaintenanceService(
                workplace_root, backend_factory=self._index_factory
            ).run_scoped(project_root, snapshot, operation="refresh")
        except IndexMaintenanceError as error:
            print(f"FAIL: {error.code}")
            return 1
        print(f"REFRESHED: {result.get('generation')}")
        print(f"RESOURCES: {result.get('resources')}")
        print(f"DOCUMENTS: {result.get('indexed')}")
        return 0


class SearchIndexRebuildCommand:
    """Adapt the published rebuild operation."""

    def __init__(
        self,
        *,
        index_factory: Callable[[Path, dict[str, Any], Path], ResourceSearchIndex],
        snapshot_reader: Callable[[Path, Path], tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        """Bind the context reader and index rebuild service."""
        self._index_factory = index_factory
        self._snapshot_reader = snapshot_reader

    def execute(self, args: argparse.Namespace) -> int:
        """Rebuild the index using a current project context."""
        project_root = Path(args.project_root).expanduser().resolve()
        workplace_root = Path(args.workplace).expanduser().resolve()
        context, snapshot = self._snapshot_reader(project_root, workplace_root)
        if str(context.get("status") or "") not in {"fresh", "fresh_with_updates"}:
            print(f"FAIL: project context is not fresh: {context.get('status')}")
            return 1
        try:
            result = WorkplaceIndexMaintenanceService(
                workplace_root, backend_factory=self._index_factory
            ).run_scoped(project_root, snapshot, operation="rebuild")
        except IndexMaintenanceError as error:
            print(f"FAIL: {error.code}")
            return 1
        print(f"REBUILT: {result.get('generation')}")
        print(f"RESOURCES: {result.get('resources')}")
        print(f"DOCUMENTS: {result.get('indexed')}")
        return 0


class SearchIndexDoctorCommand:
    """Adapt the published doctor operation."""

    def __init__(
        self,
        *,
        index_factory: Callable[[Path, dict[str, Any], Path], ResourceSearchIndex],
        snapshot_reader: Callable[[Path, Path], tuple[dict[str, Any], dict[str, Any]]],
        doctor_formatter: Callable[[dict[str, Any], dict[str, Any]], int],
    ) -> None:
        """Bind the read-only index observations and diagnostic formatter."""
        self._index_factory = index_factory
        self._snapshot_reader = snapshot_reader
        self._doctor_formatter = doctor_formatter

    def execute(self, args: argparse.Namespace) -> int:
        """Report search index diagnostics without refreshing its contents."""
        project_root = Path(args.project_root).expanduser().resolve()
        workplace_root = Path(args.workplace).expanduser().resolve()
        context, snapshot = self._snapshot_reader(project_root, workplace_root)
        status = IndexObservationService(workplace_root).observe_status(
            lambda: self._index_factory(project_root, snapshot, workplace_root).status()
        )
        return self._doctor_formatter(status, context)


class SearchIndexTickCommand:
    """Adapt the published tick operation."""

    def __init__(
        self,
        *,
        index_factory: Callable[[Path, dict[str, Any], Path], ResourceSearchIndex],
        snapshot_reader: Callable[[Path, Path], tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        """Bind the context reader and index maintenance service."""
        self._index_factory = index_factory
        self._snapshot_reader = snapshot_reader

    def execute(self, args: argparse.Namespace) -> int:
        """Process pending index maintenance using a current project context."""
        project_root = Path(args.project_root).expanduser().resolve()
        workplace_root = Path(args.workplace).expanduser().resolve()
        context, snapshot = self._snapshot_reader(project_root, workplace_root)
        if str(context.get("status") or "") not in {"fresh", "fresh_with_updates"}:
            print(f"FAIL: project context is not fresh: {context.get('status')}")
            return 1
        try:
            payload = WorkplaceIndexMaintenanceService(
                workplace_root, backend_factory=self._index_factory
            ).run_scoped(
                project_root,
                snapshot,
                operation="tick",
                verify_files=not bool(getattr(args, "skip_file_verify", False)),
            )
        except IndexMaintenanceError as error:
            print(f"FAIL: {error.code}")
            return 1
        print(f"ACTION: {payload.get('action')}")
        after = (
            cast(dict[str, Any], payload.get("after"))
            if isinstance(payload.get("after"), dict)
            else {}
        )
        print(f"STATUS: {after.get('status')}")
        print(f"GENERATION: {after.get('generation') or 'none'}")
        print(f"DOCUMENTS: {after.get('document_count')}")
        if after.get("error"):
            print(f"ERROR: {after.get('error')}")
        return 0 if after.get("status") == "fresh" else 1
