"""Require ready SQL execution storage before ordinary Work and worker writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..configuration import ConfigurationProvider
from ..database import DatabaseError
from ..executions.composition import select_execution_storage
from ..executions.model import ExecutionError
from ..project.configuration_inputs import ProjectConfigurationReader
from .contracts import MaintenanceError
from .storage_migration import StorageMigrationHost


@contextmanager
def _storage_readiness_errors() -> Iterator[None]:
    from ..diagnostics import refuse_project_write

    try:
        yield
    except (DatabaseError, ExecutionError, MaintenanceError):
        refuse_project_write()
        raise
    except OSError as error:
        refuse_project_write()
        raise MaintenanceError("storage_activity_unknown") from error


def preflight_existing_execution_storage(
    project_root: Path, workplace_root: Path | None
) -> None:
    """Check an existing store before admission and defer fresh initialization."""
    from .fresh_project import _receipt

    with _storage_readiness_errors():
        pending_initialization = _receipt(project_root) is not None
    if not pending_initialization:
        ensure_execution_storage_ready(project_root, workplace_root, initialize=False)


def ensure_execution_storage_ready(
    project_root: Path, workplace_root: Path | None, *, initialize: bool = True
) -> tuple[StorageMigrationHost | None, ConfigurationProvider]:
    """Map storage-boundary I/O failure without exposing private paths."""
    with _storage_readiness_errors():
        return _ensure_execution_storage_ready(
            project_root, workplace_root, initialize=initialize
        )


def _ensure_execution_storage_ready(
    project_root: Path, workplace_root: Path | None, *, initialize: bool = True
) -> tuple[StorageMigrationHost | None, ConfigurationProvider]:
    """Require SQL readiness; legacy migration is an explicit maintenance action.

    Read-only selection and explicit recovery may still inspect legacy storage.
    A deferred migration never authorizes an ordinary write or a new attempt.
    """
    provider = ProjectConfigurationReader().configuration_provider(
        project_root, workplace_root
    )
    snapshot = provider.snapshot()
    if snapshot.errors:
        raise MaintenanceError("storage_configuration_invalid")
    pinned = ConfigurationProvider.pinned(snapshot.config, errors=snapshot.errors)
    if initialize:
        from .fresh_project import initialize_project_storage

        initialize_project_storage(project_root, workplace_root, configuration=pinned)
    try:
        route = select_execution_storage(
            project_root, workplace_root, configuration=pinned
        )
    except (DatabaseError, ExecutionError) as error:
        raise MaintenanceError(error.code) from error
    if route.repository is None:
        from ..project.metadata import ProjectMetadataReader

        owner = ProjectMetadataReader(project_root).manifest().get("project")
        owner_id = owner.get("id") if isinstance(owner, dict) else None
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise MaintenanceError("project_identity_required")
        raise MaintenanceError("storage_migration_required")
    from ..project_journals import unified_layout

    if unified_layout(project_root):
        from ..composition import build_storage_migration_host
        from ..project_journals import expected_journal_id, open_journal

        context = build_storage_migration_host(
            project_root=project_root,
            workplace_root=workplace_root,
            device_config_path=None,
            configuration=pinned,
            _allow_fresh_repair=False,
        ).context
        journals = {
            target.kind: target
            for target in context.targets
            if target.scope == "project" and target.kind in {"events", "raw"}
        }
        with open_journal(
            route.repository.database,
            writable=False,
            expected={
                kind: expected_journal_id(context, target)
                for kind, target in journals.items()
            },
            legacy_path=journals["events"].target.with_suffix(".ndjson"),
        ):
            pass
    return None, pinned
