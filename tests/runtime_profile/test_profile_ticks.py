"""Exercise the tick evidence checks with deliberately incomplete SQL records."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from processforge_core.configuration.device import DeviceConfigurationSource
from processforge_core.process_event_journal import SCHEMA

from . import profile_ticks
from .profile_ticks import EVENT, Sample, summarize, tick_event


def test_device_path_restored_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolate device resolution before setup and restore it even on failure."""
    for name in ("LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "outside"))
    original = DeviceConfigurationSource.default_path()

    def fail_setup(root: Path, **options: object) -> None:
        """Check the device path at the first fixture operation."""
        assert DeviceConfigurationSource.default_path().is_relative_to(root)
        raise RuntimeError("fixture failed")

    monkeypatch.setattr(profile_ticks, "run_scenario", fail_setup)
    with pytest.raises(RuntimeError, match="fixture failed"):
        profile_ticks.profile(
            tmp_path / "fixture", repeats=1, subscribed=False, instrumented=False
        )
    assert DeviceConfigurationSource.default_path() == original


def test_tick_requires_fresh_complete_admission(tmp_path: Path) -> None:
    """Reject pending, stale and damaged records even if their type matches."""
    database = tmp_path / "events.db"
    event = {"event_id": "first", "event_type": EVENT, "data": {"note": "тик"}}
    record = json.dumps(event, ensure_ascii=False)
    raw = record.encode()
    with closing(sqlite3.connect(database, isolation_level=None)) as sql:
        for statement in SCHEMA:
            sql.execute(statement)
        sql.execute(
            "INSERT INTO admissions VALUES (1, 'first', ?)",
            (hashlib.sha256(raw).hexdigest(),),
        )
        sql.execute(
            "INSERT INTO events VALUES (1, 'first', ?, '', '', '', '', '', ?)",
            (EVENT, record),
        )
        sql.execute("INSERT INTO pending_dispatch VALUES ('first', 1, ?)", (record,))
        with pytest.raises(AssertionError):
            tick_event(database, 0)
        sql.execute("DELETE FROM pending_dispatch")
        assert tick_event(database, 0) == (event, len(raw))
        with pytest.raises(AssertionError, match="exactly one"):
            tick_event(database, 1)
        sql.execute("UPDATE events SET record = '{}'")
        with pytest.raises(AssertionError):
            tick_event(database, 0)


def test_summary_separates_first_pass_and_repeated_values() -> None:
    """Keep row costs, content changes and first-pass timings independent."""
    samples = [
        Sample({"wall_ns": 10, "event_rows": 1}, b"a", b"x"),
        Sample({"wall_ns": 2, "event_rows": 1}, b"b", b"x"),
        Sample({"wall_ns": 3, "event_rows": 1}, b"b", b"x"),
    ]
    assert summarize(samples) == {
        "first": {"wall_ns": 10, "event_rows": 1},
        "repeats": 2,
        "repeat_totals": {"wall_ns": 5, "event_rows": 2},
        "distinct_data": 2,
        "distinct_reports": 1,
        "repeat_distinct_data": 1,
        "repeat_distinct_reports": 1,
    }
