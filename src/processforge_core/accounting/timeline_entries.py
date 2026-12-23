"""Correlate permitted evidence without copying raw payloads into a report."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from ..common.privacy import contains_secret_value
from .binding import public_label, timestamp
from .model import QueryFilter
from .storage import timestamp as utc_text
from .timeline_sources import Source

Row = dict[str, Any]
_PRIVATE = re.compile(
    r"(?i)(?:api[_ -]?key|secret|password|credential|authorization|bearer|token|"
    r"private[_ -]?key|sk-|gh[pousr]_|instructions?|reasoning|system prompt|"
    r"[a-z0-9_=-]{32,})"
)
_DISPLAY = re.compile(r"[\w .,!?'()-]{1,512}")
_FIELDS = (
    "limit",
    "offset",
    "count",
    "query",
    "name",
    "status",
    "ok",
    "exit_code",
    "result",
)


def _text(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and _DISPLAY.fullmatch(value)
        and not _PRIVATE.search(value)
        and not contains_secret_value(value)
    ):
        return value
    return None


def _fields(value: Any) -> Row | None:
    if isinstance(value, str):
        if len(value) > 4096:
            return None
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, dict):
        return None
    result: Row = {}
    for key in _FIELDS:
        field = value.get(key)
        if isinstance(field, (bool, int)) and abs(field) <= 2**63 - 1:
            result[key] = field
        elif shown := _text(field):
            result[key] = shown
    return result or None


def event_time(value: Any) -> str | None:
    """Normalize UTC instants to a comparable representation, retaining gaps."""
    try:
        if type(value) is int:
            return utc_text(datetime.fromtimestamp(value / 1000, timezone.utc))
        return utc_text(timestamp(value)) if value else None
    except (ValueError, OSError, OverflowError):
        return None


def _matches(item: Row, filters: QueryFilter) -> bool:
    return all(
        getattr(filters, name) in (None, item.get(name))
        for name in ("session_id", "assignment_id", "run_id", "attempt")
    )


def _message_rank(item: Row) -> int:
    for rank, name in enumerate(("transcript", "response_item", "exec", "event_msg")):
        if name in item["sources"]:
            return rank
    return 4


class Entries:
    """Keep distinct physical actions and combine only matching session keys."""

    def __init__(self) -> None:
        """Create a bounded, request-local set of evidence."""
        self.items: dict[str, Row] = {}
        self.gaps: set[str] = set()

    def _entry(
        self,
        source: Source,
        origin: str,
        kind: str,
        key: str,
        turn: str | None,
        time: str | None,
        author: str,
        evidence: Row,
    ) -> Row:
        identity = (source.session_id, kind, turn if kind == "tool" else None, key)
        uid = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if len(self.items) >= 10000 and uid not in self.items:
            raise ValueError("timeline_event_limit")
        item = self.items.setdefault(
            uid,
            {
                "id": uid,
                "type": kind,
                "time": time,
                "author": author,
                "session_id": source.session_id,
                "turn_id": turn,
                "sources": [],
            },
        )
        if origin not in item["sources"]:
            item["sources"].append(origin)
        if not item["time"]:
            item["time"] = time
        if not item["turn_id"]:
            item["turn_id"] = turn
        if turn and item["turn_id"] != turn:
            raise ValueError("timeline_turn_conflict")
        for field in ("run_id", "assignment_id", "attempt"):
            actual = public_label(evidence.get(field))
            bound = (
                getattr(source.binding.attribution, field) if source.binding else None
            )
            if actual and bound and actual != bound:
                raise PermissionError("timeline_task_mismatch")
            value = bound or actual
            if value is not None:
                if item.get(field, value) != value:
                    raise PermissionError("timeline_task_conflict")
                item[field] = value
        if source.attempt_window and source.binding:
            item["attempt_window"] = source.attempt_window
            item["accounting_session_id"] = source.binding.attribution.session_id
        if origin == "journal":
            item["event_id"] = public_label(evidence.get("event_id"))
        if actor := public_label(
            evidence.get("participant_id") or evidence.get("actor_id")
        ):
            item.setdefault("participant_id", actor)
        return item

    def message(
        self,
        source: Source,
        origin: str,
        key: Any,
        turn: str | None,
        time: str | None,
        role: Any,
        content: Any,
        *,
        evidence: Row | None = None,
        line: int = 0,
    ) -> None:
        """Join chat receipts to messages, preserving equal texts with distinct IDs."""
        if role not in ("assistant", "user"):
            return
        message_id = public_label(key)
        if not message_id:
            self.gaps.add("message_identity_missing")
            if not line:
                return
        item = self._entry(
            source,
            origin,
            "message",
            message_id or f"{origin}/{line}",
            turn,
            time,
            role,
            evidence or {},
        )
        if role != item["author"]:
            raise ValueError("timeline_author_conflict")
        item["message_id"] = message_id
        item["outcome"] = "recorded"
        if source.messages and (shown := _text(content)):
            item.setdefault("content", shown)

    def tool(
        self,
        source: Source,
        origin: str,
        key: Any,
        turn: str | None,
        time: str | None,
        *,
        name: Any = None,
        called: bool = False,
        returned: bool = False,
        arguments: Any = None,
        result: Any = None,
        status: Any = None,
        evidence: Row | None = None,
    ) -> None:
        """Join calls and results by exact IDs, not by names or timestamps."""
        call_id = public_label(key)
        if not call_id:
            self.gaps.add("tool_identity_missing")
            return
        item = self._entry(
            source, origin, "tool", call_id, turn, time, "assistant", evidence or {}
        )
        item["call_id"] = call_id
        if tool_name := public_label(name):
            item.setdefault("tool", tool_name)
        if called:
            if time and not item.get("started_at"):
                item["time"] = time
            item["started_at"] = item.get("started_at") or time
        if returned:
            item["completed_at"] = item.get("completed_at") or time
            if status in ("failed", "error", "declined", "interrupted"):
                item["outcome"] = "failed"
            elif status in ("success", "completed") and item.get("outcome") != "failed":
                item["outcome"] = "completed"
            elif item.get("outcome") not in ("failed", "completed"):
                item["outcome"] = "returned"
        if source.tools:
            for field, raw in (("parameters", arguments), ("result", result)):
                if fields := _fields(raw):
                    item.setdefault(field, {}).update(fields)

    def selected(self, filters: QueryFilter) -> list[Row]:
        """Resolve missing correlations and filter the full set before pagination."""
        candidates = [row for row in self.items.values() if _matches(row, filters)]
        rows: list[Row] = []
        messages: dict[tuple[str, str, str], list[Row]] = {}
        for item in candidates:
            if item["type"] == "message" and item["turn_id"]:
                key = (item["session_id"], item["turn_id"], item["author"])
                messages.setdefault(key, []).append(item)
            else:
                rows.append(item)
        for group in messages.values():
            # A common message ID links the two views. Preserve their other
            # distinct IDs, even when only part of the chat reached PF.
            preferred = min(group, key=_message_rank)
            rank = _message_rank(preferred)
            linked = {
                origin
                for item in group
                if _message_rank(item) == rank
                for origin in item["sources"]
            }
            for item in group:
                if _message_rank(item) == rank or (
                    item["message_id"] and linked.intersection(item["sources"])
                ):
                    rows.append(item)
                else:
                    self.gaps.add("uncorrelated_message_views")
        self._mark_incomplete(rows)
        return sorted(
            rows, key=lambda row: (row["time"] is None, row["time"], row["id"])
        )

    def _mark_incomplete(self, rows: Iterable[Row]) -> None:
        for item in rows:
            if not item["time"]:
                self.gaps.add("event_time_unknown")
            if not item["turn_id"]:
                self.gaps.add("turn_unknown")
            if item["type"] == "tool":
                if "started_at" not in item:
                    self.gaps.add("call_missing")
                if "completed_at" not in item:
                    self.gaps.add("result_missing")
                    item["outcome"] = "unknown"
