"""Replay primary Codex turns against real, isolated accounting databases."""

from __future__ import annotations

import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from processforge_core.accounting.binding import CollectionBinding
from processforge_core.accounting.collectors import ProviderCollector
from processforge_core.accounting.model import Attribution, QueryFilter
from processforge_core.accounting.service import AccountingService
from processforge_core.accounting.storage import (
    RevisionConflict,
    SQLiteAccountingRepository,
)

Row = dict[str, Any]
HEADER: Row = {"type": "session_meta", "payload": {"id": "primary", "source": "cli"}}


def event(kind: str, **fields: Any) -> Row:
    """Create one Codex event envelope."""
    return {"type": "event_msg", "payload": {"type": kind, **fields}}


def start(turn: str = "one", at: int = 100) -> Row:
    """Start an identified turn in Unix seconds."""
    return event("task_started", turn_id=turn, started_at=at)


def finish(turn: str = "one", at: int = 110, duration: int = 10000) -> Row:
    """Complete an identified turn with a separate millisecond measurement."""
    return event("task_complete", turn_id=turn, completed_at=at, duration_ms=duration)


def counts(value: int) -> Row:
    """Return one complete observation with an inclusive cache subset."""
    return {
        "input_tokens": value * 10,
        "output_tokens": value * 2,
        "cached_input_tokens": value * 3,
        "total_tokens": value * 12,
    }


def snapshot(total: int, last: int) -> Row:
    """Provide both cumulative and last-response notifications."""
    return event(
        "token_count",
        info={
            "total_token_usage": counts(total),
            "last_token_usage": counts(last),
        },
    )


def response(
    key: str = "r1",
    turn: str = "one",
    value: int = 1,
    *,
    turn_total: int | None = None,
    thread_total: int | None = None,
) -> Row:
    """Supply one response with overlapping provider summaries."""
    return {
        "type": "token_usage_record",
        "payload": {
            "thread_id": "primary",
            "session_id": "primary",
            "turn_id": turn,
            "root_turn_id": turn,
            "response_id": key,
            "model": "sample",
            "usage": counts(value),
            "turn_token_usage": counts(value if turn_total is None else turn_total),
            "thread_token_usage": counts(
                value if thread_total is None else thread_total
            ),
        },
    }


