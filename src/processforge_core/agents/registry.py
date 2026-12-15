"""Store Workplace agent registrations and append agent ledger events."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.common.clock import now_utc
from processforge_core.common.yaml_io import (
    _parse_simple_yaml,
    write_yaml_file,
    yaml_error,
)
from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.history.store import History


@dataclass(frozen=True)
class AgentWorkplaceRegistry:
    """Read and persist agent registry and ledger records for a workplace."""

    documents: YamlDocumentReader = field(
        default_factory=lambda: YamlDocumentReader(_parse_simple_yaml),
    )

    def workplace_agent_registry_path(self, workplace_root: Path) -> Path:
        """Locate the workplace's agent registry."""
        return workplace_root / "registries" / "agents.yaml"

    def workplace_agent_ledger_path(self, workplace_root: Path) -> Path:
        """Locate the Agent Ledger state document within the workplace."""
        return workplace_root / "runtime" / "agent-ledger" / "sessions.ndjson"

    def workplace_agent_presence_dir(self, workplace_root: Path) -> Path:
        """Locate the workplace's agent presence directory."""
        return AgentPresenceReader(workplace_root).directory

    def workplace_agent_leases_dir(self, workplace_root: Path) -> Path:
        """Locate the workplace's agent lease directory."""
        return workplace_root / "runtime" / "agent-leases"

    def ensure_agent_workplace_dirs(self, workplace_root: Path) -> None:
        """Create the state directories used by the agent registry."""
        for path in [
            workplace_root / "registries",
            workplace_root / "runtime" / "agent-ledger",
            self.workplace_agent_presence_dir(workplace_root),
            self.workplace_agent_leases_dir(workplace_root),
        ]:
            path.mkdir(parents=True, exist_ok=True)

    def load_agent_registry(self, workplace_root: Path) -> dict[str, Any]:
        """Read the workplace agent registry document."""
        path = self.workplace_agent_registry_path(workplace_root)
        data = self.documents.load(path)
        if yaml_error(data) or not data:
            return {"schema_version": 1, "agents": []}
        data.setdefault("schema_version", 1)
        data.setdefault("agents", [])
        return data

    def save_agent_registry(self, workplace_root: Path, data: dict[str, Any]) -> None:
        """Persist agent registry records to the workplace."""
        self.ensure_agent_workplace_dirs(workplace_root)
        write_yaml_file(self.workplace_agent_registry_path(workplace_root), data)

    def append_agent_ledger_event(
        self,
        workplace_root: Path,
        payload: dict[str, Any],
        *,
        item_id: str | None = None,
    ) -> None:
        """Append an agent lifecycle event to the workplace ledger."""
        self.ensure_agent_workplace_dirs(workplace_root)
        payload.setdefault("schema_version", 1)
        payload.setdefault("recorded_at", now_utc())
        History(workplace_root, "workplace").append(
            "ledger", "", payload, item_id=item_id
        )

    def agent_heartbeat_recorded(
        self,
        workplace_root: Path,
        presence: dict[str, Any],
        *,
        now: str,
        task_id: str | None,
    ) -> bool:
        """Acknowledge a repeat only for the same, already recorded session tick."""
        if (
            presence.get("status") != "online"
            or presence.get("last_seen_at") != now
            or (task_id and task_id != presence.get("task_id"))
        ):
            return False
        heartbeat_id = presence.get("heartbeat_id")
        if not isinstance(heartbeat_id, str):
            return False
        history = History(workplace_root, "workplace")
        with history.connection() as connection:
            row = (
                history.find(connection, "ledger", "", heartbeat_id)
                if connection is not None
                else None
            )
        if row is None:
            return False
        event = row[1]
        return (
            event.get("event") == "agent.heartbeat"
            and event.get("recorded_at") == presence.get("last_seen_at")
            and all(
                event.get(field) == presence.get(field)
                for field in ("agent_id", "session_id", "project_id", "task_id")
            )
        )
