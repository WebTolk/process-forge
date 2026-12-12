"""Public offline migration works without a historical process manager."""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import runpy
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from processforge_core.composition import build_storage_migration_host
from processforge_core.configuration import ConfigurationProvider, PFConfig
from processforge_core.executions.composition import select_execution_storage
from processforge_core.executions.model import ExecutionKey
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.storage_migration import StorageMigrationHost
from processforge_core.runtime.execution_admission import ExecutionAdmission

from .test_migration import collection_files, payload

SOURCE = Path(__file__).resolve().parents[2]


@pytest.fixture
def legacy(tmp_path: Path) -> Path:
    """Create an isolated legacy execution project for the operator CLI."""
    project = tmp_path / "project"
    flow = project / ".pf"
    flow.mkdir(parents=True)
    (flow / "process-forge.yaml").write_text(
        "project:\n  id: operator-project\n", encoding="utf-8"
    )
    status = flow / "runtime/agent-runs/run/task/status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps(payload("task", attempt=3)), encoding="utf-8")
    return project


def invoke(
    project: Path, *arguments: str
) -> tuple[subprocess.CompletedProcess[str], dict]:
    """Invoke the migration command and decode its public report."""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SOURCE / "tools/migrate-storage.py"),
            "--project-root",
            str(project),
            "--device-config",
            str(project.parent / "device.yaml"),
            *arguments,
        ],
        cwd=SOURCE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert not result.stderr, result.stderr
    return result, json.loads(result.stdout)


def test_public_offline_import_preserves_snapshot_and_repeat_identity(legacy: Path):
    """Preserve exact source bytes and repeat identity during offline import."""
    source = legacy / ".pf/runtime/agent-runs/run/task/status.json"
    before = source.read_bytes()
    child, report = invoke(legacy, "--apply", "--offline-confirmed")
    assert child.returncode == 0 and report["status"] == "ready", report
    assert "remediation" not in report
    provider = ConfigurationProvider.pinned(PFConfig())
    route = select_execution_storage(legacy, configuration=provider)
    assert route.repository is not None
    record = route.repository.load(ExecutionKey("operator-project", "run", "task", 3))
    assert record is not None
    assert json.loads(record.payload_json) == payload("task", attempt=3)
    binding = legacy / ".pf/data/execution-storage.json"
    identity = binding.read_bytes()
    child, report = invoke(legacy, "--resume", "--offline-confirmed")
    assert child.returncode == 0 and report["status"] == "ready", report
    assert binding.read_bytes() == identity
    assert source.read_bytes() == before


@pytest.mark.parametrize("completion", ["present", "absent", "previous_attempt"])
def test_public_migration_preserves_completed_collection(
    legacy: Path, completion: str
) -> None:
    """Preserve completed collection through public journal migration."""
    status = legacy / ".pf/runtime/agent-runs/run/task/status.json"
    receipt, complete = collection_files(legacy, status, "operator-project")
    if completion == "absent":
        complete.unlink()
    elif completion == "previous_attempt":
        state = json.loads(status.read_bytes())
        state["attempt"] = 4
        state["prepared_input"]["path"] = state["prepared_input"]["path"].replace(
            "/attempts/3/", "/attempts/4/"
        )
        status.write_text(json.dumps(state), encoding="utf-8")
    before = {p: p.read_bytes() for p in (status, receipt, complete) if p.exists()}
    child, report = invoke(legacy, "--apply", "--offline-confirmed")
    assert child.returncode == 0 and report["status"] == "ready", report
    route = select_execution_storage(
        legacy, configuration=ConfigurationProvider.pinned(PFConfig())
    )
    assert route.repository is not None
    record = route.repository.load_latest("run", "task")
    assert record is not None and record.outcome == "completed"
    assert record.collection == ("collected" if completion == "present" else "pending")
    child, report = invoke(legacy, "--resume", "--offline-confirmed")
    assert child.returncode == 0 and report["status"] == "ready", report
    assert route.repository.load_latest("run", "task") == record
    assert {p: p.read_bytes() for p in before} == before