class RolloutTests(unittest.TestCase):
    """Cover native replay checkpoints, identity conflicts and missing evidence."""

    def setUp(self) -> None:
        """Create a fresh file and a durable repository for each scenario."""
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.path = root / "session.jsonl"
        self.service = AccountingService(SQLiteAccountingRepository(root / "usage.db"))
        self.binding = CollectionBinding(
            origin_id="origin",
            source_id="codex-interactive:primary",
            profile="codex-interactive-v1",
            observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            attribution=Attribution(
                project_id="p",
                agent_instance_id="main",
                session_id="primary",
                provider="codex",
            ),
        )

    def collect(self, *rows: Row) -> Row:
        """Replace the fixture with a test observation and run the real collector."""
        self.path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
        return (
            ProviderCollector().collect(self.path, self.binding, self.service).to_dict()
        )

    def summary(self, **filters: Any) -> Row:
        """Read a fresh snapshot through the application service."""
        return self.service.summary(["p"], QueryFilter(**filters)).to_dict()

    def test_exact_response_and_clock_resolution(self) -> None:
        """Count equal independent responses, distinct clocks and a replay once."""
        rows = [
            HEADER,
            start(),
            response(),
            response(),
            snapshot(1, 1),
            response("r2", turn_total=2, thread_total=2),
            finish(duration=10125),
            start("two", 160),
            response("r3", "two", thread_total=3),
            finish("two", 168, 8125),
        ]
        self.assertEqual(self.collect(*rows)["stored"], 4)
        self.assertEqual(self.collect(*rows)["stored"], 0)
        data = self.summary(session_id="primary")
        self.assertEqual(data["totals"]["total"], 36)
        self.assertEqual(data["totals"]["input_cache_read"], 9)
        self.assertEqual(data["execution_seconds"], 18.25)
        self.assertEqual(data["occupied_seconds"], 18)
        self.assertEqual(data["coverage"]["clock_quality"]["discrepant"], 2)
        self.assertEqual(self.summary(model="sample")["totals"]["total"], 36)
        self.assertNotIn("session_id", self.summary()["filters"])
        self.assertEqual(
            self.summary(session_id="other")["coverage"]["observed_sources"], 0
        )

    def test_cumulative_deltas_and_uncertainty(self) -> None:
        """Reject a missing baseline and resets without losing earlier known deltas."""
        result = self.collect(
            HEADER,
            start(),
            snapshot(90, 2),
            snapshot(90, 2),
            snapshot(91, 1),
            snapshot(0, 0),
            finish(),
            start("two", 160),
            snapshot(2, 2),
            snapshot(2, 2),
            finish("two", 168, 8000),
        )
        self.assertIn("unverified_counter_delta", result["gaps"])
        self.assertEqual(self.summary()["totals"]["total"], 36)
        self.assertEqual(self.summary()["coverage"]["partial_usage"], 1)

    def test_repeated_snapshots_in_one_open_turn(self) -> None:
        """A duplicated group across a checkpoint cannot charge the same delta."""
        prefix = [HEADER, start(), snapshot(1, 1), snapshot(2, 1)]
        self.assertIn("open_turn", self.collect(*prefix)["gaps"])
        rows = [*prefix, snapshot(1, 1), snapshot(2, 1), finish()]
        result = self.collect(*rows)
        self.assertIn("unverified_counter_delta", result["gaps"])
        self.assertEqual(self.summary()["totals"]["total"], 24)
        self.assertEqual(self.collect(*rows)["stored"], 0)
        self.assertEqual(self.summary()["totals"]["total"], 24)
        self.collect(*rows, start("two", 120), snapshot(3, 1), finish("two", 130))
        self.assertEqual(self.summary()["totals"]["total"], 36)

    def test_repeated_reset_does_not_repeat_a_contribution(self) -> None:
        """Only previously unobserved, verified growth contributes after a reset."""
        result = self.collect(
            HEADER,
            start(),
            snapshot(0, 0),
            snapshot(1, 1),
            snapshot(0, 0),
            snapshot(1, 1),
            snapshot(2, 1),
            finish(),
        )
        self.assertIn("unverified_counter_delta", result["gaps"])
        self.assertEqual(self.summary()["totals"]["total"], 24)
        self.assertEqual(self.summary()["coverage"]["partial_usage"], 1)

    def test_clipped_discrepant_turn_preserves_known_work(self) -> None:
        """An unknown fraction cannot erase two fully measured, disjoint turns."""
        self.collect(
            HEADER,
            start(),
            finish(duration=10125),
            start("two", 160),
            finish("two", 168, 8125),
            start("three", 180),
            finish("three", 190, 10125),
        )
        self.assertEqual(
            self.summary(end=datetime.fromtimestamp(180, timezone.utc))[
                "execution_seconds"
            ],
            18.25,
        )
        filters = QueryFilter(
            session_id="primary", end=datetime.fromtimestamp(185, timezone.utc)
        )
        report: Row = self.service.details(["p"], filters, kind="activity").to_dict()
        self.assertEqual(report["execution_seconds"], 18.25)
        self.assertEqual(report["execution_quality"], "lower_bound")
        self.assertEqual(report["occupied_seconds"], 23)
        self.assertEqual(report["coverage"]["unknown_duration"], 1)
        intervals = {item["key"]["record_id"]: item for item in report["items"]}
        self.assertEqual(set(intervals), {"one", "two", "three"})
        self.assertEqual(
            intervals["three"]["start"], "1970-01-01T00:03:00.000000+00:00"
        )
        self.assertEqual(intervals["three"]["end"], "1970-01-01T00:03:10.000000+00:00")
        self.assertEqual(self.summary()["execution_seconds"], 28.375)

    def test_repeated_turn_preserves_cumulative_baseline(self) -> None:
        """A duplicated earlier turn cannot turn a repeated total into new work."""
        first = [start(), snapshot(1, 1), finish()]
        rows = [HEADER, *first, start("two", 120), snapshot(2, 1), finish("two", 130)]
        self.collect(*rows)
        result = self.collect(
            *rows,
            *first,
            start("three", 140),
            snapshot(2, 1),
            snapshot(3, 1),
            finish("three", 150),
        )
        self.assertEqual(result["stored"], 2)
        self.assertEqual(self.summary()["totals"]["total"], 36)
        self.assertEqual(self.summary()["execution_seconds"], 30)

    def test_missing_primary_receipt_is_not_filled_by_a_total(self) -> None:
        """An incomplete list of response IDs contributes only known receipts."""
        result = self.collect(
            HEADER,
            start(),
            response(turn_total=2, thread_total=2),
            snapshot(2, 1),
            finish(),
        )
        self.assertIn("partial_turn_usage", result["gaps"])
        self.assertEqual(self.summary()["totals"]["total"], 12)
        self.assertEqual(self.summary()["coverage"]["partial_usage"], 1)

    def test_legacy_partial_unknown_and_zero(self) -> None:
        """Keep measured zero, missing data and an aborted turn distinct."""
        self.collect(
            HEADER,
            start(),
            snapshot(0, 0),
            finish(),
            start("two", 120),
            event("turn_aborted", turn_id="two", completed_at=123),
        )
        data = self.summary()
        self.assertEqual(data["totals"]["total"], 0)
        self.assertEqual(data["coverage"]["unknown_usage"], 1)
        self.assertEqual(data["execution_seconds"], 13)
        self.assertEqual(data["execution_quality"], "lower_bound")

    def test_batches_torn_tail_and_resume(self) -> None:
        """Restore an active turn spanning a checkpoint and a torn final line."""
        rows = [HEADER, start(), response()] + [event("token_count", info=None)] * 105
        first = self.collect(*rows)
        self.assertIn("open_turn", first["gaps"])
        self.assertEqual(first["stored"], 0)
        self.assertTrue(
            self.summary(session_id="primary")["coverage"]["inventory_known"]
        )
        self.assertFalse(
            self.summary(session_id="other")["coverage"]["inventory_known"]
        )
        self.assertIsNone(self.summary()["execution_seconds"])
        with self.path.open("ab") as stream:
            stream.write(b'{"type"')
        result = ProviderCollector().collect(self.path, self.binding, self.service)
        self.assertEqual(result.error, "oversized_or_torn_line")
        self.assertEqual(self.collect(*rows, finish())["stored"], 2)
        self.assertEqual(
            self.collect(*rows, finish(), response(), finish())["stored"], 0
        )
        self.assertEqual(self.summary()["totals"]["total"], 12)
        with self.assertRaisesRegex(ValueError, "source_prefix_changed"):
            self.collect(
                *rows[:3], event("changed"), *rows[4:], finish(), response(), finish()
            )

    def test_scope_and_conflicting_replay(self) -> None:
        """Fail on forks, subagents, relabelling and conflicting primary receipts."""
        for edit in (
            {"id": "another"},
            {"source": "exec"},
            {"session_id": "another"},
            {"parent_thread_id": "parent"},
            {"forked_from_id": "parent"},
            {"source": {"subagent": "worker"}},
            {"thread_source": "subagent"},
        ):
            with self.subTest(edit=edit), self.assertRaises(PermissionError):
                self.collect({**HEADER, "payload": {**HEADER["payload"], **edit}})
        with self.assertRaises(ValueError):
            replace(self.binding, source_id="copy")
        with self.assertRaises(ValueError):
            replace(
                self.binding,
                attribution=replace(
                    self.binding.attribution, run_id="r", assignment_id="t", attempt=1
                ),
            )
        with self.assertRaises(RevisionConflict):
            self.collect(HEADER, start(), response(), response(value=7), finish())
        self.assertIsNone(self.summary()["totals"]["total"])
        self.collect(HEADER, start(), response(), finish())
        with self.assertRaises(RevisionConflict):
            self.collect(HEADER, start(), response(), finish(), response("late"))
        self.assertEqual(self.summary()["totals"]["total"], 12)

    def test_profile_collision_and_truncation(self) -> None:
        """Reject conflicting profile ownership and loss of a committed prefix."""
        self.collect(HEADER, start(), response(), finish())
        with self.assertRaisesRegex(ValueError, "source_truncated"):
            self.collect(HEADER, start())
        other = replace(self.binding, origin_id="other", profile="codex-exec-v1")
        self.path.write_bytes(b'{"type":"turn.started"}\n')
        with self.assertRaises(RevisionConflict):
            ProviderCollector().collect(self.path, other, self.service)
        self.assertEqual(self.summary()["totals"]["total"], 12)

    def test_first_import_race(self) -> None:
        """Only one origin/project may claim the same primary source."""
        self.path.write_bytes(
            b"".join(
                json.dumps(row).encode() + b"\n"
                for row in (HEADER, start(), response(), finish())
            )
        )
        other = replace(
            self.binding,
            origin_id="elsewhere",
            attribution=replace(self.binding.attribution, project_id="q"),
        )
        gate = Barrier(2)
        read = self.service.repository.get_cursor

        def simultaneous(origin: str, source: str) -> Any:
            prior = read(origin, source)
            gate.wait(timeout=15)
            return prior

        def compete(binding: CollectionBinding) -> str:
            try:
                ProviderCollector().collect(self.path, binding, self.service)
                return "accepted"
            except RevisionConflict:
                return "conflict"

        with patch.object(self.service.repository, "get_cursor", simultaneous):
            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(
                    pool.map(compete, [self.binding, other]), ["accepted", "conflict"]
                )
        self.assertEqual(
            sum(
                read(b.origin_id, b.source_id) is not None
                for b in (self.binding, other)
            ),
            1,
        )
        result: Row = self.service.summary(["p", "q"]).to_dict()
        self.assertEqual(result["totals"]["total"], 12)
        self.assertEqual(result["coverage"]["activity_intervals"], 1)
        self.assertEqual(result["coverage"]["declared_sources"]["partial"], 1)
