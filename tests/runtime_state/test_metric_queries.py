"""Bounded metrics on a published registry and real, explicitly selected stores."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from processforge_core.agents.director_leases import (
    OWNER,
    DirectorLeases,
    LeaseHolder,
    lease_key,
)
from processforge_core.agents.presence_repository import (
    PRESENCE_OWNER,
    PRESENCE_SCHEMA,
    PresenceObservation,
    PresenceRepository,
)
from processforge_core.history.store import History
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.health import RuntimeHealth
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime.metric_queries import (
    ProjectCounts,
    ProjectSelection,
    ProjectSource,
    read_metrics,
)
from processforge_core.runtime.metrics import RuntimeMetrics, project, report
from processforge_core.runtime.state_contracts import ForeignSource, Source
from processforge_core.work.mutation_model import MutationError
from tests.executions.test_repository import make_harness
from tests.work.test_work_repository import Harness, P

from .workplace import prepared_workplace


def register(workplace: Path, root: Path, project_id: str) -> None:
    """Register a real project manifest in the disposable Host registry."""
    flow = root / ".pf"
    flow.mkdir(parents=True, exist_ok=True)
    (flow / "process-forge.yaml").write_text(
        json.dumps({"project": {"id": project_id}}), encoding="utf-8"
    )
    with ExecutionAdmission().workplace(workplace):
        HostRegistry(workplace).merge(
            {"projects": [{"project_root": str(root), "project_id": project_id}]}
        )


def prepared_project(
    project_id: str,
    name: str,
    counts: dict[str, int],
    *,
    now: int = 40,
    instance: str = "runtime",
) -> ProjectSelection:
    """Supply a named cached observation and a separate current binding."""
    source = ProjectSource(project_id, Source(name, str(uuid4()), 7), 2)
    return source, ProjectCounts(source, instance, now, counts, True)


class Measurements:
    """Use a real Work owner for A and a real execution owner for B."""

    def __init__(self, base: Path) -> None:
        """Provision both Workplace owners on the same database."""
        self.workplace = base / "workplace"
        self.workplace.mkdir()
        database, source = prepared_workplace(
            self.workplace, PRESENCE_OWNER, PRESENCE_SCHEMA
        )
        with History(self.workplace, "workplace").write_connection() as con:
            con.execute(
                "INSERT INTO runtime_state_sources(owner,generation) VALUES(?,1)",
                (OWNER,),
            )
        self.presence = PresenceRepository(database, source)
        self.leases = DirectorLeases(
            database, replace(source, owner=OWNER), clock=lambda: 10
        )
        self.a, self.b = base / "a", base / "b"
        register(self.workplace, self.a, P)
        register(self.workplace, self.b, "project")
        self.work = Harness(self.a)
        self.work.repo.apply(
            self.work.plan(
                [
                    ("run", "active", {"id": "active", "status": "in_progress"}),
                    ("run", "waiting", {"id": "waiting", "status": "blocked"}),
                    ("run", "closed", {"id": "closed", "status": "completed"}),
                    ("assignment", "other", {"id": "other", "status": "blocked"}),
                ]
            )
        )
        self.work.reset()
        self.execution = make_harness(self.b)
        self.execution.start()
        self.execution.driver.trace.clear()
        work_id = self.work.db.target.identity.store_id
        worker_id = self.execution.database.target.identity.store_id
        assert work_id and worker_id
        self.work_source = ProjectSource(P, Source("work", str(UUID(work_id)), 9), 2)
        self.worker_source = ProjectSource(
            "project", Source("workers", str(UUID(worker_id)), 9), 1
        )
        self.selections: dict[tuple[str, str], ProjectSelection] = {
            (P, "work"): (self.work_source, self.work.repo),
            (P, "workers"): prepared_project(P, "workers", {"running": 2}),
            ("project", "work"): prepared_project(
                "project", "work", {"in_progress": 3, "blocked": 0}
            ),
            ("project", "workers"): (self.worker_source, self.execution.repo),
        }

    def select(self, root: Path, key: str, name: str) -> ProjectSelection | None:
        """Reject unexpected routing before returning a selected group."""
        assert {P: self.a, "project": self.b}[key] == root
        return self.selections.get((key, name))

    def capture(self, **kwargs: Any) -> RuntimeMetrics:
        """Sample the two routes with explicit wall time."""
        return read_metrics(
            self.workplace,
            presence=self.presence,
            leases=self.leases,
            select=self.select,
            now=40,
            instance_id="runtime",
            interval_seconds=10,
            **kwargs,
        )

    def render(self, **kwargs: Any) -> dict[str, Any]:
        """Render a fresh observation through the production report."""
        result = report(self.capture(**kwargs), "runtime", now=40)
        assert result is not None
        return result


@pytest.fixture
def metrics(tmp_path: Path) -> Measurements:
    """Create one independent multi-project sample per scenario."""
    return Measurements(tmp_path)


def test_current_owners_and_limits(metrics: Measurements) -> None:
    """Count only current identities and observe expiration without writing."""
    obs = PresenceObservation(1, P, "test", 10)
    ledger = metrics.presence
    for session, until in (("x", 40), ("y", 50), ("z", 60)):
        ledger.check_in(
            "agent", session, obs, expected=0, message_id=session, fresh_until=until
        )
    ledger.heartbeat(
        "agent",
        "y",
        replace(obs, confirmed_at=11),
        expected=1,
        message_id="next",
        fresh_until=65,
    )
    ledger.check_out(
        "agent", "z", replace(obs, confirmed_at=12), expected=1, message_id="out"
    )
    holder = LeaseHolder("agent", "x", "access")
    for item, expires in (("one", 40), ("two", 65), ("three", 55)):
        lease = metrics.leases.grant(
            lease_key(P, "process", "run", "task", item),
            holder,
            expected_revision=0,
            message_id=item,
            expires_at=expires,
        )
        if item == "three":
            metrics.leases.release(lease, message_id="end")
    registry = HostRegistry(metrics.workplace)
    with ExecutionAdmission().workplace(metrics.workplace):
        registry.merge({"sessions": {"private": {"note": "PRIVATE_CANARY"}}})
    with sqlite3.connect(registry.path) as con:
        before = tuple(con.iterdump())
    with patch.object(
        HostRegistry, "snapshot", side_effect=AssertionError("legacy read")
    ):
        full = metrics.render()
        metrics.selections["project", "work"] = prepared_project(
            "project", "work", {"in_progress": 0, "blocked": 0}
        )
        metrics.selections[P, "workers"] = prepared_project(
            P, "workers", {"running": 0}
        )
        partial = metrics.render(limit=1)
    groups = full["snapshot"]["groups"]
    assert groups["registrations"]["counts"] == {"projects": 2, "sessions": 1}
    assert groups["sessions"]["counts"] == {"online": 1, "stale": 1, "offline": 1}
    assert groups["leases"]["counts"] == {"held": 1, "expired": 1, "inactive": 1}
    assert groups["work"]["counts"] == {"in_progress": 4, "blocked": 1}
    assert groups["workers"]["counts"] == {"running": 3}
    assert project(full["snapshot"], "runtime", now=40)
    for name in ("sessions", "leases", "work"):
        group = partial["snapshot"]["groups"][name]
        assert group["coverage"] == "partial"
        assert set(group["counts"].values()) == {None}
        assert sum(group["observed"].values()) == 1
    assert partial["projects"][P]["work"]["status"] == "partial"
    assert metrics.work.driver.write_count == 0
    assert any("work_entity_status" in sql for sql in metrics.work.driver.statements)
    assert not any("work_members" in sql for sql in metrics.work.driver.statements)
    assert not any("execution_history" in sql for sql in metrics.execution.driver.trace)
    with sqlite3.connect(registry.path) as con:
        assert tuple(con.iterdump()) == before
    serialized = json.dumps(full)
    for private in (
        "PRIVATE_CANARY",
        ledger.source.database_uuid,
        str(metrics.workplace),
    ):
        assert private not in serialized


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_entities SET generation=1 WHERE entity_id='active'",
        "UPDATE work_entities SET status_raw='blocked' WHERE entity_id='active'",
    ],
)
def test_checked_runs_recover_independently(metrics: Measurements, damage: str) -> None:
    """Refuse selected metadata damage even when the catalog itself remains ready."""
    h = metrics.work
    h.execute(damage)
    h.reset()
    with pytest.raises(MutationError):
        h.repo.run_counts(P, limit=8)
    result = metrics.render()
    assert h.driver.write_count == 0
    assert result["projects"][P]["work"]["status"] == "unavailable"
    assert result["projects"][P]["workers"]["status"] == "complete"
    groups = result["snapshot"]["groups"]
    assert groups["workers"]["counts"]["running"] == 3
    assert groups["work"]["observed"] == {"in_progress": 3, "blocked": 0}
    assert groups["work"]["counts"]["blocked"] is None
    h.execute(
        "UPDATE work_entities SET generation=2,status_raw='in_progress' WHERE entity_id='active'"
    )
    assert metrics.render()["snapshot"]["groups"]["work"]["counts"]["blocked"] == 1


@pytest.mark.parametrize("field", ["database_uuid", "generation", "storage_generation"])
def test_cached_binding_replaced(metrics: Measurements, field: str) -> None:
    """Do not renew a recent, positive sample when the selected source changes."""
    binding = metrics.worker_source
    saved = binding.read(
        metrics.execution.repo,
        instance_id="runtime",
        now=39,
        limit=10,
        deadline=time.monotonic() + 3,
    )
    key = ("project", "workers")
    if field == "storage_generation":
        current = replace(binding, storage_generation=0)
    elif field == "generation":
        current = replace(binding, source=replace(binding.source, generation=10))
    else:
        current = replace(
            binding, source=replace(binding.source, database_uuid=str(uuid4()))
        )
    metrics.selections[key] = current, saved
    refused = metrics.render()
    assert refused["projects"]["project"]["workers"]["status"] == "unavailable"
    assert refused["snapshot"]["groups"]["workers"]["observed"] == {"running": 2}
    assert refused["snapshot"]["groups"]["work"]["counts"]["in_progress"] == 4
    metrics.selections[key] = binding, saved
    assert metrics.render()["snapshot"]["groups"]["workers"]["counts"]["running"] == 3


def test_foreign_empty_store_and_workplace(
    metrics: Measurements, tmp_path: Path
) -> None:
    """Refuse a mismatched empty repository or a different healthy Workplace."""
    root = tmp_path / "other"
    root.mkdir()
    db, source = prepared_workplace(root, PRESENCE_OWNER, PRESENCE_SCHEMA)
    metrics.presence = PresenceRepository(db, source)
    empty = make_harness(metrics.b / ".pf")
    assert empty.repo.current().complete
    with pytest.raises(ForeignSource):
        metrics.worker_source.read(
            empty.repo,
            instance_id="runtime",
            now=40,
            limit=10,
            deadline=time.monotonic() + 3,
        )
    metrics.selections[(P, "workers")] = (
        replace(metrics.worker_source, project_id=P),
        empty.repo,
    )
    result = metrics.render()
    groups = result["snapshot"]["groups"]
    assert groups["sessions"]["counts"]["online"] is None
    assert groups["leases"]["counts"]["held"] == 0
    assert groups["workers"]["observed"]["running"] == 1
    assert result["projects"][P]["workers"]["status"] == "unavailable"


def test_registration_and_global_health(metrics: Measurements) -> None:
    """Keep local gaps separate from registry faults and shared scheduler errors."""
    health = RuntimeHealth()
    health.shared("tick", "scheduler_tick_failed")
    health.project(metrics.a, P, "projection", "project_unavailable")
    service: dict[str, Any] = {"status": "ready", "instance_id": "runtime"}
    health.publish(service)
    assert [issue["project_id"] for issue in service["project_warnings"]] == [P]
    missing = metrics.a / ".pf/process-forge.yaml"
    saved = missing.read_bytes()
    missing.unlink()
    partial = metrics.render(service_state=service)
    assert partial["registration_fault"] is None
    assert partial["projects"][P]["work"]["status"] == "unavailable"
    assert partial["projects"]["project"]["workers"]["status"] == "complete"
    assert partial["health"] == "degraded"
    missing.write_bytes(saved)
    health.project(metrics.a, P, "projection", None)
    health.publish(service)
    recovered = metrics.render(service_state=service)
    assert recovered["scheduler_failed"] is True
    assert service["project_warnings"] == []
    assert recovered["snapshot"]["groups"]["workers"]["counts"] == {"running": 3}
    assert "scheduler_tick_failed" not in json.dumps(recovered)
    health.shared("tick", None)
    health.publish(service)
    assert metrics.render(service_state=service)["scheduler_failed"] is False
    register(metrics.workplace, metrics.a.parent / "private", "private/unsafe")
    fault = metrics.render()
    assert fault["registration_fault"] == "project_identity_invalid"
    assert "private/unsafe" not in json.dumps(fault)
    assert fault["snapshot"]["groups"]["work"]["coverage"] == "partial"


def test_failures_are_scoped(metrics: Measurements) -> None:
    """Distinguish a missing reading, failed owner, expired local budget and global failure."""
    del metrics.selections[(P, "workers")]
    metrics.work.driver.fail_reads = True
    result = metrics.render()
    assert result["projects"][P]["workers"]["status"] == "missing"
    assert result["projects"][P]["work"]["status"] == "unavailable"
    assert result["snapshot"]["groups"]["workers"]["observed"] == {"running": 1}
    metrics.work.driver.fail_reads = False
    with patch.object(metrics.work.repo, "run_counts", side_effect=TimeoutError):
        bounded = metrics.render()
    assert bounded["snapshot"]["groups"]["work"]["issues"] == ["budget"]
    assert bounded["projects"]["project"]["work"]["status"] == "complete"
    with patch.object(HostRegistry, "published_snapshot", side_effect=TimeoutError):
        failed = metrics.render()
    assert failed["registration_fault"] == "host_registration_budget_exceeded"
    assert failed["projects"] == {}
    assert failed["snapshot"]["groups"]["workers"]["counts"]["running"] is None
    with patch.object(
        metrics.work.repo, "run_counts", side_effect=RuntimeError("unexpected")
    ):
        with pytest.raises(RuntimeError, match="unexpected"):
            metrics.capture()


def test_readiness_coverage_and_zero(metrics: Measurements) -> None:
    """Keep SQL import, confirmed zero, tombstones and incomplete current sets distinct."""
    project = "project"
    work = metrics.work
    work.execute("UPDATE work_entities SET deleted=1 WHERE entity_id='waiting'")
    assert work.repo.run_counts(P, limit=1).complete
    assert work.repo.run_counts(P, limit=1).blocked == 0
    work.execute("UPDATE work_entities SET deleted=1 WHERE entity_id='active'")
    assert metrics.render()["projects"][P]["work"]["observed"] == {
        "in_progress": 0,
        "blocked": 0,
    }
    work.execute("UPDATE work_state SET active_coverage='unknown'")
    assert metrics.render()["projects"][P]["work"]["status"] == "unavailable"
    metrics.selections[P, "workers"] = prepared_project(P, "workers", {"running": 0})
    metrics.execution.start("second", token="c" * 32)
    active = metrics.render(limit=1)
    assert active["projects"][project]["workers"]["status"] == "partial"
    assert active["snapshot"]["groups"]["workers"]["observed"] == {"running": 1}
    importing = make_harness(metrics.b / ".pf", importing=True)
    store_id = importing.database.target.identity.store_id
    assert store_id
    current = ProjectSource(project, Source("workers", str(UUID(store_id)), 9), 0)
    metrics.selections[project, "workers"] = current, importing.repo
    unavailable = metrics.render()
    assert unavailable["projects"][project]["workers"]["status"] == "unavailable"
    assert unavailable["snapshot"]["groups"]["workers"]["counts"] == {"running": None}


def test_unpublished_registration_has_no_fallback(metrics: Measurements) -> None:
    """A legacy Host cache is not proof of a published registry for this path."""
    with (
        patch.object(HostRegistry, "published_snapshot", return_value=None),
        patch.object(
            HostRegistry, "snapshot", side_effect=AssertionError("legacy read")
        ),
    ):
        result = metrics.render()
    assert result["projects"] == {}
    assert result["registration_fault"] == "host_registration_unavailable"
    assert result["snapshot"]["groups"]["registrations"]["coverage"] == "partial"
    assert result["snapshot"]["groups"]["work"]["counts"]["in_progress"] is None
