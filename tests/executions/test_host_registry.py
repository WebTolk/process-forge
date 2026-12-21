"""Exercise the workplace registry through native worker, observation and recovery paths."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import processforge as core
import pytest
from pf_runtime import host

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.database import SQLiteDriver
from processforge_core.executions.model import ExecutionError
from processforge_core.runtime import metrics
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
from processforge_core.runtime_service_state import RuntimeServiceStateWriter

from .test_admission import first_start_project as first_start_project
from .test_lifecycle import sql_cli_fixture as sql_cli_fixture
from .test_repository import isolated_path as isolated_path


def seed(registry, routes, count, **extra):
    """Populate a legacy Host registry with session data for import checks."""
    sessions = {
        f"session-{n}": {
            "cache_only": True,
            "project_id": "neighbor",
            "last_seen_at": "2026-01-02",
            "number": n,
        }
        for n in range(count)
    }
    value = {"projects": routes, "sessions": sessions, **extra}
    original = json.dumps(value, separators=(",", ":")).encode()
    registry.selector.parent.mkdir(parents=True, exist_ok=True)
    registry.selector.write_bytes(original)
    return original


@pytest.mark.parametrize(
    ("known", "count"), [(True, 1000), (True, 100000), (False, 100000)]
)
def test_real_worker_and_indexed_read_after_legacy_import(
    sql_cli_fixture, known, count, monkeypatch
):
    """Run a real worker after legacy import and check the indexed lookup."""
    root, repository, args, _driver = sql_cli_fixture
    workplace = root / "wp"
    manifest = workplace / "workplace.yaml"
    write_yaml_file(manifest, {"schema_version": 1})
    write_yaml_file(
        root / ".pf/process-forge.local.yaml",
        {"workplace": {"manifest": str(manifest)}},
    )
    assert core.command_worker_run_prepare(args) == 0
    other = workplace.parent / "neighbor"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    routes = [host.route_project(str(other), workplace, core)]
    if known:
        routes.append(host.route_project(str(root), workplace, core))
    registry = HostRegistry(workplace)
    original = seed(registry, routes, count)
    if count == 100000:
        assert len(original) > 4 * 1024**2
    assert core.command_worker_run_start(args) == 0
    finished = repository.load_latest("run", "task")
    assert finished.phase == "absent" and finished.outcome == "completed"
    assert (root / ".pf/artifacts/report.md").read_text() == "# fixture result"
    identity = json.loads(registry.selector.read_bytes())
    assert identity[0] == "processforge-host-sqlite-v1"
    assert registry.selector.stat().st_size < 128
    assert registry.witness.read_text() == identity[1]
    archive = registry.directory / (
        "legacy-" + hashlib.sha256(original).hexdigest() + "-state.json"
    )
    assert archive.read_bytes() == original
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM host_sessions").fetchone() == (count,)
        assert (
            json.loads(
                db.execute(
                    "SELECT record FROM host_sessions WHERE session_id=?",
                    ("session-0",),
                ).fetchone()[0]
            )["number"]
            == 0
        )
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    statements: list[str] = []
    connect = SQLiteDriver._connect

    def trace(self, *args, **kwargs):
        con = connect(self, *args, **kwargs)
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(SQLiteDriver, "_connect", trace)
    with core._worker_start_admission(root):
        assert ExecutionAdmission.held(root, workplace)
    roots, registration, complete = metrics.registered_projects(workplace)
    assert complete and set(roots) == {root, other}
    assert registration["counts"] == {"projects": 2, "sessions": count}
    assert any("FROM host_projects" in query for query in statements)
    assert not any(
        "FROM host_sessions" in query or "FROM host_captures" in query
        for query in statements
    )
    assert host.load_state(workplace)["sessions"] == {}
    assert len(host.load_state(workplace, sessions=True)["sessions"]) == count


def _published_pair(first_start_project, *, legacy=False):
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    other = project.parent / "Different Folder"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    route = host.route_project(str(other), workplace, driver)
    selected = host.route_project(str(project), workplace, driver)
    if legacy:
        del route["project_id"]
        del selected["project_id"]
    seed(registry, [route, selected], 1)
    with driver._worker_start_admission(project):
        assert ExecutionAdmission.held(project, workplace)
    return registry, other


def _publication(registry):
    return (
        registry.path.read_bytes(),
        registry.selector.read_bytes(),
        registry.witness.read_bytes(),
    )


def test_selected_but_unpublished_registry_requires_full_recovery(first_start_project):
    """Keep both failed starts from committing an interrupted publication."""
    driver, project, workplace = first_start_project
    registry, other = _published_pair(first_start_project)
    with closing(sqlite3.connect(registry.path)) as db, db:
        db.execute("UPDATE host_control SET published=0")
    parked = other.rename(other.with_name("parked"))
    before = _publication(registry)
    assert not metrics.registered_projects(workplace)[2]
    for _ in range(2):
        with pytest.raises(ExecutionError, match="execution_activity_unknown"):
            with driver._worker_start_admission(project):
                pytest.fail("unpublished routes admitted a worker")
        assert _publication(registry) == before
        assert not ExecutionAdmission.held(project, workplace)
    parked.rename(other)
    with driver._worker_start_admission(project):
        assert ExecutionAdmission.held(project, workplace)
    with closing(sqlite3.connect(registry.path)) as db:
        assert db.execute("SELECT published FROM host_control").fetchone() == (1,)
    assert _publication(registry)[1:] == before[1:]
    assert metrics.registered_projects(workplace)[2]


def test_legacy_neighbor_keeps_sql_identity_through_tick(
    first_start_project, monkeypatch
):
    """Keep the original SQL key and JSON when only the other project ticks."""
    driver, project, workplace = first_start_project
    registry, other = _published_pair(first_start_project, legacy=True)

    def neighbor():
        with closing(sqlite3.connect(registry.path)) as db:
            return db.execute(
                "SELECT project_id,root,bytes,record FROM host_projects WHERE root=?",
                (str(other),),
            ).fetchone()

    original = neighbor()
    assert original[0] == "neighbor" and "project_id" not in json.loads(original[3])
    parked = other.rename(other.with_name("parked"))
    state = host.load_state(workplace)
    result = metrics.inspect_registration(state, budget=metrics.Budget())
    assert result.project_ids == {project: "project", other: "neighbor"}
    assert result.roots == [project] and result.fault is None
    assert result.unavailable == {other: "project_manifest_unavailable"}
    assert result.registration["counts"] == {"projects": None, "sessions": None}
    assert result.registration["observed"] == {"projects": 2, "sessions": 1}
    assert metrics.registration_routes(state, budget=metrics.Budget()) == (
        result.roots,
        result.registration,
        False,
    )
    serialized = json.loads(json.dumps(state))
    assert json.loads(original[3]) in serialized["projects"]
    assert metrics.inspect_registration(serialized, budget=metrics.Budget()).fault
    stat = Path.stat

    def deny_neighbor(path, *args, **kwargs):
        if path == other or other in path.parents:
            pytest.fail("local admission or tick probed the unavailable project")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as watch:
        watch.setattr(Path, "stat", deny_neighbor)
        with driver._worker_start_admission(project):
            assert ExecutionAdmission.held(project, workplace)
        payload, status = host.tick_payload(
            workplace, [project], driver, projection=False, presence=False
        )
        assert status == 0 and payload["projects"][0]["project_id"] == "project"
        with ExecutionAdmission().workplace(workplace):
            registry.merge({"projects": [], "sessions": {"another": {}}})
    assert neighbor() == original
    assert registry.snapshot()["session_count"] == 2
    assert host.load_state(workplace)["schema_version"] == 2
    parked.rename(other)
    assert metrics.registered_projects(workplace)[2]


@pytest.mark.parametrize(
    "damage",
    ["key", "root", "size", "record", "owner", "uuid", "witness", "selector"],
)
def test_invalid_publication_refuses_exact_start(first_start_project, damage):
    """Reject inconsistent shared data even if the selected route is intact."""
    driver, project, workplace = first_start_project
    registry, other = _published_pair(first_start_project)
    with closing(sqlite3.connect(registry.path)) as db, db:
        if damage == "key":
            db.execute(
                "UPDATE host_projects SET project_id='wrong' "
                "WHERE project_id='neighbor'"
            )
        elif damage == "root":
            db.execute(
                "UPDATE host_projects SET root=? WHERE project_id='neighbor'",
                (str(other.with_name("moved")),),
            )
        elif damage == "size":
            db.execute(
                "UPDATE host_projects SET bytes=bytes-1 WHERE project_id='neighbor'"
            )
        elif damage == "record":
            db.execute(
                "UPDATE host_projects SET bytes=2,record='[]' "
                "WHERE project_id='neighbor'"
            )
        elif damage == "owner":
            db.execute(
                "INSERT INTO host_properties VALUES('workplace_root', ?)",
                (json.dumps(str(project)),),
            )
        elif damage == "uuid":
            db.execute("UPDATE pf_store_meta SET store_id=?", ("0" * 32,))
        elif damage == "witness":
            registry.witness.write_bytes(b"0" * 32)
        else:
            registry.selector.write_bytes(b"{}")
    before = _publication(registry)
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        with driver._worker_start_admission(project):
            pytest.fail("invalid registry admitted a worker")
    assert not metrics.registered_projects(workplace)[2]
    assert _publication(registry) == before


def test_unavailable_neighbor_blocks_new_routes_and_legacy_import(first_start_project):
    """A missing neighbor permits neither initial import nor a new registration."""
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    other = project.parent / "neighbor"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    original = seed(registry, [host.route_project(str(other), workplace, driver)], 1)
    parked = other.rename(other.with_name("parked"))
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        with driver._worker_start_admission(project):
            pytest.fail("partial import admitted a worker")
    args = argparse.Namespace(workplace=str(workplace), project_root=[str(project)])
    with pytest.raises(ExecutionError, match="^execution_activity_unknown$"):
        host.command_init(args, driver)
    assert registry.selector.read_bytes() == original
    assert not registry.witness.exists() and not registry.path.exists()
    parked.rename(other)
    with ExecutionAdmission().workplace(workplace):
        registry.ensure()
    other.rename(parked)
    before = _publication(registry)
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        with driver._worker_start_admission(project):
            pytest.fail("incomplete coverage admitted a new route")
    assert _publication(registry) == before


def test_init_and_merge_keep_missing_registry_diagnostic(first_start_project):
    """Report retained migration evidence before trying to publish a new route."""
    from processforge_core.maintenance.contracts import MaintenanceError

    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    previous = workplace / "maintenance/history-v1"
    previous.mkdir(parents=True)
    response = driver.native_action_result(
        [
            "runtime-host",
            "init",
            "--workplace",
            str(workplace),
            "--project-root",
            str(project),
        ]
    )
    assert response.exit_code == 1
    assert response.output.strip() == "FAIL: history_workplace_registry_missing"
    with pytest.raises(MaintenanceError, match="^history_workplace_registry_missing$"):
        host.save_state(workplace, {"projects": [], "sessions": {}}, driver)
    assert previous.is_dir()
    assert not any(
        path.exists() for path in (registry.path, registry.selector, registry.witness)
    )


def test_init_and_partial_merge_require_the_whole_registry(first_start_project):
    """Block an alternate registration until every published route is available."""
    driver, project, workplace = first_start_project
    registry, other = _published_pair(first_start_project, legacy=True)
    extra = project.parent / "third"
    write_yaml_file(extra / ".pf/process-forge.yaml", {"project": {"id": "third"}})
    args = argparse.Namespace(workplace=str(workplace), project_root=[str(extra)])
    route = host.route_project(str(extra), workplace, driver)
    parked = other.rename(other.with_name("parked"))
    before = _publication(registry)

    with pytest.raises(ExecutionError, match="^execution_activity_unknown$"):
        host.command_init(args, driver)
    assert _publication(registry) == before
    refusal = driver.native_action_result(
        [
            "runtime-host",
            "init",
            "--workplace",
            str(workplace),
            "--project-root",
            str(extra),
        ]
    )
    assert refusal.exit_code == 1
    assert refusal.output.strip() == "FAIL: execution_activity_unknown"
    assert _publication(registry) == before
    with ExecutionAdmission().workplace(workplace):
        with pytest.raises(ValueError, match="incomplete host project coverage"):
            registry.merge({"projects": [route], "sessions": {"rejected": {}}})
    assert _publication(registry) == before
    with driver._worker_start_admission(project):
        assert ExecutionAdmission.held(project, workplace)
    assert _publication(registry) == before

    parked.rename(other)
    assert host.command_init(args, driver) == 0
    result = metrics.inspect_registration(registry.snapshot(), budget=metrics.Budget())
    assert result.complete
    assert result.project_ids == {project: "project", other: "neighbor", extra: "third"}
    assert result.registration["counts"] == {"projects": 3, "sessions": 1}
    assert _publication(registry)[1:] == before[1:]


def test_partial_refresh_rejects_stale_identity_and_excess_bytes(first_start_project):
    """Keep the original publication on a stale or oversized metadata refresh."""
    driver, project, workplace = first_start_project
    registry, _other = _published_pair(first_start_project, legacy=True)
    route = host.route_project(str(project), workplace, driver)
    with closing(sqlite3.connect(registry.path)) as db:
        size = db.execute("SELECT SUM(bytes) FROM host_projects").fetchone()[0]
    before = _publication(registry)
    with ExecutionAdmission().workplace(workplace):
        stale = {**route, "project_id": "wrong"}
        with pytest.raises(ValueError, match="conflicting host project route"):
            registry.merge({"projects": [stale]})
        # The source fits exactly. Adding the explicit ID would exceed the limit.
        with pytest.raises(TimeoutError):
            registry.merge({"projects": [route]}, budget=metrics.Budget(bytes_=size))
    assert _publication(registry) == before


def test_merge_pins_the_checked_routes(first_start_project, monkeypatch):
    """Reject a changed SQL source and never publish a substituted input."""
    driver, project, workplace = first_start_project
    registry, other = _published_pair(first_start_project, legacy=True)
    extra = project.parent / "third"
    write_yaml_file(extra / ".pf/process-forge.yaml", {"project": {"id": "third"}})
    route = host.route_project(str(extra), workplace, driver)
    read = metrics.Budget.read

    def replace_key(self, path, base, **options):
        value = read(self, path, base, **options)
        if base == extra:
            assert ExecutionAdmission.held(None, workplace)
            # A second connection can commit while the manifests are read.
            with closing(sqlite3.connect(registry.path, timeout=0)) as db, db:
                db.execute(
                    "UPDATE host_projects SET project_id='changed' WHERE root=?",
                    (str(other),),
                )
        return value

    with ExecutionAdmission().workplace(workplace):
        with monkeypatch.context() as watch:
            watch.setattr(metrics.Budget, "read", replace_key)
            with pytest.raises(ValueError, match="host registry source changed"):
                registry.merge({"projects": [route], "sessions": {"rejected": {}}})
        state = registry.snapshot()
        assert len(state["projects"]) == 2 and state["session_count"] == 1
        with closing(sqlite3.connect(registry.path)) as db, db:
            db.execute(
                "UPDATE host_projects SET project_id='neighbor' WHERE root=?",
                (str(other),),
            )

        def substitute(self, path, base, **options):
            value = read(self, path, base, **options)
            if base == extra:
                route["project_id"] = "substitute"
            return value

        with monkeypatch.context() as watch:
            watch.setattr(metrics.Budget, "read", substitute)
            registry.merge({"projects": [route]})
    assert route["project_id"] == "substitute"
    result = metrics.inspect_registration(registry.snapshot(), budget=metrics.Budget())
    assert result.complete and result.project_ids[extra] == "third"


def test_route_inspection_separates_local_failures_from_conflicts(first_start_project):
    """Keep independent local evidence without trusting ambiguous routes."""
    _, project, _ = first_start_project
    registry, other = _published_pair(first_start_project)
    other.rename(other.with_name("parked"))
    state = registry.snapshot()
    extra = project.parent / "Legacy Folder"
    write_yaml_file(extra / ".pf/process-forge.yaml", {})
    state["projects"].append({"project_root": str(extra)})
    result = metrics.inspect_registration(state, budget=metrics.Budget())
    assert result.project_ids[extra] == "legacy-folder" and result.fault is None
    assert result.unavailable == {other: "project_manifest_unavailable"}
    write_yaml_file(extra / ".pf/process-forge.yaml", {"project": {"id": "project"}})
    conflict = metrics.inspect_registration(state, budget=metrics.Budget())
    assert conflict.fault == "host_registration_conflict"
    assert conflict.unavailable == result.unavailable
    assert conflict.project_ids == {other: "neighbor"} and not conflict.roots
    assert not metrics.registration_routes(state, budget=metrics.Budget())[2]
    state["projects"][-1] = {
        "project_id": "unrelated",
        "project_root": str(project) + "/.",
    }
    duplicate = metrics.inspect_registration(state, budget=metrics.Budget())
    assert duplicate.fault and not duplicate.roots
    assert duplicate.project_ids == {other: "neighbor"}


def test_route_inspection_keeps_limits_and_interrupts(first_start_project, monkeypatch):
    """Never turn an incomplete scan or a cancellation into a local warning."""
    _, project, _ = first_start_project
    registry, other = _published_pair(first_start_project)
    state = registry.snapshot()
    expired = metrics.inspect_registration(state, budget=metrics.Budget(seconds=-1))
    assert expired.fault and not expired.unavailable and not expired.complete
    assert not expired.roots and expired.registration["coverage"] == "partial"
    budget = metrics.Budget(bytes_=0)
    assert not metrics.registered_projects(registry.workplace, budget=budget)[2]
    assert "budget" in budget.issues
    (project / ".pf/process-forge.yaml").write_bytes(b"x" * 131073)
    limited = metrics.inspect_registration(state, budget=metrics.Budget())
    assert limited.fault == "host_registration_budget_exceeded"
    assert limited.roots == [other] and not limited.unavailable

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(metrics.Budget, "read", interrupt)
    with pytest.raises(KeyboardInterrupt):
        metrics.inspect_registration(state, budget=metrics.Budget())


def test_prepared_database_resumes_with_verified_sources_and_preserves_queues(
    first_start_project, monkeypatch
):
    """Resume a prepared registry with verified sources and intact queues."""
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    key = host._pending_conversation_state_key(project, "session", driver)
    meta = {"project_id": driver.project_id(project), "session_id": "session"}
    a = {"raw_event_id": "a", "envelope": {"source_session_id": "session"}}
    b = {"raw_event_id": "b", "envelope": {"source_session_id": "session"}}
    route = host.route_project(str(project), workplace, driver)
    original = seed(
        registry,
        [route],
        20,
        pending_conversation_captures={key: {**meta, "items": {"a": a}}},
        pending_conversation_captures_slot=1,
    )
    split = registry.directory / "pending-conversation-captures-next.json"
    split.write_text(
        json.dumps({key: {**meta, "items": {"a": a, "b": b}}}), encoding="utf-8"
    )
    writer = RuntimeServiceStateWriter.write_text

    def interrupt(self, destination, text):
        if destination == registry.selector:
            raise OSError("fixture stopped before registry selection")
        return writer(self, destination, text)

    with ExecutionAdmission().workplace(workplace):
        with monkeypatch.context() as inject:
            inject.setattr(RuntimeServiceStateWriter, "write_text", interrupt)
            with pytest.raises(OSError, match="stopped before"):
                registry.ensure()
        assert registry.path.is_file() and registry.selector.read_bytes() == original
        assert not metrics.registered_projects(workplace)[2]
        split_data = split.read_bytes()
        split.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="source changed"):
            HostRegistry(workplace).ensure()
        split.write_bytes(split_data)
        HostRegistry(workplace).ensure()
        assert registry.pending(key) == {**meta, "items": {"a": a, "b": b}}
        registry.acknowledge(key, {"a": a})
        assert HostRegistry(workplace).pending(key) == {**meta, "items": {"b": b}}
        registry.put_capture(key, meta, "b", b)
        with pytest.raises(ValueError, match="conflicting pending"):
            registry.put_capture(key, meta, "b", {"different": True})
        registry.acknowledge(key, {"b": b})
        assert registry.pending(key) == {}
    before = {p.name: p.stat().st_mtime_ns for p in registry.directory.iterdir()}
    assert metrics.registered_projects(workplace)[1]["counts"]["sessions"] == 20
    assert {
        p.name: p.stat().st_mtime_ns for p in registry.directory.iterdir()
    } == before
    assert not list(registry.directory.glob("registry.sqlite3-*"))
    saved = registry.selector.read_bytes()
    registry.selector.unlink()
    assert not metrics.registered_projects(workplace)[2]
    with ExecutionAdmission().workplace(workplace), pytest.raises(ValueError):
        registry.ensure()
    registry.selector.write_bytes(saved)
    assert metrics.registered_projects(workplace)[2]
    # Restoring a legacy JSON file alone cannot bypass a lost established database.
    parked = registry.path.with_name("parked.sqlite3")
    registry.path.rename(parked)
    registry.selector.write_bytes(original)
    assert not metrics.registered_projects(workplace)[2]
    with (
        ExecutionAdmission().workplace(workplace),
        pytest.raises(ValueError, match="established host registry missing"),
    ):
        registry.ensure()
    assert not registry.path.exists()


def test_conflicting_legacy_queue_keeps_original_authority(first_start_project):
    """Retain the original authority when imported legacy queue data conflicts."""
    driver, project, workplace = first_start_project
    registry = HostRegistry(workplace)
    group = {
        "project_id": "project",
        "session_id": "s",
        "items": {"raw": {"content": "inline"}},
    }
    source = seed(
        registry,
        [host.route_project(str(project), workplace, driver)],
        1,
        pending_conversation_captures={"group": group},
    )
    (registry.directory / "pending-conversation-captures.json").write_text(
        json.dumps({"group": {**group, "items": {"raw": {"content": "split"}}}}),
        encoding="utf-8",
    )
    with (
        ExecutionAdmission().workplace(workplace),
        pytest.raises(ValueError, match="conflicting pending"),
    ):
        registry.ensure()
    assert registry.selector.read_bytes() == source
    assert not registry.path.exists()


def test_receipt_precedes_dequeue_and_other_projects_keep_their_capture(
    first_start_project, monkeypatch
):
    """Persist a receipt before dequeue and preserve other projects' captures."""
    from pf_runtime.codex_hooks import native_envelope
    from pf_runtime.raw_ingress_kernel import NativeAgentEvent, RawIngressKernel

    from processforge_core.agents.presence import AgentPresenceReader
    from processforge_core.chat.transcripts import ChatTranscriptReader
    from processforge_core.configuration import ConfigurationProvider, PFConfig
    from processforge_core.history.migration import migrate
    from processforge_core.history.store import History
    from processforge_core.project.configuration_inputs import configuration_operation

    from .test_configuration_access import _qualified_transport_stores, _sql_project

    driver, project, workplace = first_start_project
    other = project.parent / "neighbor"
    write_yaml_file(other / ".pf/process-forge.yaml", {"project": {"id": "neighbor"}})
    settings = ConfigurationProvider.pinned(PFConfig())
    storage = _qualified_transport_stores(project, workplace, settings)
    _sql_project(project)
    session = "shared-provider-session"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "cwd": str(project),
        "prompt": "Fixture message",
    }
    envelope = native_envelope(payload)
    assert envelope is not None
    kernel = RawIngressKernel(
        workplace,
        flow_root=project / ".pf",
        storage_host=storage,
        configuration=settings,
    )
    receipt = kernel.ingest(
        NativeAgentEvent(
            "codex",
            "codex-hooks",
            "UserPromptSubmit",
            payload,
            payload_version="codex-hooks.v1",
            native_id_scope="session",
            native_event_id_stable=False,
            source_session_id=session,
            source_project_ref=str(project),
        )
    )
    raw_id = receipt.raw_event_id
    assert receipt.accepted and raw_id
    key = host._pending_conversation_state_key(project, session, driver)
    other_key = host._pending_conversation_state_key(other, session, driver)
    item = {"raw_event_id": raw_id, "envelope": envelope}
    neighbor = {
        "raw_event_id": "other",
        "envelope": {"source_session_id": session, "source_project_ref": str(other)},
    }
    queue = {
        key: {"project_id": "project", "session_id": session, "items": {raw_id: item}},
        other_key: {
            "project_id": "neighbor",
            "session_id": session,
            "items": {"other": neighbor},
        },
    }
    registry = HostRegistry(workplace)
    seed(
        registry,
        [
            host.route_project(str(project), workplace, driver),
            host.route_project(str(other), workplace, driver),
        ],
        0,
        pending_conversation_captures=queue,
    )
    with driver._worker_start_admission(project):
        pass
    migrate(History(workplace, "workplace"), apply=True, host=storage)
    host.write_json(
        AgentPresenceReader(workplace).path("codex", session),
        {
            "agent_id": "codex",
            "session_id": session,
            "project_id": "project",
            "project_root": str(project),
            "last_seen_at": "2026-11-27T12:16:07+00:00",
            "status": "online",
        },
    )

    def flush():
        with configuration_operation(project, workplace, configuration=settings):
            return host._flush_deferred_conversation(
                project, workplace, session, driver
            )

    def interrupt(self, group, items):
        assert ExecutionAdmission.held(project, workplace)
        assert group == key and items == {raw_id: item}
        raise OSError("fixture stopped after receipt")

    with monkeypatch.context() as inject:
        inject.setattr(HostRegistry, "acknowledge", interrupt)
        with pytest.raises(OSError, match="stopped after receipt"):
            flush()
    proof = kernel.result(raw_id)
    assert proof is not None
    assert proof["routing_status"] == "conversation_flushed" and proof["capture_sha256"]
    transcript = ChatTranscriptReader(project)
    first = transcript.messages(session)
    assert len(first) == 1 and first[0]["message"]["content"] == payload["prompt"]

    def unexpected(*args, **kwargs):
        pytest.fail("acknowledged message reached delivery")

    monkeypatch.setattr(host, "_conversation_messages", unexpected)
    assert flush()[0] == []
    assert transcript.messages(session) == first
    with ExecutionAdmission().workplace(workplace):
        assert registry.pending(key) == {}
        assert registry.pending(other_key) == queue[other_key]
    assert ChatTranscriptReader(other).messages(session) == []


def test_concurrent_processes_add_sessions_without_losing_registrations(
    first_start_project,
):
    """Retain all sessions registered by concurrent processes."""
    import subprocess
    import sys

    driver, project, workplace = first_start_project
    route = host.route_project(str(project), workplace, driver)
    registry = HostRegistry(workplace)
    seed(registry, [route], 3)
    program = """import sys
from pathlib import Path
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry
workplace=Path(sys.argv[1])
with ExecutionAdmission().workplace(workplace):
    HostRegistry(workplace).merge({"projects": [],"sessions": {sys.argv[2]: {"agent_id":sys.argv[2]}}})
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", program, str(workplace), key],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for key in ("first", "second")
    ]
    for child in children:
        output = child.communicate(timeout=30)
        assert child.returncode == 0, output
    result = registry.snapshot(sessions=True)
    assert result["session_count"] == 5
    assert set(result["sessions"]) == {
        "session-0",
        "session-1",
        "session-2",
        "first",
        "second",
    }
    assert result["projects"] == [route]
