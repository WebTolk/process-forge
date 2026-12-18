"""Profile isolated Inspector ticks and verify their SQL and delivery effects."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from platform import python_version, system
from typing import Any
from unittest.mock import patch

if __name__ == "__main__":
    ROOT = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(ROOT / name) for name in ("tests", "tools", "src")]

from smoke_hook_outbox_delivery import verify
from smoke_hook_sqlite_support import event_path

from processforge_core.agents.hook_outbox import delivery_key
from runtime_profile.meter import measure
from runtime_profile.scenario import Tick, TickResult, run_scenario

EVENT = "supervisor.tick.completed"
PHASES = ("idle", "refusal", "recovered")
REPORT = Path(".pf/runtime/supervisor/last-tick-report.md")


@dataclass(frozen=True)
class Sample:
    """Keep only counters and local fingerprints, never raw event data."""

    counters: dict[str, int]
    data: bytes
    report: bytes


@contextmanager
def isolated_device(root: Path) -> Iterator[None]:
    """Keep device settings local to the fixture, including child commands."""
    root = root.resolve()
    with patch.dict(
        os.environ,
        LOCALAPPDATA=str(root / "localappdata"),
        XDG_CONFIG_HOME=str(root / "config"),
    ):
        yield


def last_admission(database: Path) -> int:
    """Read the high-water mark without holding a connection across the tick."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as sql:
        row = sql.execute("SELECT coalesce(max(seq), 0) FROM admissions").fetchone()
        return int(row[0])


def tick_event(database: Path, after: int) -> tuple[dict[str, Any], int]:
    """Require one new recorded tick, matching admission and completed dispatch."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as sql:
        rows = sql.execute(
            "SELECT e.event_id, e.record, a.payload_hash, d.event_id "
            "FROM events e LEFT JOIN admissions a USING(seq, event_id) "
            "LEFT JOIN pending_dispatch d ON d.event_id = e.event_id "
            "WHERE e.seq > ? AND e.event_type = ?",
            (after, EVENT),
        ).fetchall()
    assert len(rows) == 1, "expected exactly one new tick"
    event_id, record, digest, pending = rows[0]
    raw = record.encode("utf-8")
    assert hashlib.sha256(raw).hexdigest() == digest and pending is None
    event = json.loads(raw)
    assert event["event_id"] == event_id and event["event_type"] == EVENT
    return event, len(raw)


def deliveries(
    project: Path, event: dict[str, Any], subscribed: bool
) -> dict[str, int]:
    """Count only this event, even when the wildcard receives other events."""
    hooks = project / ".pf/runtime/hooks"
    receipts = hooks / "results"
    outbox = hooks / "outbox"
    costs = {"outbox_files": 0, "outbox_bytes": 0, "receipt_bytes": 0}
    # Onboarding can leave older WTAICC deliveries in the same project.
    for target in ("exact", "wildcard", "wtaicc-outbox"):
        key = delivery_key(event["event_id"], target)
        receipt = receipts / f"{key}.json"
        directory = outbox / "wtaicc" if target == "wtaicc-outbox" else outbox
        path = directory / f"{key}.outbox.json"
        if not subscribed or target == "wtaicc-outbox":
            assert not receipt.exists() and not path.exists()
            continue
        assert project / json.loads(receipt.read_bytes())["outbox"] == path
        assert verify(project, receipt, target)["event"] == event
        costs["outbox_files"] += 1
        costs["outbox_bytes"] += path.stat().st_size
        costs["receipt_bytes"] += receipt.stat().st_size
    return costs


def summarize(series: list[Sample]) -> dict[str, Any]:
    """Separate the first pass from totals for the subsequent calls."""
    totals: Counter[str] = Counter()
    for sample in series[1:]:
        totals.update(sample.counters)
    return {
        "first": series[0].counters,
        "repeats": len(series) - 1,
        "repeat_totals": dict(totals),
        "distinct_data": len({sample.data for sample in series}),
        "distinct_reports": len({sample.report for sample in series}),
        "repeat_distinct_data": len({sample.data for sample in series[1:]}),
        "repeat_distinct_reports": len({sample.report for sample in series[1:]}),
    }


def profile(
    root: Path, *, repeats: int, subscribed: bool, instrumented: bool
) -> dict[str, Any]:
    """Run one fresh project. Keep evidence reads outside the measured call."""
    samples: dict[str, list[Sample]] = {phase: [] for phase in PHASES}

    def observe(project: Path, phase: str, tick: Tick) -> TickResult:
        """Observe exactly one host call and check its durable output."""
        database = event_path(project)
        assert database == project / ".pf/data/pf.sqlite3"
        cursor = last_admission(database)
        result, costs = measure(tick, instrumented=instrumented)
        event, size = tick_event(database, cursor)
        (item,) = result[0]["projects"]
        data = event["data"]
        assert "dispatch_failures" not in item and data == item["inspector_result"]
        assert Path(data["report"]) == REPORT
        report = (project / REPORT).read_bytes()
        assert report.startswith(b"# Supervisor Tick Report")
        if instrumented:
            assert costs["sql_statements"] > 0 and costs["report_writes"] == 1
        costs.update(event_rows=1, event_bytes=size, report_bytes=len(report))
        for key in ("observed", "historical_observed", "recovery_required", "failed"):
            costs[key] = len(data[key])
        costs.update(deliveries(project, event, subscribed))
        content = json.dumps(data, sort_keys=True).encode()
        samples[phase].append(
            Sample(
                costs, hashlib.sha256(content).digest(), hashlib.sha256(report).digest()
            )
        )
        return result

    with isolated_device(root):
        run_scenario(root, repeats=repeats, subscribed=subscribed, observe=observe)
    assert all(len(series) == repeats + 1 for series in samples.values())
    return {
        "subscribed": subscribed,
        "instrumented": instrumented,
        "phases": {name: summarize(series) for name, series in samples.items()},
    }


def main() -> None:
    """Print a self-contained synthetic profile only after all checks pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=2)
    args = parser.parse_args()
    if not __debug__ or args.repeats < 1:
        parser.error("use assertions and at least one repeat per phase")
    cases = []
    for subscribed in (False, True):
        for instrumented in (False, True):
            with tempfile.TemporaryDirectory(prefix="pf-tick-") as directory:
                cases.append(
                    profile(
                        Path(directory).resolve(),
                        repeats=args.repeats,
                        subscribed=subscribed,
                        instrumented=instrumented,
                    )
                )
    result = {
        "os": system(),
        "python": python_version(),
        "sqlite": sqlite3.sqlite_version,
        "cases": cases,
    }
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
