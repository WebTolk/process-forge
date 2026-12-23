"""Read persisted chat transcripts and their session metadata."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from processforge_core.common.ids import opaque_identity_digest, safe_id
from processforge_core.common.ndjson import NdjsonReader
from processforge_core.history.store import History
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.project.configuration_inputs import (
    project_operation_configuration,
)


@dataclass(frozen=True)
class ChatTranscriptReader:
    """Read exact-session history and its supported legacy formats."""

    project_root: Path
    documents: NdjsonReader = field(default_factory=NdjsonReader)
    workplace: Path | None = None

    def _history(self) -> History:
        workplace, configuration = project_operation_configuration(self.project_root)
        if self.workplace is not None and self.workplace != workplace:
            return History(self.project_root, "project", self.workplace)
        return History(self.project_root, "project", workplace, configuration)

    @property
    def directory(self) -> Path:
        """Locate the project chat transcript storage directory."""
        return self.project_root / ".pf" / "runtime" / "chat" / "transcripts"

    def path(self, session_id: str) -> Path:
        """Locate the current portable file path for a chat session."""
        return self.directory / f"session-{opaque_identity_digest(session_id)}.ndjson"

    def legacy_path(self, session_id: str) -> Path:
        """Locate the compatibility transcript file for a chat session."""
        return self.directory / f"{safe_id(session_id, 'session')}.ndjson"

    def require_imported(self, session_id: str) -> None:
        """Require migration of legacy transcript input before SQL writes."""
        if self.path(session_id).exists() or self.legacy_path(session_id).exists():
            raise MaintenanceError("history_migration_required")

    def messages(self, session_id: str) -> list[dict[str, Any]]:
        """Read the selected chat session's stored messages."""
        with self._history().connection() as con:
            if con is not None:
                self.require_imported(session_id)
                rows = con.execute(
                    "SELECT record FROM history_records WHERE kind='chat' AND stream=? ORDER BY position",
                    (session_id,),
                )
                return [json.loads(row[0]) for row in rows]
        return self._legacy_messages(session_id)

    def assistant_candidates(
        self, session_id: str, turn: str, content: str
    ) -> Iterator[dict[str, Any]]:
        """Read assistant candidates recorded for the selected chat session."""
        with self._history().connection() as con:
            if con is not None:
                self.require_imported(session_id)
                query = "SELECT record FROM history_records WHERE kind='chat' AND stream=? AND role='assistant' AND content_hash=?"
                params = (session_id, opaque_identity_digest(content))
                for row in con.execute(
                    query + (" AND turn=?" if turn else ""),
                    (*params, turn) if turn else params,
                ):
                    yield json.loads(row[0])
                return
        yield from self._legacy_messages(session_id)

    def _legacy_messages(self, session_id: str) -> list[dict[str, Any]]:
        transcript = self.path(session_id)
        messages: list[dict[str, Any]] = []
        seen: set[str] = set()
        for path in (self.legacy_path(session_id), transcript):
            for _line_number, data, error in self.documents.read(path):
                if (
                    error is None
                    and isinstance(data, dict)
                    and data.get("session_id") == session_id
                ):
                    message_id = str(data.get("message_id") or "")
                    if message_id and message_id in seen:
                        continue
                    if message_id:
                        seen.add(message_id)
                    messages.append(data)
        return messages

    def page(
        self,
        session_id: str,
        roles: set[str],
        boundary: str,
        limit: int,
        *,
        excerpt_limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Read a transcript page, optionally projecting only bounded public fields.

        An excerpt limit of zero selects metadata without loading message bodies.
        Limited reads require SQL history and never enter the legacy file reader.
        """
        if excerpt_limit is not None and not 0 <= excerpt_limit <= 512:
            raise ValueError("invalid_chat_excerpt_limit")
        with self._history().connection() as con:
            if con is not None:
                self.require_imported(session_id)
                condition = "kind='chat' AND stream=?"
                params: list[Any] = [session_id]
                if roles:
                    condition += " AND role IN (" + ",".join("?" for _ in roles) + ")"
                    params.extend(sorted(roles))
                # Both statements use fixed predicates and bind all filters.
                if boundary:
                    match = con.execute(
                        "SELECT position FROM history_records WHERE "  # nosec B608
                        + condition
                        + " AND item_id=?",
                        (*params, boundary),
                    ).fetchone()
                    if match is None:
                        raise KeyError("invalid_cursor")
                    condition += " AND position<?"
                    params.append(match[0])
                projection = "record"
                if excerpt_limit is not None:
                    body = "NULL"
                    if excerpt_limit:
                        body = (
                            "CASE WHEN role IN ('user','assistant') "
                            "AND length(json_extract(record,'$.message.content'))<=? "
                            "THEN json_extract(record,'$.message.content') END"
                        )
                        params.insert(0, excerpt_limit)
                    projection = (
                        "json_object('message_id',item_id,'session_id',stream,"
                        "'turn_id',turn,'timestamp',json_extract(record,'$.timestamp'),"
                        "'participant_id',json_extract(record,'$.participant.id'),"
                        "'source_kind',json_extract(record,'$.source.kind'),"
                        "'assignment_id',json_extract(record,'$.assignment.id'),"
                        "'role',role,'content'," + body + ")"
                    )
                rows = con.execute(
                    "SELECT "  # nosec B608 - fixed projections, bound filters
                    + projection
                    + " FROM history_records WHERE "
                    + condition
                    + " ORDER BY position DESC LIMIT ?",
                    (*params, limit + 1),
                ).fetchall()
                page = [json.loads(row[0]) for row in reversed(rows[:limit])]
                return page, (page[0]["message_id"] if len(rows) > limit else None)
        if excerpt_limit is not None:
            raise MaintenanceError("history_migration_required")
        messages = [
            row
            for row in self._legacy_messages(session_id)
            if not roles or (row.get("message") or {}).get("role") in roles
        ]
        if boundary:
            for index, row in enumerate(messages):
                if row.get("message_id") == boundary:
                    messages = messages[:index]
                    break
            else:
                raise KeyError("invalid_cursor")
        page = messages[-limit:]
        return page, (page[0]["message_id"] if len(messages) > limit else None)

    def validate_rows(self) -> Iterator[tuple[str, Any, str | None]]:
        """Validate persisted chat records and report structural issues."""
        with self._history().connection() as con:
            if con is not None:
                if next(self.directory.glob("*.ndjson"), None) is not None:
                    yield "chat", None, "history_migration_required"
                for seq, payload in con.execute(
                    "SELECT seq,record FROM history_records WHERE kind='chat' ORDER BY seq"
                ):
                    try:
                        record = json.loads(payload)
                    except (TypeError, ValueError):
                        yield f"chat/{seq}", None, "invalid JSON"
                    else:
                        yield f"chat/{seq}", record, None
                return
        for path in sorted(self.directory.glob("*.ndjson")):
            for line, record, error in self.documents.read(path):
                yield (
                    f"{path.relative_to(self.project_root).as_posix()}:{line}",
                    record,
                    error,
                )
