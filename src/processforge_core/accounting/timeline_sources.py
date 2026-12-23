"""Resolve explicit operator grants for a read-only project timeline."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..agents.presence import AgentPresenceReader
from ..agents.process_events import ProcessEventRecorder
from ..chat.transcripts import ChatTranscriptReader
from ..maintenance.contracts import MaintenanceError
from ..project.configuration_inputs import project_configuration_reader
from .binding import INTERACTIVE, CollectionBinding, public_label
from .collectors import MAX_FILE, MAX_LINE
from .composition import WorkplaceAccounting, read_json
from .model import ActivityInterval, QueryFilter
from .service import AccountingService
from .storage import timestamp

_HISTORY_LIMIT = 5000
_PAGE = 250


def _file(path: Path) -> Path:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise PermissionError("timeline_file_denied")
    return path


def _manifest_path(directory: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("timeline_source_path_required")
    return directory / value


def _flag(item: dict[str, Any], name: str) -> bool:
    value = item.get(name, False)
    if type(value) is not bool:
        raise ValueError("timeline_boolean_required")
    return value


@dataclass(frozen=True)
class Source:
    """One authorized session view, with independent file and display grants."""

    session_id: str
    binding: CollectionBinding | None
    checkpoint: dict[str, Any]
    file: Path | None
    transcript: bool
    events: bool
    messages: bool
    tools: bool
    attempt_window: dict[str, str | None] | None

    def receipt(self, gaps: set[str]) -> Iterator[tuple[int, dict[str, Any]]]:
        """Read only accepted lines and verify their digest before returning any page."""
        if self.file is None:
            return
        try:
            stream = _file(self.file).open("rb")
        except FileNotFoundError:
            gaps.add("receipt_missing")
            return
        with stream:
            digest = hashlib.sha256()
            for line in range(1, self.checkpoint["line"] + 1):
                raw = stream.readline(MAX_LINE + 1)
                if (
                    len(raw) > MAX_LINE
                    or stream.tell() > MAX_FILE
                    or not raw.endswith(b"\n")
                ):
                    raise PermissionError("timeline_source_changed")
                digest.update(raw)
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError("timeline_invalid_row")
                yield line, row
            if digest.hexdigest() != self.checkpoint["hash"]:
                raise PermissionError("timeline_source_changed")
            if stream.read(1):
                gaps.add("uncollected_tail")


def _worker_window(
    service: AccountingService, binding: CollectionBinding, project: str
) -> dict[str, str | None]:
    attr = binding.attribution
    if (
        attr.session_id != "pf-worker-" + binding.source_id
        or attr.agent_instance_id != attr.session_id
        or not public_label(attr.run_id)
        or not public_label(attr.assignment_id)
        or attr.attempt is None
    ):
        raise PermissionError("worker_attempt_required")
    filters = QueryFilter(
        project_id=project,
        source_id=binding.source_id,
        session_id=attr.session_id,
        run_id=attr.run_id,
        assignment_id=attr.assignment_id,
        attempt=attr.attempt,
    )
    with service.repository.snapshot() as connection:
        matches = [
            interval
            for interval in service.repository.facts(
                connection, [project], filters, "activity"
            )
            if isinstance(interval, ActivityInterval)
            and interval.key.origin_id == binding.origin_id
            and interval.key.record_id == "execution"
            and interval.attribution == attr
        ]
    if len(matches) != 1:
        raise PermissionError("worker_attempt_unverified")
    interval = matches[0]
    return {
        "start": timestamp(interval.start),
        "end": timestamp(interval.end) if interval.end else None,
    }


def _history_route(owner: WorkplaceAccounting, session: str) -> None:
    presence = AgentPresenceReader(owner.workplace).find(
        agent_id="codex", session_id=session, project_id=owner.project_id
    )
    root = presence.get("project_root")
    if not root or Path(root).resolve() != owner.project_root:
        raise PermissionError("timeline_session_not_routed")


def resolve_sources(
    owner: WorkplaceAccounting,
    manifest: Path,
    *,
    include_content: bool,
) -> tuple[list[Source], str]:
    """Authorize every view before accessing a transcript, journal or receipt."""
    data = read_json(_file(manifest))
    if data.get("schema_version") != 1 or data.get("project_id") != owner.project_id:
        raise PermissionError("timeline_project_mismatch")
    items = data.get("sources")
    if not isinstance(items, list) or not 1 <= len(items) <= 16:
        raise ValueError("timeline_source_limit")
    service = None
    sources: list[Source] = []
    opened: set[tuple[str, str]] = set()
    scope = hashlib.sha256(json.dumps(data, sort_keys=True).encode())
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("timeline_source_object_required")
        session = public_label(item.get("session_id"))
        if not session:
            raise ValueError("timeline_session_required")
        transcript, events = _flag(item, "transcript"), _flag(item, "events")
        file = None
        if "file" in item:
            if not _flag(item, "read_file") or transcript or events:
                raise PermissionError("explicit_receipt_access_required")
            file = _manifest_path(manifest.parent, item["file"])
        elif not (transcript or events):
            raise PermissionError("timeline_source_not_granted")
        for kind, allowed in (
            ("file", file is not None),
            ("chat", transcript),
            ("events", events),
        ):
            if allowed:
                if (kind, session) in opened:
                    raise ValueError("duplicate_timeline_source")
                opened.add((kind, session))

        binding = None
        checkpoint: dict[str, Any] = {}
        window = None
        if file or session.startswith(("pf-worker:", "pf-worker-")):
            path = _manifest_path(manifest.parent, item.get("binding"))
            binding = CollectionBinding.from_dict(
                read_json(_file(path)), project_id=owner.project_id
            )
            if binding.profile not in (INTERACTIVE, "codex-exec-v1"):
                raise PermissionError("timeline_profile_denied")
            service = service or owner.service()
            if service is None:
                raise PermissionError("timeline_collection_required")
            cursor = service.repository.get_cursor(binding.origin_id, binding.source_id)
            if cursor is None:
                raise PermissionError("timeline_unknown_source")
            checkpoint = json.loads(cursor.position)
            if checkpoint["binding"] != binding.fingerprint():
                raise PermissionError("timeline_binding_changed")
            scope.update(cursor.position.encode())
            attr = binding.attribution
            if binding.profile == "codex-exec-v1":
                window = _worker_window(service, binding, owner.project_id)
            if file:
                expected = attr.session_id
            else:
                expected = f"pf-worker:{attr.run_id}:{attr.assignment_id}:attempt:{attr.attempt}"
                if not window:
                    raise PermissionError("timeline_attempt_required")
            if session != expected:
                raise PermissionError("timeline_session_mismatch")
        else:
            _history_route(owner, session)
        sources.append(
            Source(
                session,
                binding,
                checkpoint,
                file,
                transcript,
                events,
                _flag(item, "messages") and include_content,
                _flag(item, "tools") and include_content,
                window,
            )
        )
    return sources, scope.hexdigest()


def transcript_rows(
    owner: WorkplaceAccounting, source: Source, gaps: set[str]
) -> Iterator[dict[str, Any]]:
    """Page current SQL transcripts with only the authorized message projection."""
    if not source.transcript:
        return
    reader = ChatTranscriptReader(owner.project_root, workplace=owner.workplace)
    boundary = ""
    for _ in range(_HISTORY_LIMIT // _PAGE):
        try:
            rows, previous = reader.page(
                source.session_id,
                {"user", "assistant"},
                boundary,
                _PAGE,
                excerpt_limit=512 if source.messages else 0,
            )
        except MaintenanceError as exc:
            if exc.code != "history_migration_required":
                raise
            gaps.add("transcript_unavailable")
            return
        if not rows:
            gaps.add("transcript_empty")
        yield from rows
        if not previous:
            return
        boundary = previous
    gaps.add("transcript_limit")


def journal_rows(
    owner: WorkplaceAccounting, source: Source, gaps: set[str]
) -> Iterator[dict[str, Any]]:
    """Select the configured event owner without touching raw hooks or dispatch."""
    if not source.events:
        return
    project, workplace = owner.project_root, owner.workplace
    config = project_configuration_reader.project_configuration(project, workplace)
    if not config.config.logging.events:
        gaps.add("event_history_disabled")
        return
    recorder = ProcessEventRecorder()
    journal = recorder.event_journal_for_project(project, workplace)
    path, _ = recorder.inputs.event_runtime_paths(project)
    boundary = 0
    for _ in range(_HISTORY_LIMIT // _PAGE):
        rows = journal.page(
            path,
            session_id=source.session_id,
            after=boundary,
            limit=_PAGE,
            metadata_only=True,
        )
        if not rows and not boundary:
            gaps.add("events_absent_or_empty")
        for boundary, row in rows:
            if (
                row["session_id"] != source.session_id
                or row["project_id"] != owner.project_id
            ):
                raise PermissionError("timeline_event_mismatch")
            yield row
        if len(rows) < _PAGE:
            return
    gaps.add("event_limit")
