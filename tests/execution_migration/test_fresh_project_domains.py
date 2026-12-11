"""Fresh SQL identities and recovery do not depend on a worker process backend."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock, patch

import pf_native_control as native
import pytest

from processforge_core.composition import build_storage_migration_host
from processforge_core.configuration import ConfigurationProvider, PFConfig
from processforge_core.database import SchemaManager
from processforge_core.executions.composition import select_execution_storage
from processforge_core.maintenance import fresh_project as fresh
from processforge_core.maintenance import fresh_workplace
from processforge_core.maintenance.contracts import MaintenanceError, StoreTarget
from processforge_core.maintenance.storage_migration import _slot
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.raw_hook_journal import RawHookJournal
from processforge_core.sqlite_storage import adapter_identity_access


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a fresh project without a native worker backend."""
    monkeypatch.setattr(native, "supports_owned_execution", lambda: False)
    root = tmp_path / "project"
    flow = root / ".pf"
    root.mkdir()
    assert fresh.create_project_storage_root(root)
    (flow / "process-forge.yaml").write_text("project:\n  id: fresh-owner\n")
    return root


def provider() -> ConfigurationProvider:
    """Pin the default configuration for the fixture's operations."""
    return ConfigurationProvider.pinned(PFConfig())


def host_for(project, workplace=None):
    """Bind the fixture's storage host to its project and optional Workplace."""
    return build_storage_migration_host(
        project_root=project,
        workplace_root=workplace,
        device_config_path=project.parent / "device.yaml",
        configuration=provider(),
    )


def target_for(host, kind, scope="project"):
    """Select the declared fixture target for one storage domain and scope."""
    return next(t for t in host.context.targets if t.kind == kind and t.scope == scope)


def initialize(project, workplace=None):
    """Require the fixture's pending project storage to become ready."""
    assert fresh.initialize_project_storage(
        project, workplace, configuration=provider()
    )


def _creation_receipt(project: Path) -> dict[str, Any]:
    receipt = fresh._receipt(project)
    assert receipt is not None, "expected the project creation receipt"
    return receipt


def _slot_receipt(flow: Path, target: StoreTarget) -> dict[str, Any]:
    receipt = _slot(flow, target)
    assert receipt is not None, "expected the storage slot receipt"
    return receipt


