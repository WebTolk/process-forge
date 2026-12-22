"""Verify the monitor, conservative expiry and shutdown on the real Runtime adapters."""

from __future__ import annotations

import importlib
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock, patch

import pytest

from processforge_core.runtime import metrics
from processforge_core.runtime.metric_queries import ProjectCounts
from tests.work.test_work_repository import P

from .test_metric_queries import Measurements, prepared_project, register

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ModuleType, ModuleType, ModuleType]:
    """Load production adapters without starting any service or HTTP listener."""
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    core = importlib.import_module("processforge")
    service = importlib.import_module("pf_runtime.service")
    monitor = importlib.import_module("pf_runtime.monitor")
    return core, service, monitor


def _timestamp(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, timezone.utc)


def _assert_schema(value: dict[str, Any]) -> None:
    schema = json.loads(
        (ROOT / "schemas/runtime-metrics.schema.json").read_text(encoding="utf-8")
    )
    validator = importlib.import_module("jsonschema")
    validator.validate(value, schema, format_checker=validator.FormatChecker())


def test_independent_expiry_in_saved_monitor_snapshot(
    tmp_path: Path, adapters: tuple[ModuleType, ModuleType, ModuleType]
) -> None:
    """A saved document expires with its oldest contribution while fresh B survives."""
    source = Measurements(tmp_path)
    source.selections[P, "workers"] = prepared_project(
        P, "workers", {"running": 2}, now=0
    )
    sample = source.capture()
    with (
        patch("sqlite3.connect", side_effect=AssertionError("database")),
        patch("os.scandir", side_effect=AssertionError("directory")),
        patch.object(Path, "open", side_effect=AssertionError("file")),
        patch("time.time", side_effect=AssertionError("implicit wall clock")),
    ):
        first = metrics.report(sample, "runtime", now=40)
        assert first and first == metrics.report(sample, "runtime", now=40)
        later = metrics.report(sample, "runtime", now=50)
        assert later
        assert metrics.report(sample, "runtime", now=86) is None
        assert metrics.report(sample, "runtime", now=39) is None
        assert metrics.report(sample, "other", now=40) is None

    saved = first["snapshot"]
    _assert_schema(saved)
    _assert_schema(later["snapshot"])
    assert saved["observed_at"] == _timestamp(0).isoformat()
    assert saved["groups"]["workers"]["counts"] == {"running": 3}
    assert metrics.project(saved, "runtime", now=45)
    assert metrics.project(saved, "runtime", now=50) is None
    assert later["projects"][P]["workers"] == {
        "age_seconds": 50,
        "lag_seconds": 40,
        "status": "stale",
        "observed": None,
    }
    assert later["projects"]["project"]["workers"] == {
        "age_seconds": 10,
        "lag_seconds": 0,
        "status": "complete",
        "observed": {"running": 1},
    }
    renewed = later["snapshot"]
    assert renewed["observed_at"] == _timestamp(40).isoformat()
    assert renewed["groups"]["workers"]["observed"] == {"running": 1}
    assert renewed["groups"]["workers"]["counts"] == {"running": None}
    assert renewed["groups"]["work"]["counts"]["in_progress"] == 4

    core, service, monitor = adapters
    root = source.workplace
    state = service.base_state(
        root,
        core,
        instance_id="runtime",
        status="ready",
        endpoint="http://127.0.0.1:12345",
    )
    service.write_json_atomic(
        service.lock_path(root), {"pid": os.getpid(), "instance_id": "runtime"}
    )

    def display(now: int, snapshot: dict[str, Any]) -> dict[str, Any]:
        clock = _timestamp(now)
        service.write_json_atomic(
            service.service_path(root),
            {
                **state,
                "started_at": _timestamp(0).isoformat(),
                "updated_at": clock.isoformat(),
                "metrics": snapshot,
            },
        )
        return monitor.collect_snapshot(
            root,
            "1.1.0",
            now=clock,
            alive=lambda _: True,
            probe=lambda _: (True, "ready"),
        )

    assert display(40, saved)["metrics"]["groups"]["workers"]["counts"]["running"] == 3
    expired = display(50, saved)
    assert expired["runtime"]["lifecycle"] == "ready"
    assert expired["metrics"] is None and "metrics_unavailable" in expired["issues"]
    assert (
        display(50, renewed)["metrics"]["groups"]["workers"]["observed"]["running"] == 1
    )