def test_no_confirmation_does_not_start_legacy_migration(legacy: Path):
    """Keep legacy migration inactive without operator confirmation."""
    child, report = invoke(legacy, "--apply")
    assert child.returncode == 1 and report["blocked"], report
    assert "remediation" not in report
    assert not (legacy / ".pf/data/execution-storage.json").exists()


@pytest.mark.parametrize(
    ("selector", "requested"),
    [
        (["--project-events"], {"scope": "project", "kind": "events"}),
        (["--project-database"], {"scope": "project", "kind": "project_database"}),
        (["--history", "workplace"], {"scope": "workplace", "kind": "history"}),
    ],
)
def test_refusal_before_host_qualification_preserves_only_requested_selector(
    legacy: Path,
    capsys: pytest.CaptureFixture[str],
    selector: list[str],
    requested: dict,
) -> None:
    """Keep only the requested selector when host qualification refuses."""

    def require_journal_import(**_kwargs: object) -> StorageMigrationHost:
        raise MaintenanceError("journal_migration_required")

    entry = runpy.run_path(str(SOURCE / "tools/migrate-storage.py"))
    exit_code = entry["main"](
        [
            "--project-root",
            str(legacy),
            "--workplace-root",
            str(legacy.parent / "workplace"),
            "--device-config",
            str(legacy.parent / "device.yaml"),
            *selector,
            "--inspect",
        ],
        host_factory=require_journal_import,
    )
    captured = capsys.readouterr()
    assert exit_code == 1 and not captured.err
    report = json.loads(captured.out)
    assert report["status"] == "failed" and report["blocked"]
    assert report["error"]["code"] == "journal_migration_required"
    assert report["requested_target"] == requested
    assert report["targets"] == []
    remediation = report["remediation"]
    assert remediation["target"] == {"scope": "unknown", "kind": "unknown"}
    assert remediation["next_action"] == {
        "id": "cli:journal-maintenance inspect",
        "read_only": True,
    }
    assert remediation["operator_action"] == "confirm_writers_stopped_before_import"
    assert not (legacy / ".pf/data").exists()


