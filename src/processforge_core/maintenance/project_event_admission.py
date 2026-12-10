"""Coordinate event journal and binding writers with the active admission lock."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..runtime.execution_admission_v2 import registry_file_lock
from .contracts import MaintenanceError
from .project_event_maintenance import PROJECT_EVENT_MAINTENANCE_BUSY, _intent
from .project_event_owner import project_event_binding_path


@contextmanager
def ordinary_storage_lock(
    path: Path, *, timeout_seconds: float = 30.0, stale_after_seconds: float = 300.0
) -> Iterator[None]:
    """Keep regular journal writers out of a contended maintenance phase."""

    def check_intent() -> None:
        intent = _intent(path.parent.parent)
        if intent.with_name(f".{intent.name}.lock").is_file():
            raise MaintenanceError(PROJECT_EVENT_MAINTENANCE_BUSY)

    with registry_file_lock(
        path,
        timeout_seconds=timeout_seconds,
        stale_after_seconds=stale_after_seconds,
        on_contention=check_intent if path.name == "storage-identity" else None,
    ):
        yield


@contextmanager
def project_event_binding_writer_guard(project_root: Path) -> Iterator[None]:
    """Acquire the established binding guard with native owner verification."""
    with ExitStack() as stack:
        try:
            path = project_event_binding_path(project_root)
            stack.enter_context(registry_file_lock(path))
        except SystemExit as error:
            if getattr(error, "registry_lock_reason", None) != "contention_timeout":
                raise
            raise MaintenanceError(PROJECT_EVENT_MAINTENANCE_BUSY) from error
        except OSError as error:
            raise MaintenanceError("storage_activity_unknown") from error
        yield
