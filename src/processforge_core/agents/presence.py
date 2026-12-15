"""Live presence records and exact selection, without attendance authority."""

from __future__ import annotations

import errno
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from processforge_core.agents.session_state import read_session_json
from processforge_core.common.ids import opaque_identity_digest, safe_id


@dataclass(frozen=True)
class AgentPresenceReader:
    """Read agent presence and current session records for one workplace."""

    workplace_root: Path

    @property
    def directory(self) -> Path:
        """Locate the workplace's agent presence records."""
        return self.workplace_root / "runtime" / "agent-presence"

    def legacy_path(self, agent_id: str) -> Path:
        """Locate the compatibility presence record for the agent."""
        return self.directory / f"{safe_id(agent_id, 'agent')}.json"

    def path(self, agent_id: str, session_id: str) -> Path:
        """Locate the presence record scoped to the agent and session."""
        return (
            self.directory
            / safe_id(agent_id, "agent")
            / f"session-{opaque_identity_digest(session_id)}.json"
        )

    def _locations(self, agent_id: str, session_id: str) -> tuple[Path, Path, Path]:
        """Order the canonical, legacy session and legacy agent locations."""
        canonical = self.path(agent_id, session_id)
        legacy = canonical.with_name(f"{safe_id(session_id, 'session')}.json")
        return canonical, legacy, self.legacy_path(agent_id)

    @staticmethod
    def _read_legacy(path: Path) -> dict[str, Any]:
        """A valid identifier may not be a usable legacy filename on this OS."""
        if os.name == "nt" and (
            os.path.isreserved(path.name)
            if hasattr(os.path, "isreserved")
            else path.is_reserved()
        ):
            return {}
        try:
            return read_session_json(path)
        except OSError as error:
            winerror = getattr(error, "winerror", None)
            if (
                error.errno == errno.ENAMETOOLONG
                or winerror == 206
                or (winerror == 123 and len(path.name) > 255)
            ):
                return {}
            raise

    def is_current(self, selected: dict[str, Any]) -> bool:
        """Recheck the full selection without scanning unrelated sessions."""
        if not selected:
            return False
        agent_id = str(selected.get("agent_id") or "")
        session_id = str(selected.get("session_id") or "")
        canonical, *legacy = self._locations(agent_id, session_id)
        current = read_session_json(canonical)
        if current or canonical.is_file():
            return current == selected
        return any(self._read_legacy(path) == selected for path in legacy)

    def _exact(self, agent_id: str, session_id: str) -> dict[str, Any]:
        """Prefer the canonical record and verify identities at legacy locations."""
        locations = self._locations(agent_id, session_id)
        for path in locations:
            item = (
                read_session_json(path)
                if path == locations[0]
                else self._read_legacy(path)
            )
            if (
                isinstance(item, dict)
                and item.get("agent_id") == agent_id
                and item.get("session_id") == session_id
            ):
                return item
        return {}

    def paths(self) -> list[Path]:
        """List present agent presence record files."""
        presence_dir = self.directory
        if not presence_dir.is_dir():
            return []
        return sorted([*presence_dir.glob("*.json"), *presence_dir.glob("*/*.json")])

    def records(self) -> list[dict[str, Any]]:
        """Read and deduplicate current and compatibility presence records."""
        rows: dict[tuple[str, str], tuple[bool, dict[str, Any]]] = {}
        for path in self.paths():
            item = read_session_json(path)
            if isinstance(item, dict) and item:
                agent_id, session_id = (
                    str(item.get("agent_id") or ""),
                    str(item.get("session_id") or ""),
                )
                locations = self._locations(agent_id, session_id)
                if path not in locations:
                    continue
                key = (agent_id, session_id)
                is_canonical = path == locations[0]
                if key not in rows or is_canonical:
                    rows[key] = (is_canonical, item)
        return [item for _canonical, item in rows.values()]

    def find(
        self,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Find a presence record matching the requested selectors."""
        requested_agent_id = (
            safe_id(agent_id, "agent") if agent_id is not None else None
        )
        requested_session_id = str(session_id) if session_id is not None else None
        if requested_agent_id is not None and requested_session_id is not None:
            item = self._exact(requested_agent_id, requested_session_id)
            if project_id and str(item.get("project_id") or "") != project_id:
                return {}
            return item
        matches: list[dict[str, Any]] = []
        for item in self.records():
            if (
                requested_agent_id is not None
                and item.get("agent_id") != requested_agent_id
            ):
                continue
            if (
                requested_session_id is not None
                and item.get("session_id") != requested_session_id
            ):
                continue
            if project_id and str(item.get("project_id") or "") != project_id:
                continue
            matches.append(item)
        if len(matches) == 1:
            return matches[0]
        if (
            not matches
            and requested_agent_id is not None
            and requested_session_id is None
        ):
            legacy = self._read_legacy(self.legacy_path(requested_agent_id))
            if (
                isinstance(legacy, dict)
                and legacy.get("agent_id") == requested_agent_id
                and (
                    not project_id or str(legacy.get("project_id") or "") == project_id
                )
            ):
                return legacy
        return {}