@pytest.fixture
def released_layout(project):
    """Model the version-one creation receipt for its supported recovery paths."""
    receipt = _creation_receipt(project)
    receipt["schema_version"] = 1
    (project / ".pf" / fresh.RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")
    return project


def test_ready_before_first_domain_write_and_lazy_raw(project):
    """Admit journal writes only after the parent database publishes readiness."""
    initialize(project)
    host = host_for(project)
    receipt = _creation_receipt(project)
    assert receipt["state"] == "ready"
    main = target_for(host, "main").target
    for kind, journal in (("events", ProcessEventJournal), ("raw", RawHookJournal)):
        target = target_for(host, kind)
        with journal.connection(target.target, writable=True, storage_host=host) as db:
            assert db.execute("PRAGMA database_list").fetchone()[2] == str(main)
            assert (
                db.execute(
                    "SELECT store_id FROM project_journal_domains WHERE kind=?", (kind,)
                ).fetchone()[0]
                == fresh._domain(receipt, target)["store_id"]
            )
        assert not target.target.exists()
    assert not (project / ".pf/runtime/agent-events/raw-archive").exists()
    assert (
        select_execution_storage(project, configuration=provider()).repository
        is not None
    )


@pytest.mark.parametrize("kind", ["events", "raw"])
@pytest.mark.parametrize("writable", [False, True])
def test_adapter_selects_once_and_refreshes_owner_on_next_access(
    project, kind, writable
):
    """Bind one owner per open and resolve the owner anew on the following open."""
    initialize(project)
    host = host_for(project)
    target = target_for(host, kind)
    journal = ProcessEventJournal if kind == "events" else RawHookJournal
    with journal.connection(target.target, writable=True, storage_host=host):
        pass
    main = target_for(host, "main").target
    original_context = type(host).context.fget
    selections = []

    def select_context(instance):
        context = original_context(instance)
        selections.append(context)
        return context

    with patch.object(type(host), "context", property(select_context)):
        with journal.connection(
            target.target, writable=writable, storage_host=host
        ) as db:
            assert db.execute(
                "SELECT store_id FROM project_journal_domains WHERE kind=?", (kind,)
            ).fetchone()[0]
        assert len(selections) == 1

        # A finished adapter cannot lend its owner selection to the next one.
        before = main.read_bytes()
        manifest = project / ".pf/process-forge.yaml"
        manifest.write_text("project:\n  id: another-owner\n", encoding="utf-8")
        with pytest.raises(MaintenanceError, match="storage_.*conflict"):
            with journal.connection(
                target.target, writable=writable, storage_host=host
            ):
                pytest.fail("changed owner reused the previous adapter context")
        assert len(selections) == 2
        assert main.read_bytes() == before


def test_operation_journal_selects_owner_on_open(project):
    """Defer owner selection until the journal opens its database connection."""
    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.project.configuration_inputs import (
        configuration_operation,
        operation_storage_host,
    )

    initialize(project)
    target = target_for(host_for(project), "events")
    with configuration_operation(project, None, configuration=provider()):
        host = operation_storage_host(target.target)
        assert host is not None
        context_property = vars(type(host))["context"]
        assert isinstance(context_property, property)
        assert context_property.fget is not None
        selected = Mock(wraps=context_property.fget)
        with patch.object(type(host), "context", property(selected)):
            journal = ProcessEventRecorder().event_journal_for_project(project)
            selected.assert_not_called()
            assert journal.count(target.target) == 0
            selected.assert_called_once()


def test_operation_journal_rejects_adopted_read_after_owner_removed(project):
    """Reject an adopted journal after its owner declaration is removed."""
    from processforge_core.project.configuration_inputs import (
        configuration_operation,
        journal_operation_host,
    )

    initialize(project)
    target = target_for(host_for(project), "events")
    main = target_for(host_for(project), "main").target
    before = main.read_bytes()
    with configuration_operation(project, None, configuration=provider()):
        host = journal_operation_host(target.target, project, None)
        assert host is not None
        (project / ".pf/process-forge.yaml").write_text("project:\n  name: legacy\n")
        with pytest.raises(MaintenanceError, match="project_identity_required"):
            with ProcessEventJournal.connection(
                target.target, writable=False, storage_host=host
            ):
                pytest.fail("read an adopted store without its project owner")
    assert main.read_bytes() == before


@pytest.mark.parametrize("boundary", ["before_schema", "after_schema", "before_ready"])
def test_domain_interruption_preserves_uuid_and_blocks_read(released_layout, boundary):
    """Keep the pending UUID through interruption and refuse early reads."""
    project = released_layout
    host = host_for(project)
    events = target_for(host, "events")
    real_initialize = fresh._initialize_domain
    real_publish = fresh._publish_pin

    def interrupted(*args):
        if boundary == "after_schema":
            real_initialize(*args)
        raise RuntimeError("interrupted")

    def publish(root, target, store_id, checksum, state):
        if state == "ready":
            raise RuntimeError("interrupted")
        real_publish(root, target, store_id, checksum, state)

    with patch.object(
        fresh,
        "_publish_pin" if boundary == "before_ready" else "_initialize_domain",
        side_effect=publish if boundary == "before_ready" else interrupted,
    ):
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize(project)
    slot = _slot_receipt(project / ".pf", events)
    assert slot["state"] == "pending"
    with pytest.raises(MaintenanceError, match="storage_resume_required"):
        with adapter_identity_access(events.target, host):
            pytest.fail("pending read admitted")
    initialize(project)
    ready = _slot_receipt(project / ".pf", events)
    assert ready["store_id"] == slot["store_id"]
    assert ready["state"] == "ready"


def test_execution_interruption_recovers_recorded_binding(project):
    """Recover the same execution storage binding after initialization stops."""
    with patch.object(
        SchemaManager, "initialize", side_effect=RuntimeError("interrupted")
    ):
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize(project)
    path = project / ".pf/data/execution-storage.json"
    binding = json.loads(path.read_bytes())
    initialize(project)
    assert json.loads(path.read_bytes()) == binding


@pytest.mark.parametrize("kind", ["events", "raw"])
def test_ready_missing_store_never_reminted(released_layout, kind):
    """Keep a ready identity when its recorded domain is missing."""
    project = released_layout
    initialize(project)
    host = host_for(project)
    target = target_for(host, kind)
    with fresh.identity_access(host, target):
        pass
    before = _slot(project / ".pf", target)
    target.target.unlink()
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        with adapter_identity_access(target.target, host, writable=True):
            pytest.fail("missing ready store recreated")
    assert not target.target.exists()
    assert _slot(project / ".pf", target) == before


def test_pending_rejects_foreign_domain_without_relabeling(released_layout):
    """Preserve unrelated data found at the planned domain target."""
    project = released_layout
    with patch.object(
        fresh, "_initialize_domain", side_effect=RuntimeError("interrupted")
    ):
        with pytest.raises(RuntimeError):
            initialize(project)
    host = host_for(project)
    target = target_for(host, "events")
    from .test_storage_uuid import create_legacy

    create_legacy(target.target, "events")
    before = target.target.read_bytes()
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        initialize(project)
    assert target.target.read_bytes() == before
    assert _slot_receipt(project / ".pf", target)["state"] == "pending"


def test_unknown_existing_root_is_not_fresh(tmp_path):
    """Treat an existing storage root without a creation receipt as existing state."""
    root = tmp_path / "old"
    (root / ".pf").mkdir(parents=True)
    assert (
        fresh.initialize_project_storage(root, None, configuration=provider()) is False
    )
    assert list((root / ".pf").iterdir()) == []


def test_existing_root_never_acquires_fresh_receipt(tmp_path, monkeypatch):
    """Prevent a pre-existing root from acquiring fresh creation authority."""
    root = tmp_path / "unsupported"
    (root / ".pf").mkdir(parents=True)
    monkeypatch.setattr(native, "supports_owned_execution", lambda: False)
    assert fresh.create_project_storage_root(root) is False
    assert not (root / ".pf" / fresh.RECEIPT).exists()


@pytest.mark.parametrize("change", ["owner", "physical", "workplace"])
def test_receipt_recovery_rejects_identity_and_routing_changes(project, change):
    """Reject recovery after the project owner, physical root or routing changes."""
    initialize(project)
    if change == "owner":
        (project / ".pf/process-forge.yaml").write_text("project:\n  id: other\n")
    elif change == "physical":
        value = _creation_receipt(project)
        value["root_identity"][1] += 1
        (project / ".pf" / fresh.RECEIPT).write_text(json.dumps(value))
    workplace = project.parent / "workplace" if change == "workplace" else None
    if workplace:
        workplace.mkdir()
        (workplace / "workplace.yaml").write_text("workplace:\n  id: existing\n")
    with pytest.raises(MaintenanceError, match="storage_fresh"):
        initialize(project, workplace)


def test_workplace_search_does_not_inherit_fresh_project_authority(project):
    """Require separate authority to initialize a Workplace search store."""
    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text("workplace:\n  id: existing\n")
    initialize(project, workplace)
    host = host_for(project, workplace)
    search = target_for(host, "search", "workplace")
    assert not fresh.owns_target(host, search)
    with pytest.raises(MaintenanceError, match="storage_activity_unknown"):
        with adapter_identity_access(search.target, host, writable=True):
            pytest.fail("workplace inherited fresh project authority")
    assert not search.target.exists()
    assert _slot(workplace, search) is None


@pytest.fixture
def workplace_index(project):
    """Prepare the Workplace and its declared search target under the fixture."""
    workplace = project.parent / "workplace"
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text("workplace:\n  id: workspace\n")
    initialize(project, workplace)
    host = host_for(project, workplace)
    return workplace, host, target_for(host, "search", "workplace")


@pytest.mark.parametrize("after_sql", [False, True])
def test_explicit_workplace_index_resumes_its_planned_store(workplace_index, after_sql):
    """Resume interrupted index creation with its already recorded UUID."""
    workplace, host, target = workplace_index
    assert not fresh_workplace.initialize_workplace_search(
        host, target, resume_only=True
    )
    assert _slot(workplace, target) is None
    assert not target.target.exists()
    initializer = fresh._initialize_domain

    def interrupt(*args):
        if after_sql:
            initializer(*args)
        raise RuntimeError("interrupted")

    with patch.object(fresh, "_initialize_domain", interrupt):
        with pytest.raises(RuntimeError, match="interrupted"):
            with adapter_identity_access(
                target.target, host, writable=True, building_search_index=True
            ):
                pytest.fail("index opened before initialization completed")
    pending = _slot_receipt(workplace, target)
    assert pending["state"] == "pending"
    assert target.target.is_file() == after_sql
    with adapter_identity_access(
        target.target, host, writable=True, building_search_index=True
    ) as identity:
        assert identity == (target, pending["store_id"])
    assert _slot_receipt(workplace, target)["state"] == "ready"
    target.target.unlink()
    with pytest.raises(MaintenanceError, match="storage_identity_conflict"):
        with adapter_identity_access(
            target.target, host, writable=True, building_search_index=True
        ):
            pytest.fail("a lost ready store was silently recreated")
    assert not target.target.exists()


def test_first_index_leaves_existing_file_or_migration_to_its_owner(workplace_index):
    """Preserve pre-existing data and defer to a recorded migration owner."""
    workplace, host, target = workplace_index
    target.target.parent.mkdir(parents=True)
    target.target.write_bytes(b"unowned search data")
    assert not fresh_workplace.initialize_workplace_search(host, target)
    assert target.target.read_bytes() == b"unowned search data"
    target.target.unlink()
    journal = target.target.with_name(target.target.name + "-journal")
    journal.write_bytes(b"pending recovery")
    with pytest.raises(MaintenanceError, match="backup_unsafe_sidecar"):
        fresh_workplace.initialize_workplace_search(host, target)
    assert journal.read_bytes() == b"pending recovery"
    journal.unlink()
    selector = host.service._selector(workplace, target)
    selector.parent.mkdir(parents=True)
    selector.write_text("{}")
    assert not fresh_workplace.initialize_workplace_search(host, target)
    assert not target.target.exists()
    assert _slot(workplace, target) is None


def test_first_index_leaves_racing_writer_data_intact(workplace_index, monkeypatch):
    """Refuse creation after another writer publishes the target."""
    workplace, host, target = workplace_index
    connect = fresh._connection

    @contextmanager
    def write_before_open(host, path, *, readonly=False):
        if not readonly:
            with closing(sqlite3.connect(path)) as other:
                other.execute("CREATE TABLE existing_data(value TEXT)")
                other.execute("INSERT INTO existing_data VALUES ('preserved')")
                other.commit()
        with connect(host, path, readonly=readonly) as db:
            yield db

    monkeypatch.setattr(fresh, "_connection", write_before_open)
    with pytest.raises(MaintenanceError, match="storage_existing_target"):
        fresh_workplace.initialize_workplace_search(host, target)
    with closing(sqlite3.connect(target.target)) as db:
        assert db.execute("SELECT * FROM existing_data").fetchall() == [("preserved",)]
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == [
            ("existing_data",)
        ]
    assert _slot_receipt(workplace, target)["state"] == "pending"


def test_concurrent_first_workplace_index_has_one_identity(project, workplace_index):
    """Share the ready index identity between concurrent first opens."""
    workplace, _, target = workplace_index
    start = Barrier(2)

    def build():
        host = host_for(project, workplace)
        start.wait(timeout=15)
        with adapter_identity_access(
            target.target, host, writable=True, building_search_index=True
        ) as identity:
            assert identity is not None
            return identity[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        builds = [pool.submit(build) for _ in range(2)]
        ids = [result.result(timeout=45) for result in builds]
    pin = _slot_receipt(workplace, target)
    assert pin["state"] == "ready"
    assert ids == [pin["store_id"], pin["store_id"]]


def test_lazy_project_search_has_ready_uuid_before_use(project):
    """Publish the lazy search UUID before returning a writable identity."""
    initialize(project)
    host = host_for(project)
    target = target_for(host, "search")
    assert not target.target.exists()
    with adapter_identity_access(target.target, host, writable=True) as identity:
        assert identity is not None
        pin = _slot_receipt(project / ".pf", target)
        assert identity[1] == pin["store_id"]
        assert pin["state"] == "ready"


def test_existing_and_forced_roots_never_receive_creation_authority(project):
    """Require an existing root to keep its original creation history."""
    (project / ".pf" / fresh.RECEIPT).unlink()
    assert fresh.create_project_storage_root(project) is False
    assert fresh._receipt(project) is None


def test_lazy_pending_resume_uses_same_uuid_without_old_writer_proof(released_layout):
    """Resume a pending search store with its durable UUID."""
    project = released_layout
    initialize(project)
    host = host_for(project)
    target = target_for(host, "raw")
    with patch.object(
        fresh, "_initialize_domain", side_effect=RuntimeError("interrupted")
    ):
        with pytest.raises(RuntimeError):
            with adapter_identity_access(target.target, host, writable=True):
                pass
    before = _slot_receipt(project / ".pf", target)
    from dataclasses import replace

    context = replace(host.context, targets=(target,))
    with patch.object(host.service, "safety", side_effect=AssertionError("old proof")):
        result = host.service.resume(context)
    assert result["status"] == "ready"
    assert _slot_receipt(project / ".pf", target)["store_id"] == before["store_id"]


def test_native_host_coordinator_repairs_fresh_execution_without_old_proof(project):
    """Recover fresh execution storage through the native host coordinator."""
    with patch.object(
        SchemaManager, "initialize", side_effect=RuntimeError("interrupted")
    ):
        with pytest.raises(RuntimeError):
            initialize(project)
    host = host_for(project)
    before = json.loads((project / ".pf/data/execution-storage.json").read_bytes())
    with patch.object(host.service, "safety", side_effect=AssertionError("old proof")):
        report = host.service.resume(host.context)
    assert report["status"] == "ready", report
    assert (
        json.loads((project / ".pf/data/execution-storage.json").read_bytes()) == before
    )


def test_cli_initializes_sql_journals_before_first_onboarding_event(
    tmp_path, monkeypatch
):
    """Persist journal readiness before the CLI emits its first onboarding event."""
    import importlib.util
    import sys

    root = tmp_path / "new"
    root.mkdir()
    source = Path(__file__).resolve().parents[2]
    name = "fresh_project_cli_fixture"
    spec = importlib.util.spec_from_file_location(
        name, source / "tools/processforge.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(native, "supports_owned_execution", lambda: True)
    monkeypatch.setattr(
        module.project_initialization,
        "apply_agent_entry",
        lambda *args: {"status": "complete", "agent_entry": {}},
    )
    monkeypatch.setattr(
        module, "build_configuration_provider", lambda **kwargs: provider()
    )

    def first_event(project, event, **kwargs):
        assert event == "project.onboarding.started"
        host = host_for(project)
        target = target_for(host, "events")
        assert _creation_receipt(project)["state"] == "ready"
        with ProcessEventJournal.connection(target.target, storage_host=host) as db:
            assert (
                db.execute("SELECT count(*) FROM project_journal_domains").fetchone()[0]
                == 2
            )
        assert not target.target.exists()
        assert (
            select_execution_storage(project, configuration=provider()).repository
            is not None
        )
        raise RuntimeError("first event reached after readiness")

    monkeypatch.setattr(
        module._process_event_recorder, "emit_process_event", first_event
    )
    with pytest.raises(RuntimeError, match="first event reached after readiness"):
        module.execute_project_initialization(
            {"project_root": root, "agent_entry_plan": {"files": []}},
            {root / ".pf/process-forge.yaml": "project:\n  id: fresh-owner\n"},
        )


@pytest.mark.parametrize("force", [False, True])
def test_cli_existing_root_refuses_before_authoring(tmp_path, monkeypatch, force):
    """Require migration for an existing storage root before CLI authoring."""
    import importlib.util
    import sys

    root = tmp_path / "existing"
    (root / ".pf").mkdir(parents=True)
    source = Path(__file__).resolve().parents[2]
    name = "existing_project_cli_fixture"
    spec = importlib.util.spec_from_file_location(
        name, source / "tools/processforge.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(native, "supports_owned_execution", lambda: True)
    monkeypatch.setattr(
        module,
        "_storage_first_write",
        lambda *args: (_ for _ in ()).throw(MaintenanceError("migration_required")),
    )
    monkeypatch.setattr(
        module,
        "_execute_project_initialization",
        lambda *args: pytest.fail("unqualified authoring"),
    )
    with pytest.raises(MaintenanceError, match="migration_required"):
        module.execute_project_initialization(
            {"project_root": root, "force": force}, {}
        )
    assert fresh._receipt(root) is None


@pytest.mark.parametrize("kind", ["events", "raw", "search"])
@pytest.mark.parametrize("operation_selected", [False, True])
@pytest.mark.parametrize(
    "boundary", ["main_pending", "receipt_pending", "main_missing", "main_sql_pending"]
)
def test_ordinary_domain_requires_project_and_main_ready(
    project, kind, operation_selected, boundary
):
    """Require both project readiness and the main database before opening a domain."""
    from contextlib import nullcontext

    from processforge_core.project.configuration_inputs import configuration_operation

    if boundary == "main_pending":
        with patch.object(
            SchemaManager, "initialize", side_effect=RuntimeError("stop")
        ):
            with pytest.raises(RuntimeError):
                initialize(project)
    elif boundary == "receipt_pending":
        with patch(
            "processforge_core.project_journals.initialize_fresh_domains",
            side_effect=RuntimeError("stop"),
        ):
            with pytest.raises(RuntimeError):
                initialize(project)
    else:
        initialize(project)
        main = target_for(host_for(project), "main").target
        if boundary == "main_missing":
            main.unlink()
        else:
            with closing(sqlite3.connect(main)) as db:
                db.execute("UPDATE execution_state SET readiness='importing'")
                db.commit()
    host = host_for(project)
    target = target_for(host, kind)
    main = target_for(host, "main").target

    def snapshot():
        # SQLite read-only main validation can create shared-memory read marks
        # and an empty WAL. Preserve every domain byte, pin, receipt and UUID.
        result = {}
        for path in project.rglob("*"):
            if not path.is_file() or path.name.endswith((".lock", ".guard")):
                continue
            if path == Path(str(main) + "-shm"):
                continue
            raw = path.read_bytes()
            if path == Path(str(main) + "-wal") and not raw:
                continue
            result[path.relative_to(project)] = raw
        return result

    before = snapshot()
    scope = (
        configuration_operation(
            project,
            None,
            configuration=provider(),
            device_config_path=project.parent / "device.yaml",
        )
        if operation_selected
        else nullcontext()
    )
    selected = None if operation_selected else host
    with scope:
        with pytest.raises(Exception) as error:
            if kind == "search":
                with adapter_identity_access(target.target, selected, writable=True):
                    pytest.fail("ordinary search admitted before readiness")
            else:
                journal = ProcessEventJournal if kind == "events" else RawHookJournal
                with journal.connection(
                    target.target, writable=True, storage_host=selected
                ):
                    pytest.fail("ordinary journal admitted before readiness")
    assert getattr(error.value, "code", None) in {
        "execution_storage_not_ready",
        "database_missing",
    }
    assert snapshot() == before


@pytest.mark.parametrize("kind", ["events", "raw", "search"])
@pytest.mark.parametrize("recovery", [False, True])
def test_pending_corruption_is_typed_and_preserves_bytes(
    released_layout, kind, recovery
):
    """Report pending-domain corruption and preserve the original bytes."""
    project = released_layout
    from dataclasses import replace

    from processforge_core.database import DatabaseError

    if kind != "events":
        initialize(project)
    host = host_for(project)
    target = target_for(host, kind)
    with patch.object(fresh, "_initialize_domain", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError):
            if kind == "events":
                initialize(project)
            else:
                with adapter_identity_access(target.target, host, writable=True):
                    pass
    target.target.parent.mkdir(parents=True, exist_ok=True)
    target.target.write_bytes(b"corrupt pending database" * 100)
    before = target.target.read_bytes()
    pin = _slot(project / ".pf", target)
    if recovery:
        result = host.service.resume(replace(host.context, targets=(target,)))
        assert result["error"]["code"] == "database_corrupt"
    else:
        with pytest.raises(DatabaseError) as error:
            if kind == "events":
                initialize(project)
            else:
                with adapter_identity_access(target.target, host, writable=True):
                    pass
        assert error.value.code == "database_corrupt"
        assert isinstance(error.value.__cause__, sqlite3.DatabaseError)
    assert target.target.read_bytes() == before
    assert _slot(project / ".pf", target) == pin


@pytest.mark.parametrize("kind", ["events", "raw", "search"])
@pytest.mark.parametrize("operation_selected", [False, True])
def test_main_readiness_uses_exact_alias_and_pinned_configuration(
    project, kind, operation_selected
):
    """Match readiness to the selected alias and its pinned configuration."""
    from contextlib import nullcontext

    from processforge_core.configuration.database import DatabaseConfig, DatabaseProfile
    from processforge_core.project.configuration_inputs import (
        ProjectConfigurationReader,
        configuration_operation,
    )

    def configured(alias):
        return ConfigurationProvider.pinned(
            PFConfig(
                database=DatabaseConfig(
                    profiles={
                        alias: DatabaseProfile(
                            "project", "sqlite", "data/custom.sqlite3"
                        )
                    },
                    defaults={"project_main": alias},
                )
            )
        )

    selected = configured("chosen")
    assert fresh.initialize_project_storage(project, None, configuration=selected)
    target = target_for(host_for(project), kind)
    device = project.parent / "unused-device.yaml"

    def access(configuration):
        host = build_storage_migration_host(
            project_root=project,
            workplace_root=None,
            device_config_path=device,
            configuration=configuration,
        )
        scope = (
            configuration_operation(
                project, None, configuration=configuration, device_config_path=device
            )
            if operation_selected
            else nullcontext()
        )
        with scope:
            selected_host = None if operation_selected else host
            if kind == "search":
                with adapter_identity_access(
                    target.target, selected_host, writable=True
                ):
                    pass
            else:
                journal = ProcessEventJournal if kind == "events" else RawHookJournal
                with journal.connection(
                    target.target, storage_host=selected_host, writable=True
                ):
                    pass

    before = {
        p.relative_to(project): p.read_bytes()
        for p in project.rglob("*")
        if p.is_file() and not p.name.endswith((".lock", ".guard"))
    }
    with patch.object(
        ProjectConfigurationReader,
        "configuration_provider",
        side_effect=AssertionError("configuration rediscovered"),
    ):
        with pytest.raises(MaintenanceError, match="execution_binding_conflict"):
            access(configured("different-alias"))
        after = {
            p.relative_to(project): p.read_bytes()
            for p in project.rglob("*")
            if p.is_file() and not p.name.endswith((".lock", ".guard"))
        }
        assert after == before
        access(selected)
    slot = _slot(project / ".pf", target)
    receipt = fresh._receipt(project)
    assert receipt is not None
    expected = fresh._domain(receipt, target)["store_id"]
    if kind == "search":
        assert slot is not None and slot["store_id"] == expected
    else:
        assert slot is None and not target.target.exists()
        with closing(sqlite3.connect(project / ".pf/data/custom.sqlite3")) as db:
            assert db.execute(
                "SELECT store_id FROM project_journal_domains WHERE kind=?", (kind,)
            ).fetchone() == (expected,)
    assert not (project / ".pf/data/processforge.sqlite3").exists()


@pytest.mark.parametrize("kind", ["events", "raw", "search"])
@pytest.mark.parametrize(
    "fault", ["connect", "os_connect", "ddl", "rollback_close", "close"]
)
@pytest.mark.parametrize("recovery", [False, True])
def test_initializer_storage_failures_keep_pending_identity(
    released_layout, kind, fault, recovery
):
    """Keep a pending identity through storage faults and subsequent recovery."""
    project = released_layout
    from dataclasses import replace

    from processforge_core.database import DatabaseError, SQLiteDriver

    if kind != "events":
        initialize(project)
    host = host_for(project)
    target = target_for(host, kind)
    with patch.object(fresh, "_initialize_domain", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError):
            if kind == "events":
                initialize(project)
            else:
                with adapter_identity_access(target.target, host, writable=True):
                    pass
    pin = _slot(project / ".pf", target)
    assert pin is not None
    assert pin["state"] == "pending"
    real_connect = SQLiteDriver._connect
    primary = sqlite3.OperationalError("private diagnostic")
    cleanup = sqlite3.OperationalError("private cleanup")
    calls = []

    class FaultConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("CREATE TABLE") and fault in {"ddl", "rollback_close"}:
                calls.append("ddl")
                # Force a real partial transaction, then fail.
                super().execute("CREATE TABLE partial_schema(value TEXT)")
                raise primary
            if sql == "ROLLBACK" and fault == "rollback_close":
                calls.append("rollback")
                raise cleanup
            return super().execute(sql, *args, **kwargs)

        def close(self):
            super().close()
            if fault in {"close", "rollback_close"}:
                calls.append("close")
                raise cleanup

    def connect(driver, database, **kwargs):
        if str(database) not in {
            str(target.target),
            target.target.as_uri() + "?mode=ro",
        }:
            return real_connect(driver, database, **kwargs)
        calls.append("connect")
        if fault == "connect":
            raise primary
        if fault == "os_connect":
            raise PermissionError(13, "private location")
        return sqlite3.connect(database, factory=FaultConnection, **kwargs)

    with patch.object(SQLiteDriver, "_connect", connect):
        if recovery:
            result = host.service.resume(replace(host.context, targets=(target,)))
            assert result["error"]["code"] == "database_io_failed", result
        else:
            with pytest.raises(DatabaseError) as error:
                if kind == "events":
                    initialize(project)
                else:
                    with adapter_identity_access(target.target, host, writable=True):
                        pass
            assert error.value.code == "database_io_failed"
            assert str(error.value) == "database_io_failed"
            causes = []
            current: BaseException | None = error.value
            while current is not None:
                causes.append(current)
                current = current.__cause__
            if fault in {"ddl", "rollback_close", "connect"}:
                assert primary in causes
            else:
                assert isinstance(causes[-1], (OSError, sqlite3.Error))
            if fault == "rollback_close":
                notes = [
                    note for cause in causes for note in getattr(cause, "__notes__", ())
                ]
                assert any("rollback_failed" in note for note in notes)
                assert any("close_failed" in note for note in notes)
    assert calls
    if fault == "rollback_close":
        assert "rollback" in calls and "close" in calls
    assert _slot(project / ".pf", target) == pin
    if target.target.exists() and fault != "close":
        with closing(sqlite3.connect(target.target)) as db:
            assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []
    # The supported recovery path reuses the planned UUID after the fault clears.
    result = host.service.resume(replace(host.context, targets=(target,)))
    assert result["status"] == "ready", result
    final_pin = _slot(project / ".pf", target)
    assert final_pin is not None
    assert final_pin["store_id"] == pin["store_id"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", []),
        ("domains", 9),
        ("project_id", 9),
        ("workplace", {}),
        ("root_identity", [True, True]),
    ],
)
@pytest.mark.parametrize("entry", ["initializer", "ordinary"])
def test_malformed_receipt_fields_refuse_with_typed_error(project, field, value, entry):
    """Reject malformed receipt fields before making storage changes."""
    initialize(project)
    host = host_for(project)
    target = target_for(host, "raw")
    receipt_path = project / ".pf" / fresh.RECEIPT
    document = _creation_receipt(project)
    document[field] = value
    receipt_path.write_text(json.dumps(document), encoding="utf-8")

    def snapshot():
        return {
            p.relative_to(project): p.read_bytes()
            for p in project.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    with pytest.raises(MaintenanceError, match="storage_fresh_receipt_invalid"):
        if entry == "initializer":
            initialize(project)
        else:
            with adapter_identity_access(target.target, host, writable=True):
                pytest.fail("malformed receipt admitted")
    assert snapshot() == before
