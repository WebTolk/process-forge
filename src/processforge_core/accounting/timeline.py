"""Read one versioned, explicitly authorized project history without ingestion."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..maintenance.contracts import MaintenanceError
from ..sqlite_storage import JournalError
from .binding import INTERACTIVE, public_label
from .composition import WorkplaceAccounting
from .model import QueryFilter
from .rollout import InteractiveRollout
from .storage import AccountingStorageError
from .timeline_entries import Entries, Row, event_time
from .timeline_sources import Source, journal_rows, resolve_sources, transcript_rows


def _process_history(
    owner: WorkplaceAccounting, source: Source, entries: Entries
) -> None:
    for row in transcript_rows(owner, source, entries.gaps):
        turn = public_label(row["turn_id"])
        # Host uses the raw ingress receipt when a Codex hook supplies no turn.
        # The same spelling in a manual transcript has no such provenance.
        if row["source_kind"] == "codex_hook" and re.fullmatch(
            r"raw_[0-9a-f]{64}", turn or ""
        ):
            turn = None
        entries.message(
            source,
            "transcript",
            row["message_id"],
            turn,
            event_time(row["timestamp"]),
            row["role"],
            row["content"],
            evidence=row,
        )
    for row in journal_rows(owner, source, entries.gaps):
        kind = row["event_type"]
        turn, time = public_label(row["turn_id"]), event_time(row["time"])
        if kind == "chat.message.recorded":
            entries.message(
                source,
                "journal",
                row["message_id"],
                turn,
                time,
                row["role"],
                None,
                evidence=row,
            )
        elif kind in ("agent.tool.completed", "agent.command.completed"):
            entries.tool(
                source,
                "journal",
                row["tool_use_id"] or row["call_id"],
                turn,
                time,
                name=row["tool_name"],
                returned=True,
                status=row["status"],
                result={"exit_code": row["exit_code"]},
                evidence=row,
            )


def _response_item(
    source: Source,
    entries: Entries,
    data: Row,
    turn: str | None,
    time: str | None,
    line: int,
) -> None:
    kind = data.get("type")
    if kind == "message":
        parts = data.get("content")
        content = None
        if source.messages and isinstance(parts, list) and len(parts) == 1:
            part = parts[0]
            if isinstance(part, dict) and part.get("type") in (
                "input_text",
                "output_text",
            ):
                content = part.get("text")
        entries.message(
            source,
            "response_item",
            data.get("id"),
            turn,
            time,
            data.get("role"),
            content,
            line=line,
        )
    elif kind in (
        "function_call",
        "custom_tool_call",
        "local_shell_call",
        "tool_search_call",
    ):
        entries.tool(
            source,
            "response_item",
            data.get("call_id"),
            turn,
            time,
            name=data.get("name") or kind,
            called=True,
            arguments=data.get("arguments", data.get("input")),
        )
    elif kind in (
        "function_call_output",
        "custom_tool_call_output",
        "tool_search_output",
    ):
        entries.tool(
            source,
            "response_item",
            data.get("call_id"),
            turn,
            time,
            returned=True,
            result=data.get("output"),
            status=data.get("status"),
        )


def _interactive_history(source: Source, entries: Entries) -> None:
    if source.binding is None:
        raise PermissionError("missing_timeline_binding")
    rollout = InteractiveRollout(source.binding)
    for line, row in source.receipt(entries.gaps):
        rollout.accept(row, source.checkpoint["hash"])
        data = row["payload"]
        turn = public_label(data.get("turn_id")) or rollout.current_id
        time = event_time(row.get("timestamp"))
        if row["type"] == "response_item":
            _response_item(source, entries, data, turn, time, line)
        elif row["type"] == "event_msg":
            kind = data.get("type")
            if kind in ("user_message", "agent_message"):
                entries.message(
                    source,
                    "event_msg",
                    data.get("message_id") or data.get("client_id"),
                    turn,
                    time,
                    "user" if kind == "user_message" else "assistant",
                    data.get("message"),
                    line=line,
                )
            elif kind in ("exec_command_begin", "exec_command_end"):
                started = kind == "exec_command_begin"
                field = "started_at_ms" if started else "completed_at_ms"
                entries.tool(
                    source,
                    "event_msg",
                    data.get("call_id"),
                    turn,
                    event_time(data.get(field)) or time,
                    name="exec_command",
                    called=started,
                    returned=not started,
                    status=data.get("status"),
                    result={"exit_code": data.get("exit_code")},
                )
    entries.gaps.update(rollout.limitations())


def _worker_history(source: Source, entries: Entries) -> None:
    for line, row in source.receipt(entries.gaps):
        item = row.get("item")
        event = row.get("type")
        if not isinstance(item, dict) or event not in (
            "item.started",
            "item.completed",
        ):
            continue
        kind = item.get("type")
        turn = public_label(row.get("turn_id") or item.get("turn_id"))
        time = event_time(row.get("timestamp"))
        if kind == "agent_message" and event == "item.completed":
            entries.message(
                source,
                "exec",
                item.get("id"),
                turn,
                time,
                "assistant",
                item.get("text"),
                line=line,
            )
        elif kind in ("command_execution", "mcp_tool_call", "tool_call", "web_search"):
            # Some completed items have no start event. Never invent its time.
            entries.tool(
                source,
                "exec",
                item.get("id"),
                turn,
                time,
                name=item.get("tool") or kind,
                called=event == "item.started",
                returned=event == "item.completed",
                arguments=item.get("arguments"),
                result=item.get("result") or {"exit_code": item.get("exit_code")},
                status=item.get("status"),
            )


def _page(
    entries: Entries,
    scope: str,
    filters: QueryFilter,
    include_content: bool,
    cursor: str | None,
) -> Row:
    source_gaps = sorted(entries.gaps)
    rows = entries.selected(filters)
    gaps = sorted(entries.gaps)
    # This digest only identifies a view. Every request authorizes its sources
    # again and resolves a cursor against the re-read, filtered snapshot.
    snapshot = hashlib.sha256(
        json.dumps(
            [scope, asdict(filters), include_content, source_gaps, gaps, rows],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    start = 0
    if cursor is not None:
        head, sep, boundary = cursor.partition(".")
        if not sep or head != snapshot:
            raise ValueError("timeline_snapshot_changed")
        for index in range(filters.limit - 1, len(rows), filters.limit):
            if rows[index]["id"] == boundary:
                start = index + 1
                break
        if not start or start >= len(rows):
            raise ValueError("timeline_invalid_boundary")
    page = rows[start : start + filters.limit]
    more = start + len(page) < len(rows)
    return {
        "schema_version": 1,
        "project_id": filters.project_id,
        "items": page,
        "coverage": {
            "complete": False,
            "basis": "authorized_sources",
            "source_gaps": source_gaps,
            "gaps": gaps,
        },
        "pagination": {
            "limit": filters.limit,
            "total": len(rows),
            "next_cursor": snapshot + "." + page[-1]["id"] if more else None,
        },
    }


def timeline(
    owner: WorkplaceAccounting,
    manifest: Path,
    filters: QueryFilter,
    *,
    operator: bool,
    include_content: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Build a bounded read-only page under explicit local operator authority."""
    if operator is not True or filters.project_id != owner.project_id:
        raise PermissionError("timeline_operator_required")
    if (
        filters.start
        or filters.end
        or filters.model
        or filters.source_id
        or filters.offset
        or type(include_content) is not bool
        or (cursor is not None and len(cursor) != 129)
    ):
        raise ValueError("invalid_timeline_options")
    try:
        sources, scope = resolve_sources(
            owner, manifest, include_content=include_content
        )
        if filters.session_id and not any(
            source.session_id == filters.session_id for source in sources
        ):
            raise PermissionError("timeline_session_not_granted")
        entries = Entries()
        for source in sources:
            if filters.session_id and source.session_id != filters.session_id:
                continue
            if source.binding and source.binding.profile == INTERACTIVE:
                _interactive_history(source, entries)
            elif source.file:
                _worker_history(source, entries)
            else:
                _process_history(owner, source, entries)
        return _page(entries, scope, filters, include_content, cursor)
    except (JournalError, MaintenanceError, sqlite3.Error) as exc:
        raise AccountingStorageError("timeline_history_unavailable") from exc
