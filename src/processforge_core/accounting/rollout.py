"""Normalize bounded, explicitly bound Codex interactive turns."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .binding import INTERACTIVE, CollectionBinding, counter, public_label, timestamp
from .model import (
    METRICS,
    ActivityInterval,
    FactKey,
    Provenance,
    TokenCounts,
    UsageRecord,
)
from .storage import RevisionConflict

START = {"task_started", "turn_started"}
END = {"task_complete", "turn_complete", "turn_aborted"}


def codex_tokens(data: dict[str, Any], *, reported: bool = False) -> TokenCounts:
    """Map inclusive Codex counters without adding subsets to the total."""
    return TokenCounts(
        input_total=counter(data, "input_tokens"),
        output_total=counter(data, "output_tokens"),
        input_cache_read=counter(data, "cached_input_tokens"),
        input_cache_write=counter(data, "cache_write_input_tokens"),
        output_reasoning=counter(data, "reasoning_output_tokens"),
        reported_total=counter(data, "total_tokens") if reported else None,
    )


def _combine(left: TokenCounts, right: TokenCounts, sign: int) -> TokenCounts:
    """Only add or difference comparable observations of the same metric."""
    result: dict[str, int | None] = {}
    for name in METRICS:
        first, second = getattr(left, name), getattr(right, name)
        result[name] = (
            None if first is None or second is None else first + sign * second
        )
    return TokenCounts(**result)


def _time(value: Any, event: dict[str, Any]) -> datetime | None:
    if value is not None:
        if type(value) is not int:
            raise ValueError("invalid_turn_time")
        return datetime.fromtimestamp(value, timezone.utc)
    return timestamp(event["timestamp"]) if event.get("timestamp") else None


def _identity(value: Any) -> str:
    name = public_label(value)
    if not name:
        raise ValueError("rollout_identity_required")
    return name


@dataclass
class _Turn:
    """Keep response receipts separate from older cumulative observations."""

    turn_id: str
    start: datetime | None
    primary: TokenCounts | None = None
    reported: TokenCounts | None = None
    legacy: TokenCounts | None = None
    snapshots: set[TokenCounts] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    incomplete: bool = False


class InteractiveRollout:
    """Fold a single append-only primary thread, including its validated prefix."""

    def __init__(self, binding: CollectionBinding) -> None:
        """Begin without a fabricated zero baseline or a running clock."""
        self.binding = binding
        self.gaps: set[str] = set()
        self._header = False
        self._turn: _Turn | None = None
        self._previous: TokenCounts | None = None
        self._responses: dict[str, tuple[str, TokenCounts, str | None]] = {}
        self._finished: dict[
            str, tuple[datetime | None, datetime | None, int | None]
        ] = {}

    @property
    def current_id(self) -> str | None:
        """Identify the sole active turn for records with no explicit turn ID."""
        return self._turn.turn_id if self._turn else None

    def limitations(self) -> set[str]:
        """Report gaps without closing the current turn at the end of the file."""
        result = self.gaps.copy()
        if not self._header:
            result.add("missing_session")
        if self._turn:
            result.add("open_turn")
        return result

    def _session(self, data: dict[str, Any]) -> None:
        session_id = self.binding.attribution.session_id
        if (
            data.get("id") != session_id
            or data.get("session_id", session_id) != session_id
            or data.get("source") not in ("cli", "vscode")
            or data.get("thread_source") not in (None, "user")
            or data.get("forked_from_id")
            or data.get("parent_thread_id")
            or data.get("attached_thread")
        ):
            raise PermissionError("primary_session_mismatch")
        self._header = True

    def _response(self, data: dict[str, Any]) -> None:
        session_id = self.binding.attribution.session_id
        if (
            data.get("thread_id") != session_id
            or data.get("session_id", session_id) != session_id
        ):
            raise PermissionError("response_session_mismatch")
        turn_id = _identity(data.get("turn_id"))
        response_id = _identity(data.get("response_id"))
        if not isinstance(data.get("usage"), dict):
            raise ValueError("response_usage_missing")
        tokens = codex_tokens(data["usage"], reported=True)
        model = public_label(data.get("model"))
        if data.get("model") is not None and not model:
            self.gaps.add("model_unavailable")
        signature = (turn_id, tokens, model)
        previous = self._responses.get(response_id)
        if previous is not None:
            if signature != previous:
                raise RevisionConflict("response_changed")
            return
        if turn_id in self._finished:
            raise RevisionConflict("closed_turn_usage_changed")
        if not self._turn or self._turn.turn_id != turn_id:
            self.gaps.add("unbound_response")
            return
        self._responses[response_id] = signature
        turn = self._turn
        if model:
            turn.models.add(model)
        turn.primary = (
            tokens if turn.primary is None else _combine(turn.primary, tokens, 1)
        )
        # Snapshots can confirm completeness or anchor the next legacy delta.
        # Neither snapshot contributes an additional token.
        if isinstance(data.get("turn_token_usage"), dict):
            turn.reported = codex_tokens(data["turn_token_usage"], reported=True)
        self._previous = (
            codex_tokens(data["thread_token_usage"], reported=True)
            if isinstance(data.get("thread_token_usage"), dict)
            else None
        )

    def _count(self, data: dict[str, Any]) -> None:
        info = data.get("info")
        if not isinstance(info, dict) or not isinstance(
            info.get("total_token_usage"), dict
        ):
            return
        turn = self._turn
        if turn and turn.turn_id in self._finished:
            # An appended copy of an earlier turn cannot rewind the baseline.
            return
        previous = self._previous
        try:
            current = codex_tokens(info["total_token_usage"], reported=True)
            if current == previous:
                return
            if previous is not None and (not turn or turn.primary is not None):
                return
            if not turn or turn.primary is not None:
                self._previous = current
                return
            last = info.get("last_token_usage")
            sample = (
                codex_tokens(last, reported=True) if isinstance(last, dict) else None
            )
            if previous is None:
                # A first sample can anchor later differences even when it
                # contains earlier work that cannot be attributed to this turn.
                self._previous = current
                if sample != current or self._finished:
                    raise ValueError("missing_count_baseline")
                delta = current
            else:
                if current.total == 0 and sample == current:
                    self._previous = current
                    raise ValueError("counter_reset")
                # Validate monotonicity before advancing. A replayed decrease
                # must never become the baseline for the next observation.
                delta = _combine(current, previous, -1)
                self._previous = current
                if sample is not None and any(
                    getattr(sample, field) is not None
                    and getattr(delta, field) is not None
                    and getattr(sample, field) != getattr(delta, field)
                    for field in METRICS
                ):
                    raise ValueError("inconsistent_count_delta")
            if current in turn.snapshots:
                # Even a repeated explicit reset cannot re-bill this turn.
                raise ValueError("repeated_counter_sequence")
            turn.snapshots.add(current)
            turn.legacy = (
                delta if turn.legacy is None else _combine(turn.legacy, delta, 1)
            )
        except (ValueError, TypeError):
            if turn:
                turn.incomplete = True
            self.gaps.add("unverified_counter_delta")

    def accept(
        self, event: dict[str, Any], prefix_hash: str
    ) -> tuple[UsageRecord | None, ActivityInterval | None]:
        """Emit at most one pair at a terminal boundary, never on a timeout."""
        kind = event.get("type")
        data = event.get("payload")
        if not isinstance(data, dict):
            raise ValueError("rollout_payload_required")
        if kind == "session_meta":
            self._session(data)
        elif not self._header:
            raise PermissionError("missing_primary_session")
        elif kind == "token_usage_record":
            self._response(data)
        elif kind == "compacted":
            self._previous = None
            if self._turn:
                self._turn.incomplete = True
            self.gaps.add("counter_discontinuity")
        elif kind == "event_msg":
            event_type = data.get("type")
            if event_type in START:
                turn_id = _identity(data.get("turn_id"))
                start = _time(data.get("started_at"), event)
                if self._turn and turn_id != self.current_id:
                    self.gaps.add("missing_turn_end")
                if not self._turn or self.current_id != turn_id:
                    self._turn = _Turn(turn_id, start)
                elif start != self._turn.start:
                    raise RevisionConflict("turn_start_changed")
            elif event_type in END:
                return self._finish(data, event, prefix_hash)
            elif event_type == "token_count":
                self._count(data)
        return None, None

    def _finish(
        self, data: dict[str, Any], event: dict[str, Any], digest: str
    ) -> tuple[UsageRecord | None, ActivityInterval | None]:
        turn_id = data.get("turn_id")
        if not turn_id:
            self.gaps.add("unbound_terminal")
            return None, None
        turn_id = _identity(turn_id)
        end = _time(data.get("completed_at"), event)
        duration = counter(data, "duration_ms")
        turn = self._turn if turn_id == self.current_id else None
        start = turn.start if turn else None
        if data.get("started_at") is not None:
            declared = _time(data["started_at"], event)
            if (
                start
                and declared
                and int(start.timestamp()) != int(declared.timestamp())
            ):
                raise RevisionConflict("turn_start_changed")
            start = declared
        previous = self._finished.get(turn_id)
        if previous is not None:
            if (start or previous[0], end, duration) != previous:
                raise RevisionConflict("turn_end_changed")
            if turn:
                self._turn = None
            return None, None
        self._finished[turn_id] = (start, end, duration)
        if turn:
            self._turn = None
        else:
            self.gaps.add("missing_turn_start")
            turn = _Turn(turn_id, start, incomplete=True)
        if not start or not end:
            self.gaps.add("missing_turn_time")
        elif end < start:
            self.gaps.add("reversed_turn_clock")
        if duration is None:
            self.gaps.add("duration_unavailable")
        attr = self.binding.attribution
        if turn.models:
            attr = replace(
                attr, model=next(iter(turn.models)) if len(turn.models) == 1 else None
            )
        key = FactKey(
            origin_id=self.binding.origin_id,
            source_id=self.binding.source_id,
            record_id=turn_id,
        )
        provenance = Provenance(
            source_ref="turn:" + turn_id,
            source_hash="sha256:" + digest,
            adapter_version=INTERACTIVE,
        )
        tokens = turn.primary or turn.legacy
        usage = None
        partial = turn.incomplete and not turn.primary
        if tokens is None:
            self.gaps.add("missing_turn_usage")
        elif (
            tokens.total is None
            or tokens.input_cache_read is None
            or (
                turn.reported
                and any(
                    getattr(turn.reported, field) is not None
                    and getattr(tokens, field) != getattr(turn.reported, field)
                    for field in METRICS
                )
            )
        ):
            self.gaps.add("partial_turn_usage")
            partial = True
        occurrence = end or start
        if occurrence is not None:
            usage = UsageRecord(
                key=key,
                revision=0,
                attribution=attr,
                provenance=provenance,
                occurred_at=occurrence,
                tokens=tokens or TokenCounts(),
                quality="unknown"
                if tokens is None
                else ("measured" if end and not partial else "partial"),
            )
        activity = None
        if start:
            elapsed = duration / 1000 if duration is not None else None
            if elapsed is None and end and end >= start:
                elapsed = (end - start).total_seconds()
            activity = ActivityInterval(
                key=key,
                revision=0,
                attribution=attr,
                provenance=provenance,
                start=start,
                end=end,
                elapsed_seconds=elapsed,
                quality="measured"
                if duration is not None and end and end >= start
                else "partial",
            )
        return usage, activity
