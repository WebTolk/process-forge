"""Live presence records and exact selection, without attendance authority."""

from __future__ import annotations

import errno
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

    def _legacy_session_path(self, agent_id: str, session_id: str) -> Path:
        return (
            self.directory
            / safe_id(agent_id, "agent")
            / f"{safe_id(session_id, 'session')}.json"
        )

    def _exact(self, agent_id: str, session_id: str) -> dict[str, Any]:
        """Prefer the canonical record and verify identities at legacy locations."""
        canonical = self.path(agent_id, session_id)
        legacy = self._legacy_session_path(agent_id, session_id)
        for path in (canonical, legacy, self.legacy_path(agent_id)):
            try:
                item = read_session_json(path)
            except OSError as error:
                # Only the optional legacy filename embeds the opaque session ID.
                winerror = getattr(error, "winerror", None)
                if path == legacy and (
                    error.errno == errno.ENAMETOOLONG
                    or winerror == 206
                    or (winerror == 123 and len(path.name) > 255)
                ):
                    continue
                raise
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
                canonical = self.path(agent_id, session_id)
                legacy = self._legacy_session_path(agent_id, session_id)
                if path not in {canonical, legacy, self.legacy_path(agent_id)}:
                    continue
                key = (agent_id, session_id)
                is_canonical = path == canonical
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
            legacy = read_session_json(self.legacy_path(requested_agent_id))
            if (
                isinstance(legacy, dict)
                and legacy.get("agent_id") == requested_agent_id
                and (
                    not project_id or str(legacy.get("project_id") or "") == project_id
                )
            ):
                return legacy
        return {}
