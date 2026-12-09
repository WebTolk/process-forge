"""Persist private chat messages and publish their corresponding process events."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

from ..agents.process_events import ProcessEventRecorder
from ..common.clock import now_utc
from ..common.ids import opaque_identity_digest
from ..common.paths import rel
from ..history.store import History
from ..project.configuration_inputs import project_operation_configuration
from .export import ChatExportService
from .transcripts import ChatTranscriptReader


class ChatTranscriptWriter:
    def __init__(
        self,
        *,
        events: ProcessEventRecorder | None = None,
        exports: ChatExportService | None = None,
    ) -> None:
        self.events = events if events is not None else ProcessEventRecorder()
        self.exports = exports if exports is not None else ChatExportService()

    def append_chat_message(
        self,
        project_root: Path,
        *,
        session_id: str,
        participant_id: str,
        participant_role: str,
        message_role: str,
        content: str,
        participant_type: str | None = None,
        turn_id: str | None = None,
        parent_message_id: str | None = None,
        source_kind: str = "manual_capture",
        process_id: str | None = None,
        stage_id: str | None = None,
        assignment_id_value: str | None = None,
        include_event_content: bool = False,
        message_id: str | None = None,
        event_id: str | None = None,
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        workplace, configuration = project_operation_configuration(project_root)
        history = History(project_root, "project", workplace, configuration)
        key = message_id or f"msg_{uuid.uuid4().hex}"
        imported = False
        with history.connection(write=True) as con:
            assert con is not None
            ChatTranscriptReader(project_root).require_imported(session_id)
            database = Path(con.execute("PRAGMA database_list").fetchone()[2])
            path = rel(database, project_root)
            existing = history.find(con, "chat", session_id, key)
            if existing is None:
                text, redaction = self.exports.redact_chat_content(content)
                position = history.next_position(con, "chat", session_id)
                record: dict[str, Any] = {
                    "schema_version": 1,
                    "message_id": key,
                    "session_id": session_id,
                    "turn_id": turn_id or f"turn_{position}",
                    "parent_message_id": parent_message_id,
                    "timestamp": now_utc(),
                    "participant": self.exports.chat_participant(
                        participant_id, participant_role, participant_type
                    ),
                    "message": {
                        "role": message_role,
                        "content_type": "text/markdown",
                        "content": text,
                        "content_hash": "sha256:" + opaque_identity_digest(text),
                        "redaction": redaction,
                    },
                    "source": {
                        "kind": source_kind,
                        "hook_event": None,
                        "transcript_path": path,
                    },
                    "process": {"id": process_id, "stage_id": stage_id},
                    "assignment": {"id": assignment_id_value},
                }
                history.insert(
                    con, "chat", session_id, record, item_id=key, position=position
                )
            else:
                position, record = existing
                imported = (
                    con.execute(
                        "SELECT 1 FROM history_records r JOIN history_source_lines s ON s.seq=r.seq "
                        "WHERE r.kind='chat' AND r.stream=? AND r.item_id=? LIMIT 1",
                        (session_id, key),
                    ).fetchone()
                    is not None
                )
                if imported and not event_id:
                    return database, record, {}
        raw_body = record.get("message")
        body = raw_body if isinstance(raw_body, dict) else {}
        participant = record.get("participant")
        if not isinstance(participant, dict):
            participant = (
                {}
                if imported
                else self.exports.chat_participant(
                    participant_id, participant_role, participant_type
                )
            )
        redaction = body.get("redaction", "none")
        content_hash = body.get("content_hash")
        if not imported and not content_hash:
            content_hash = "sha256:" + opaque_identity_digest(body["content"])
        message = {
            "role": body.get("role"),
            "content_hash": content_hash,
            "redaction": redaction,
            "content_ref": {"path": path, "line": position, "message_id": key},
            "content_mode": "metadata_only",
        }
        if include_event_content and not imported:
            message.update(
                content=body["content"],
                content_mode="full" if redaction == "none" else redaction,
            )
        event = self.events.emit_process_event(
            project_root,
            "chat.message.recorded",
            session_id=session_id,
            assignment_id_value=assignment_id_value,
            process_id=process_id,
            stage=stage_id,
            subject=f"chat/{session_id}/{key}",
            privacy="private",
            correlation_id=session_id,
            data={
                "session_id": session_id,
                "message_id": key,
                "participant": participant,
                "message": message,
            },
            event_id=event_id
            or "evt_"
            + hashlib.sha256((session_id + "\0" + key).encode()).hexdigest()[:32],
        )
        return database, record, event if existing is None else {}
