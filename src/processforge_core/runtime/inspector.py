"""Project-scoped observation state owned by the automatic Runtime Inspector."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..prepared.inspector_capture import InspectorCaptureMemo
from ..work.inspector_runs import InspectorRunDiscovery


class InspectorObservations:
    """Discover active runs and read their captured execution evidence."""

    def __init__(self) -> None:
        """Bind Runtime inspection to run discovery and attempt capture readers."""
        self._runs = InspectorRunDiscovery()
        self._capture = InspectorCaptureMemo()

    def active_run_ids(self, project_root: Path) -> list[str]:
        """List the active project runs visible to the inspector."""
        return self._runs.active_run_ids(project_root)

    def captured(
        self,
        project_root: Path,
        task: dict[str, Any],
        state: dict[str, Any],
        *,
        run_id: str,
    ) -> bool:
        """Read captured output for the selected worker attempt."""
        return self._capture.read(project_root, task, state, run_id=run_id) is not None