@pytest.mark.parametrize(("count", "complete"), [(0, True), (2, False)])
def test_zero_partial_and_future(tmp_path: Path, count: int, complete: bool) -> None:
    """A zero or a lower bound also limits expiry, a future or foreign sample cannot contribute."""
    source = Measurements(tmp_path)
    key = P, "workers"
    binding, reading = prepared_project(P, "workers", {"running": count}, now=0)
    assert isinstance(reading, ProjectCounts)
    source.selections[key] = binding, replace(reading, complete=complete)
    saved = source.render()["snapshot"]
    _assert_schema(saved)
    assert saved["observed_at"] == _timestamp(0).isoformat()
    assert saved["groups"]["workers"]["observed"] == {"running": 1 + count}
    assert saved["groups"]["workers"]["counts"]["running"] == (1 if complete else None)
    for value, status in (
        (replace(reading, observed_at=41), "invalid"),
        (replace(reading, instance_id="other"), "unavailable"),
    ):
        source.selections[key] = binding, value
        shown = source.render()
        assert shown["projects"][P]["workers"]["status"] == status
        assert shown["snapshot"]["groups"]["workers"]["observed"] == {"running": 1}
        assert shown["snapshot"]["groups"]["workers"]["counts"] == {"running": None}


def test_project_failure_does_not_hide_workers_or_permit_shutdown(
    tmp_path: Path, adapters: tuple[ModuleType, ModuleType, ModuleType]
) -> None:
    """Keep reading B on a selection error in A and deny an unsafe stop after B exits."""
    core, service, _ = adapters
    workplace, a, b = tmp_path / "workplace", tmp_path / "a", tmp_path / "b"
    workplace.mkdir()
    register(workplace, a, "a")
    register(workplace, b, "b")
    broken = a / ".pf/data/execution-storage.json"
    broken.parent.mkdir(exist_ok=True)
    broken.write_text("{}", encoding="utf-8")
    relative = ".pf/runtime/agent-runs/task/attempt/status.json"
    for project in (a, b):
        service.write_json_atomic(project / relative, {"status": "running"})
    roots = [a, b]
    runtime = service.RuntimeProcess(workplace, core, interval=2)
    runtime.state.update(
        status="ready", health="ready", endpoint="http://127.0.0.1:12345"
    )
    service.write_json_atomic(
        service.lock_path(workplace),
        {"pid": os.getpid(), "instance_id": runtime.instance_id},
    )
    runtime.save()
    assert runtime.active_worker_count(roots) is None
    _, registrations, complete = metrics.registered_projects(workplace)
    assert complete
    runtime.publish_metrics(roots, registration=registrations, coverage=complete)
    group = runtime.state["metrics"]["groups"]["workers"]
    assert group["coverage"] == "partial"
    assert group["counts"] == {"running": None}
    assert group["observed"] == {"running": 1}
    assert runtime.state["scheduler"]["jobs"]["metrics"]["last_result"] == "ok"

    for project in (a, b):
        service.write_json_atomic(project / relative, {"status": "completed"})
    with patch.object(metrics, "observe", wraps=metrics.observe) as observe:
        result = runtime.request_shutdown(
            guarded=True, expected_instance_id=runtime.instance_id
        )
        observe.assert_called_once()
        assert observe.call_args.args[0] == "workers"
    assert result == "runtime_busy_or_activity_unknown"
    assert runtime.state["status"] == "ready"
    assert not runtime.shutdown_check

    broken.unlink()
    service.write_json_atomic(b / relative, {"status": "running"})
    assert runtime.active_worker_count(roots) == 1
    runtime.publish_metrics(roots, registration=registrations, coverage=complete)
    assert runtime.state["metrics"]["groups"]["workers"]["counts"] == {"running": 1}

    cycle = Mock()
    cycle.is_set.return_value = False
    cycle.wait.return_value = True
    with (
        patch.object(runtime, "stop_event", cycle),
        patch.object(
            metrics, "collect", side_effect=RuntimeError("collector failed")
        ) as collect,
    ):
        runtime.metrics_loop()
        collect.assert_called_once()
    state = service.read_json(service.service_path(workplace))
    assert "metrics" not in state
    assert state["scheduler"]["jobs"]["metrics"]["last_result"] == "failed"


def test_legacy_presence_ttl_equality(
    tmp_path: Path, adapters: tuple[ModuleType, ModuleType, ModuleType]
) -> None:
    """The legacy presence reader keeps its strict age-greater-than-TTL rule."""
    core, service, _ = adapters
    service.write_json_atomic(
        core.agent_presence_path(tmp_path, "test", "session"),
        {
            "agent_id": "test",
            "session_id": "session",
            "status": "online",
            "last_seen_at": _timestamp(30).isoformat(),
            "heartbeat_ttl_seconds": 10,
        },
    )
    assert (
        metrics.observe("sessions", tmp_path, [], core, now=40)["counts"]["online"] == 1
    )
    assert (
        metrics.observe("sessions", tmp_path, [], core, now=41)["counts"]["stale"] == 1
    )
