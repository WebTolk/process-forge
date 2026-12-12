"""Project coordination mode read model with an explicit snapshot dependency."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..ports import ProjectSnapshotReadPort


def required_forge_blocker(
    *, director_required: bool, director_available: bool, office_exists: bool
) -> str | None:
    """Identify a required Forge whose Workplace cannot coordinate this project."""
    if director_required and not (director_available and office_exists):
        return "forge_runtime_required_but_unavailable"
    return None


@dataclass(frozen=True)
class GarageModeService:
    """Determine Garage mode from the context and selected session."""

    project_root: Path
    workplace_root: Path
    snapshots: ProjectSnapshotReadPort = field(kw_only=True, repr=False, compare=False)

    def status(
        self, *, snapshot: dict[str, Any] | None = None, session_id: str = ""
    ) -> dict[str, Any]:
        """Report the effective project operating mode and selection."""
        snapshot = snapshot or self.snapshots.load()
        coordination_value = snapshot.get("workplace_coordination")
        coordination = (
            coordination_value if isinstance(coordination_value, dict) else {}
        )
        effective_mode = str(coordination.get("effective_mode") or "simple")
        director_required = bool(
            coordination.get("director_required", effective_mode == "organized")
        )
        mode = (
            "forge" if effective_mode == "organized" or director_required else "garage"
        )
        blockers: list[dict[str, str]] = []
        director_available = bool(coordination.get("director_available_at_workplace"))
        office_exists = bool(coordination.get("director_office_exists"))
        blocker = required_forge_blocker(
            director_required=director_required,
            director_available=(
                director_available
                or "director_available_at_workplace" not in coordination
            ),
            office_exists=office_exists,
        )
        if blocker:
            blockers.append(
                {
                    "code": blocker,
                    "message": "Project coordination requires Forge/Director runtime, but required runtime infrastructure is unavailable.",
                }
            )
        return {
            "mode": mode,
            "source": "project_coordination",
            "coordination": {
                "effective_mode": effective_mode,
                "director_required": director_required,
                "director_available_at_workplace": director_available,
                "director_office_exists": office_exists,
            },
            "session": {"status": "bound", "id": session_id}
            if session_id
            else {"status": "absent"},
            "blockers": blockers,
        }
