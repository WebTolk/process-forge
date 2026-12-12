"""Workplace resource event journals: existing algorithms owned by Core."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

from processforge_core.agents.telemetry import TelemetryEventService
from processforge_core.common.clock import now_utc
from processforge_core.common.ids import safe_id
from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.history.store import History


class WorkplaceResourceEventJournal:
    """Record resource events in the selected Workplace journal."""

    def __init__(
        self, documents: YamlDocumentReader, telemetry: TelemetryEventService
    ) -> None:
        """Bind workspace resource event recording to the document reader."""
        self._documents = documents
        self._telemetry = telemetry

    def workplace_event(
        self, root: Path, event_type: str, *, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Build a workplace event with its manifest identity."""
        manifest = root / "workplace.yaml"
        workplace_id = safe_id(root.name or "workplace", "workplace")
        if manifest.is_file():
            data = self._documents.load(manifest)
            workplace = data.get("workplace") if isinstance(data, dict) else None
            if isinstance(workplace, dict) and workplace.get("id"):
                workplace_id = safe_id(str(workplace["id"]), "workplace")
        return {
            "schema_version": 1,
            "event_id": f"evt_{uuid.uuid4().hex}",
            "event_type": event_type,
            "source": "processforge.cli",
            "subject": workplace_id,
            "time": now_utc(),
            "correlation_id": f"workplace-init-{workplace_id}",
            "project": {"flow_root": "workplace", "project_id": workplace_id},
            "process": {
                "id": "workplace-initialization",
                "version": "1.0.0",
                "stage_id": None,
                "process_run_id": None,
            },
            "assignment": {"id": None, "path": None},
            "actor": {
                "type": "agent",
                "id": "processforge-cli",
                "role": "orchestrator",
            },
            "session": {"id": None},
            "data": payload or {},
            "severity": "info",
            "privacy": "private",
        }

    def append_workplace_event(
        self, root: Path, event_type: str, *, payload: dict[str, Any] | None = None
    ) -> Path:
        """Append the event to the workplace's durable history."""
        history = History(root, "workplace")
        event = self.workplace_event(root, event_type, payload=payload)
        history.append("resource", "", event, item_id=event["event_id"])
        return root / "runtime/pf-runtime-host/registry.sqlite3"

    def resource_management_event(
        self,
        *,
        scope: str,
        command: str,
        event_type: str,
        target: dict[str, Any],
        status: str,
        message: str,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        """Build an event describing a workplace resource change."""
        return {
            "schema_version": 1,
            "event_id": event_id or f"evt_{uuid.uuid4().hex}",
            "event_type": event_type,
            "occurred_at": now_utc(),
            "scope": scope,
            "source": {"command": command, "actor_type": "agent"},
            "target": target,
            "result": {"status": status, "message": message},
        }

    def append_workplace_resource_event(
        self, workplace_root: Path, event: dict[str, Any]
    ) -> Path:
        """Record a workplace resource event through its history owner."""
        history = History(workplace_root, "workplace")
        saved = history.append(
            "resource",
            "",
            self._telemetry.redact_telemetry_value(event),
            item_id=event.get("event_id") or None,
        )
        self.mark_search_index_dirty_after_resource_event(workplace_root, saved)
        return workplace_root / "runtime/pf-runtime-host/registry.sqlite3"

    def mark_search_index_dirty_after_resource_event(
        self, workplace_root: Path, event: dict[str, Any]
    ) -> None:
        """Invalidate affected search resources after a supported registry event."""
        result = (
            cast(dict[str, Any], event.get("result"))
            if isinstance(event.get("result"), dict)
            else {}
        )
        status = str(result.get("status") or "")
        if status in {"dry_run", "skipped", "passed", "failed"}:
            return
        from processforge_core.resources.index_maintenance import (
            WorkplaceIndexMaintenanceService,
        )

        source = event.get("source")
        target = event.get("target")
        if (
            isinstance(source, dict)
            and source.get("command") == "knowledge-add-batch"
            and isinstance(target, dict)
            and isinstance(target.get("package_id"), str)
            and target["package_id"]
            and isinstance(target.get("resource_id"), str)
            and target["resource_id"]
        ):
            WorkplaceIndexMaintenanceService(workplace_root).mark_dirty(
                reason=str(event.get("event_type") or "resource_event"),
                resource_ids=[f"{target['package_id']}:{target['resource_id']}"],
            )
        else:
            WorkplaceIndexMaintenanceService(workplace_root).mark_dirty(
                reason=str(event.get("event_type") or "resource_event")
            )
