"""Chat redaction, participant values and export projections."""

from __future__ import annotations

from typing import Any

from ..common.privacy import SECRET_VALUE_PATTERNS


class ChatExportService:
    """Own the existing chat projection algorithms."""

    def redact_chat_content(
        self, content: str, max_chars: int | None = None
    ) -> tuple[str, str]:
        """Redact private values in text before exporting chat content."""
        redacted = content
        redaction = "none"
        for pattern in SECRET_VALUE_PATTERNS:
            redacted, count = pattern.subn("<redacted>", redacted)
            if count:
                redaction = "redacted"
        if max_chars is not None and len(redacted) > max_chars:
            redacted = redacted[:max_chars]
            redaction = "truncated" if redaction == "none" else "redacted_truncated"
        return redacted, redaction

    def chat_participant(
        self, participant_id: str, role: str, participant_type: str | None = None
    ) -> dict[str, Any]:
        """Build a portable participant identity for a transcript record."""
        inferred_type = participant_type or (
            "human"
            if participant_id in {"operator", "user"}
            else ("subagent" if participant_id.startswith("subagent") else "agent")
        )
        return {"id": participant_id, "type": inferred_type, "role": role}

    def chat_export_messages(
        self, messages: list[dict[str, Any]], *, include_content: bool
    ) -> list[dict[str, Any]]:
        """Render the selected chat transcript messages for export."""
        exported: list[dict[str, Any]] = []
        for item in messages:
            raw_body = item.get("message")
            body = raw_body if isinstance(raw_body, dict) else {}
            redaction = body.get("redaction", "none")
            exported_item: dict[str, Any] = {
                "message_id": item.get("message_id"),
                "session_id": item.get("session_id"),
                "turn_id": item.get("turn_id"),
                "timestamp": item.get("timestamp"),
                "participant": item.get("participant"),
                "message": {
                    "role": body.get("role"),
                    "content_hash": body.get("content_hash"),
                    "redaction": redaction,
                },
            }
            if include_content:
                exported_item["message"]["content"] = body.get("content", "")
                exported_item["message"]["content_mode"] = (
                    "full" if redaction == "none" else redaction
                )
            else:
                exported_item["message"]["content_mode"] = "metadata_only"
            exported.append(exported_item)
        return exported