def test_checkpoint_inspection_reads_initializer_without_sql(
    legacy: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Inspect the checkpoint initializer without opening SQL."""
    from processforge_core.database import SQLiteDriver

    def unexpected_connection(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("checkpoint inspection opened SQLite")

    monkeypatch.setattr(SQLiteDriver, "_connect", unexpected_connection)
    marker = legacy / ".pf/maintenance/execution-initialization.json"
    marker.parent.mkdir()
    marker.write_text(
        json.dumps({"schema_version": 1, "state": "pending", "binding": {}}),
        encoding="utf-8",
    )
    before = _inventory(legacy)
    entry = runpy.run_path(str(SOURCE / "tools/migrate-storage.py"))
    assert entry["main"](["--project-root", str(legacy), "--inspect-checkpoints"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["checkpoints"] == [
        {
            "scope": "project",
            "kind": "main",
            "checkpoint": "execution_initializer",
            "plan_status": "not_applicable",
        }
    ]
    assert _inventory(legacy) == before


def test_operator_confirmation_still_requires_actual_admission(legacy: Path):
    """Require actual admission after explicit operator confirmation."""
    host = build_storage_migration_host(
        project_root=legacy,
        workplace_root=None,
        device_config_path=legacy.parent / "device.yaml",
        configuration=ConfigurationProvider.pinned(PFConfig()),
        offline_confirmed=True,
    )
    context = host.context
    assert host.service.safety(context).state == "unknown"
    with ExecutionAdmission().maintenance(legacy, None):
        first = host.service.safety(context)
        assert first.state == "proven"
    assert host.service.safety(context).state == "unknown"
    with ExecutionAdmission().maintenance(legacy, None):
        assert host.service.safety(context).generation == first.generation


def test_known_live_runtime_blocks_offline_migration(legacy: Path):
    """Refuse offline migration while the known Runtime remains live."""
    workplace = legacy.parent / "workplace"
    state = workplace / "runtime/pf-runtime/service.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: operator-workplace\n", encoding="utf-8"
    )
    (legacy / ".pf/process-forge.local.yaml").write_text(
        json.dumps({"workplace": {"manifest": str(workplace / "workplace.yaml")}}),
        encoding="utf-8",
    )
    child, report = invoke(
        legacy, "--workplace-root", str(workplace), "--apply", "--offline-confirmed"
    )
    assert child.returncode == 1 and report["blocked"], report
    assert not (legacy / ".pf/data/execution-storage.json").exists()


def test_public_journals_import_before_and_after_storage_identity(tmp_path: Path):
    """Import public journals across the storage identity upgrade boundary."""
    from maintenance_integration.test_acceptance import _cli, _legacy_sources

    project, workplace, events, raw, _event = _legacy_sources(tmp_path)
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: journal-workplace\n", encoding="utf-8"
    )
    originals = {path: path.read_bytes() for path in (events, raw)}
    args = (
        "import",
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--apply",
        "--skip-invalid",
    )
    first = _cli(tmp_path, *args)
    assert first["status"] == "ready", first
    child, report = invoke(
        project, "--workplace-root", str(workplace), "--apply", "--offline-confirmed"
    )
    assert child.returncode == 0 and report["status"] == "ready", report
    identities = project / ".pf/data/storage-identities.json"
    before = identities.read_bytes()
    repeated = _cli(tmp_path, *args)
    assert repeated["status"] == "ready", repeated
    assert repeated["counts"]["imported"] == 0
    assert repeated["counts"]["already_present"] >= 2
    assert identities.read_bytes() == before
    child, result = invoke(
        project,
        "--workplace-root",
        str(workplace),
        "--project-database",
        "--apply",
        "--offline-confirmed",
    )
    assert child.returncode == 0 and result["state"] == "ready", result
    after_cutover = _cli(tmp_path, *args)
    assert after_cutover["migration_state"] == "ready", after_cutover
    assert after_cutover["counts"]["imported"] == 0
    assert after_cutover["counts"]["already_present"] >= 2
    assert [bundle["kind"] for bundle in after_cutover["backups"]] == ["project_main"]
    assert all(path.read_bytes() == content for path, content in originals.items())


def crash_import(project: Path, phase: str, workplace: Path | None = None) -> None:
    """Kill a real CLI process after durable SQL work, without Python cleanup."""
    script = """
import os, runpy, sys
from pathlib import Path
tool, project, device, phase, workplace = sys.argv[1:]
entry = runpy.run_path(tool)
from processforge_core.maintenance.execution_migration import ExecutionMigrationService
from processforge_core.maintenance import storage_migration
if phase == 'identity':
    original = storage_migration._publish_pin
    def publish(root, target, store_id, checksum, state):
        if target.kind == 'events' and state == 'ready':
            os._exit(77)
        return original(root, target, store_id, checksum, state)
    storage_migration._publish_pin = publish
else:
    name = '_import' if phase == 'import' else '_cutover'
    original = getattr(ExecutionMigrationService, name)
    def commit_then_die(self, *args, **kwargs):
        original(self, *args, **kwargs)
        os._exit(77)
    setattr(ExecutionMigrationService, name, commit_then_die)
args = ['--project-root', project, '--device-config', device, '--apply', '--offline-confirmed', '--json']
if workplace:
    args += ['--workplace-root', workplace]
raise SystemExit(entry['main'](args))
"""
    child = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            str(SOURCE / "tools/migrate-storage.py"),
            str(project),
            str(project.parent / "device.yaml"),
            phase,
            str(workplace) if workplace else "",
        ],
        cwd=SOURCE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert child.returncode == 77, child.stdout + child.stderr


@pytest.mark.parametrize("phase", ["import", "cutover"])
def test_offline_execution_resume_after_process_death(legacy: Path, phase: str):
    """Resume offline execution migration after its process dies."""
    import sqlite3

    source = legacy / ".pf/runtime/agent-runs/run/task/status.json"
    source_bytes = source.read_bytes()
    crash_import(legacy, phase)
    binding_path = legacy / ".pf/data/execution-storage.json"
    binding_bytes = binding_path.read_bytes()
    binding = json.loads(binding_bytes)
    database = legacy / ".pf" / binding["target_relative_path"]
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as sql:
        checkpoint, state = sql.execute(
            "SELECT checkpoint,state FROM execution_migrations"
        ).fetchone()
        assert checkpoint > 0
        assert state == ("importing" if phase == "import" else "ready")
    evidence = {
        path: path.read_bytes()
        for path in (legacy / ".pf").rglob("*")
        if path.is_file() and ("backup" in path.parts or path.name == "plan.json")
    }
    assert evidence
    child, report = invoke(legacy, "--resume", "--offline-confirmed")
    assert child.returncode == 0 and report["status"] == "ready", report
    route = select_execution_storage(
        legacy, configuration=ConfigurationProvider.pinned(PFConfig())
    )
    assert route.repository is not None
    record = route.repository.load(ExecutionKey("operator-project", "run", "task", 3))
    assert record is not None and json.loads(record.payload_json) == payload(
        "task", attempt=3
    )
    assert (
        binding_path.read_bytes() == binding_bytes
        and source.read_bytes() == source_bytes
    )
    assert all(path.read_bytes() == raw for path, raw in evidence.items())


def _file_hash(path: Path) -> str:
    if path.stat().st_size == 0:
        return hashlib.sha256(b"").hexdigest()
    # SQLite locks byte ranges in live SHM on Windows. Map the same bytes read-only.
    with (
        path.open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        return hashlib.sha256(data).hexdigest()


def _inventory(*roots: Path) -> dict[Path, str | None]:
    return {
        path: _file_hash(path) if path.is_file() else None
        for root in roots
        for path in root.rglob("*")
    }


def _follow_checkpoint_action(
    action: dict[str, Any], project: Path, workplace: Path, *, expected: int = 0
) -> dict[str, Any]:
    context = {
        "project_root": project,
        "workplace_root": workplace,
        "device_config": project.parent / "device.yaml",
    }
    assert action["read_only"] and action["kind"] == "script"
    assert action["id"] == "script:" + action["entrypoint"]
    argv = [
        sys.executable,
        "-B",
        str(SOURCE / action["entrypoint"]),
        *action["arguments"],
    ]
    for flag, name in action["context_arguments"].items():
        argv.extend((flag, str(context[name])))
    before = _inventory(project, workplace)
    child = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=SOURCE)
    assert child.returncode == expected, child.stdout + child.stderr
    assert not child.stderr
    assert _inventory(project, workplace) == before
    return json.loads(child.stdout)


def test_online_event_plan_inspection_matches_resume(request: pytest.FixtureRequest):
    """Match online event plan inspection with the corresponding resume."""
    from processforge_core.maintenance import project_event_coordinator as online

    from .test_project_event_history_resume import CoordinatorTest

    fixture = CoordinatorTest()
    request.addfinalizer(fixture.doCleanups)
    fixture.setUp()

    with patch.object(
        online._Coordinator, "create_backup", side_effect=RuntimeError("interrupted")
    ):
        with pytest.raises(RuntimeError, match="interrupted"):
            fixture.operation("apply")
    before = fixture.slot()
    assert before["state"] == "pending"
    args = ("--workplace-root", str(fixture.workplace), "--project-events")
    child, result = invoke(fixture.project, *args, "--inspect")
    assert (
        child.returncode == 1 and result["error"]["code"] == "storage_resume_required"
    )
    recovery = result["remediation"]
    assert (
        recovery["operator_action"] == "resume_project_events_with_compatible_runtime"
    )
    verified = [
        {
            "scope": "project",
            "kind": "events",
            "checkpoint": "online_project_events",
            "plan_status": "verified",
            "plan_checksum": before["plan_checksum"],
        }
    ]
    assert recovery["checkpoints"] == verified
    assert (
        _follow_checkpoint_action(
            recovery["next_action"], fixture.project, fixture.workplace
        )["checkpoints"]
        == verified
    )
    child, resumed = invoke(fixture.project, *args, "--resume")
    assert child.returncode == 0 and resumed["status"] == "ready", resumed
    assert fixture.slot() == {**before, "state": "ready"}


@pytest.mark.parametrize("scope", ["project", "workplace"])
def test_first_index_inspection_matches_resume(
    tmp_path: Path, scope: str, monkeypatch: pytest.MonkeyPatch
):
    """Match first-index inspection with the corresponding resume."""
    from processforge_core.maintenance import fresh_project as fresh
    from processforge_core.maintenance.storage_migration import _slot
    from processforge_core.sqlite_storage import adapter_identity_access

    from .test_fresh_project_domains import host_for, initialize, target_for

    project, workplace = tmp_path / "project", tmp_path / "workplace"
    project.mkdir()
    workplace.mkdir()
    assert fresh.create_project_storage_root(project)
    (project / ".pf/process-forge.yaml").write_text(
        "project:\n  id: index-owner\n", encoding="utf-8"
    )
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: workplace\n", encoding="utf-8"
    )
    bound_workplace = workplace if scope == "workplace" else None
    initialize(project, bound_workplace)
    host = host_for(project, bound_workplace)
    target = target_for(host, "search", scope)
    root = project / ".pf" if scope == "project" else workplace

    def interrupt(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(fresh, "_initialize_domain", interrupt)
        with (
            pytest.raises(RuntimeError, match="interrupted"),
            adapter_identity_access(
                target.target, host, writable=True, building_search_index=True
            ),
        ):
            pytest.fail("index opened before initialization completed")
    before = _slot(root, target)
    assert before is not None and before["state"] == "pending"
    args = ("--workplace-root", str(workplace)) if bound_workplace else ()
    child, result = invoke(project, *args, "--inspect")
    assert (
        child.returncode == 1 and result["error"]["code"] == "storage_resume_required"
    )
    recovery = result["remediation"]
    expected = [
        {
            "scope": scope,
            "kind": "search",
            "checkpoint": "domain_initializer",
            "plan_status": "not_applicable",
        }
    ]
    assert recovery["checkpoints"] == expected
    assert (
        recovery["operator_action"]
        == "confirm_writers_stopped_before_resuming_initializer"
    )
    assert (
        _follow_checkpoint_action(recovery["next_action"], project, workplace)[
            "checkpoints"
        ]
        == expected
    )
    child, resumed = invoke(project, *args, "--resume", "--offline-confirmed")
    assert child.returncode == 0 and resumed["status"] == "ready", resumed
    assert _slot(root, target) == {**before, "state": "ready"}


def test_offline_uuid_resume_after_process_death(tmp_path: Path):
    """Resume offline UUID migration after process death."""
    import sqlite3

    from maintenance_integration.test_acceptance import _cli, _legacy_sources

    project, workplace, events, raw, _event = _legacy_sources(tmp_path)
    (workplace / "workplace.yaml").write_text(
        "workplace:\n  id: journal-workplace\n", encoding="utf-8"
    )
    originals = {path: path.read_bytes() for path in (events, raw)}
    _cli(
        tmp_path,
        "import",
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--apply",
        "--skip-invalid",
    )
    crash_import(project, "identity", workplace)
    pins = project / ".pf/data/storage-identities.json"
    pending = next(
        row for row in json.loads(pins.read_bytes())["slots"] if row["kind"] == "events"
    )
    assert pending["state"] == "pending"
    evidence = {
        path: path.read_bytes()
        for path in (project / ".pf/data/storage-migrations").rglob("*")
        if path.is_file() and ("backup" in path.parts or path.name == "plan.json")
    }
    assert evidence
    pin_bytes = pins.read_bytes()
    child, report = invoke(project, "--workplace-root", str(workplace), "--inspect")
    assert child.returncode == 1 and report["status"] == "planned" and report["blocked"]
    assert report["error"]["code"] == "storage_resume_required"
    remediation = report["remediation"]
    assert remediation["target"] == {"scope": "project", "kind": "events"}
    assert any(
        target["scope"] == "project"
        and target["kind"] == "events"
        and target["state"] == "pending"
        for target in report["targets"]
    )
    action = remediation["next_action"]
    assert action["context_arguments"] == {
        "--project-root": "project_root",
        "--workplace-root": "workplace_root",
        "--device-config": "device_config",
    }
    verified = {
        "scope": "project",
        "kind": "events",
        "plan_status": "verified",
        "plan_checksum": pending["plan_checksum"],
    }
    assert remediation["checkpoints"] == [verified]
    assert _follow_checkpoint_action(action, project, workplace)["checkpoints"] == [
        verified
    ]
    assert remediation["operator_action"] == "verify_plan_and_confirm_writers_stopped"

    plan_file = next(
        p
        for p in evidence
        if p.name == "plan.json" and p.parent.name == pending["plan_checksum"][7:]
    )

    def consolidation_blocker():
        child, blocked = invoke(
            project,
            "--workplace-root",
            str(workplace),
            "--project-database",
            "--apply",
            "--offline-confirmed",
        )
        assert (
            child.returncode == 1
            and blocked["error"]["code"] == "storage_resume_required"
        ), blocked
        assert blocked["requested_target"] == {
            "scope": "project",
            "kind": "project_database",
        }
        assert blocked["remediation"]["target"] == {
            "scope": "project",
            "kind": "events",
        }
        return blocked["remediation"]

    assert consolidation_blocker()["checkpoints"] == [verified]
    original_plan = plan_file.read_bytes()
    plan_file.unlink()
    _, missing = invoke(project, "--workplace-root", str(workplace), "--inspect")
    assert missing["error"] == report["error"]
    consolidation = consolidation_blocker()
    assert consolidation["checkpoints"] == missing["remediation"]["checkpoints"]
    assert consolidation["operator_action"] == "recover_and_verify_original_plan"
    assert missing["remediation"]["checkpoints"][0]["plan_status"] == "missing"
    assert (
        missing["remediation"]["operator_action"] == "recover_and_verify_original_plan"
    )
    assert (
        _follow_checkpoint_action(action, project, workplace, expected=1)["checkpoints"]
        == missing["remediation"]["checkpoints"]
    )
    refused, absent_plan = invoke(
        project, "--workplace-root", str(workplace), "--resume", "--offline-confirmed"
    )
    assert (
        refused.returncode == 1
        and absent_plan["error"]["code"] == "migration_source_unavailable"
    )
    assert pins.read_bytes() == pin_bytes
    plan_file.write_bytes(b'{"kind":"raw"}')
    assert (
        _follow_checkpoint_action(action, project, workplace, expected=1)[
            "checkpoints"
        ][0]["plan_status"]
        == "invalid"
    )
    plan_file.write_bytes(original_plan)

    inventory = json.loads(pin_bytes)
    raw_slot = next(row for row in inventory["slots"] if row["kind"] == "raw")
    assert raw_slot["state"] == "ready"
    raw_slot["state"] = "pending"
    pins.write_text(json.dumps(inventory), encoding="utf-8")
    _, multiple = invoke(project, "--workplace-root", str(workplace), "--inspect")
    assert multiple["remediation"]["target"] == {"scope": "project", "kind": "unknown"}
    checkpoints = _follow_checkpoint_action(action, project, workplace)["checkpoints"]
    assert {row["kind"] for row in checkpoints} == {"events", "raw"}
    assert all(row["plan_status"] == "verified" for row in checkpoints)
    pins.write_bytes(pin_bytes)
    assert pins.read_bytes() == pin_bytes
    assert all(
        path.read_bytes() == data for path, data in {**originals, **evidence}.items()
    )
    child, report = invoke(
        project, "--workplace-root", str(workplace), "--resume", "--offline-confirmed"
    )
    assert child.returncode == 0 and report["status"] == "ready", report
    ready = next(
        row for row in json.loads(pins.read_bytes())["slots"] if row["kind"] == "events"
    )
    assert ready == {**pending, "state": "ready"}
    assert all(
        path.read_bytes() == data for path, data in {**originals, **evidence}.items()
    )
    database = project / ".pf/data/pf.sqlite3"
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert not database.with_name(database.name + "-shm").exists()
    assert _follow_checkpoint_action(action, project, workplace)["checkpoints"] == []
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("PRAGMA user_version=1")
        assert database.with_name(database.name + "-shm").exists()
        assert (
            _follow_checkpoint_action(action, project, workplace)["checkpoints"] == []
        )
        writer.rollback()
