"""Compare a stopped Work catalog, its cold copy and an isolated SQL rehearsal."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from processforge_core.database import (
    Database,
    DatabaseFactory,
    DatabaseIdentity,
    DatabaseTarget,
    SchemaManager,
    SqlStatement,
)
from processforge_core.executions.schema import EXECUTION_SCHEMA
from processforge_core.maintenance.contracts import MaintenanceError, MigrationSafety
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
)
from processforge_core.work.import_artifacts import ArtifactRef
from processforge_core.work.import_store import SCHEMAS, ImportCheckpoint
from processforge_core.work.mutation_codec import encode
from processforge_core.work.mutation_model import (
    EntityAfter,
    EntityEdit,
    EntityKey,
    ExpectedEntity,
    MutationError,
    MutationPlan,
    ReadProof,
    StoreBinding,
)
from processforge_core.work.repository import SqlWorkRepository
from processforge_core.work.selection_queries import CanonicalSelectionQueries

_BINDING = StoreBinding("project", "a" * 32, "project", 7)
_TASK = ".pf/assignments/task.yaml"
_STORE = ".pf/data/pf.sqlite3"
_LINKS = [
    {"id": "task", "status": "done", "label": "first"},
    {"id": "task", "status": "blocked", "label": "second"},
]


def _write(path: Path, **record: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, **record}), encoding="utf-8")


def _database(path: Path, binding: StoreBinding) -> Database:
    identity = DatabaseIdentity(binding.store_id, "project", binding.project_id)
    return Database(DatabaseFactory.resolve_driver(), DatabaseTarget(path, identity))


def _copies(base: Path, project: Path, binding: StoreBinding) -> WorkImportPermit:
    backup = base / "backup"
    restore = base / "restore"
    shutil.copytree(project, backup)
    restore.mkdir()
    shutil.copy2(backup / _STORE, restore / "work-rehearsal.sqlite3")
    return WorkImportPermit(
        project,
        backup,
        restore,
        binding,
        MigrationSafety("proven", "generation", ("stopped", "archived", "restored")),
    )


def _published_copies(base: Path, project: Path) -> WorkImportPermit:
    source = json.loads((project / ".pf/data/execution-storage.json").read_bytes())
    owner = source["project_id"]
    binding = StoreBinding(owner, source["store_id"], owner, 2)
    SchemaManager().apply(_database(project / _STORE, binding), SCHEMAS)
    return _copies(base, project, binding)


def _kit(base: Path, *, empty: bool = False) -> WorkImportPermit:
    project = base / "source"
    flow = project / ".pf"
    _write(flow / "process-forge.yaml", project={"id": "project"})
    _write(
        flow / "data/execution-storage.json",
        project_id="project",
        profile_id="project_main",
        target_relative_path="data/pf.sqlite3",
        store_id=_BINDING.store_id,
    )
    db = _database(project / _STORE, _BINDING)
    SchemaManager().initialize(db, (EXECUTION_SCHEMA, *SCHEMAS))
    with db.transaction() as sql:
        sql.execute(
            SqlStatement(
                "INSERT INTO execution_state VALUES(1,'project',1,'sql','ready','complete',1,1,NULL,NULL)"
            )
        )
    if not empty:
        _write(
            flow / "runs/closed/run.yaml", id="closed", status="completed", tasks=_LINKS
        )
        _write(flow / "runs/empty/run.yaml", id="empty", status="draft", tasks=[])
        _write(project / _TASK, id="task", run_id="closed", status="open")
        _write(
            flow / "assignments/first-assignment.yaml",
            id="first-assignment",
            run_id="project-onboarding-project",
            process="project-onboarding",
            status="open",
        )
    return _copies(base, project, _BINDING)


def _path(permit: WorkImportPermit) -> Path:
    return permit.restore / "work-rehearsal.sqlite3"


def _change(permit: WorkImportPermit, sql: str) -> None:
    with closing(sqlite3.connect(_path(permit))) as connection, connection:
        connection.execute(sql)


def _disconnect_sources(permit: WorkImportPermit, *other_backups: Path) -> None:
    """Make the fixture trees unavailable after the last host check."""
    for root in (permit.project, permit.backup, *other_backups):
        root.rename(root.with_suffix(".offline"))


def _blocked_after_reopen(permit: WorkImportPermit) -> None:
    repo = SqlWorkRepository(_database(_path(permit), permit.binding), permit.binding)
    key = EntityKey("run", "new")
    value = encode({"id": "new", "status": "draft"})
    plan = MutationPlan(
        "write",
        None,
        value,
        value,
        value,
        ReadProof(
            repo.active_work().catalog_revision,
            (ExpectedEntity(key, None),),
            permit.binding,
        ),
        (EntityEdit(EntityAfter(key, value), value, ""),),
    )
    with pytest.raises(MutationError, match="^work_import_read_only$"):
        repo.apply(plan)


def test_order_active_rows_and_installer_history(tmp_path: Path) -> None:
    """Preserve both occurrence statuses and the standalone installer assignment."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    original = (permit.project / _STORE).read_bytes()
    plan = job.plan()
    assert (plan.entities, plan.members) == (4, 2)
    assert _path(permit).read_bytes() == original
    receipt = job.apply(plan)
    assert ProjectWorkImport(lambda: permit).apply(plan) == receipt
    db = _database(_path(permit), permit.binding)
    repo = SqlWorkRepository(db, permit.binding)
    active = repo.active_work()
    assert [r.key.entity_id for r in active.runs] == ["empty"]
    assert [t.key.entity_id for t in active.assignments] == ["first-assignment", "task"]
    installer = EntityKey("assignment", "first-assignment")
    history = json.loads(repo.history(installer).records[0].body.body)
    raw = (permit.backup / ".pf" / history["path"]).read_bytes()
    assert history["sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert history["run_id"] == "project-onboarding-project"
    with db.read() as sql:
        selected = CanonicalSelectionQueries(
            sql, project_uuid="project"
        ).current_active()
        assert [(row.assignment_id, row.key.ordinal) for row in selected.rows] == [
            ("task", 0),
            ("task", 1),
        ]
    with closing(sqlite3.connect(_path(permit))) as conn:
        links = conn.execute("SELECT member_payload FROM work_members ORDER BY ordinal")
        assert [json.loads(row[0]) for row in links] == _LINKS
        assert conn.execute("SELECT origin FROM work_operations").fetchall() == [
            ("legacy_import",)
        ]
        assert conn.execute("SELECT 1 FROM work_events").fetchone() is None
        assert conn.execute("SELECT 1 FROM work_outbox").fetchone() is None
    _blocked_after_reopen(permit)
    assert (
        (permit.project / _STORE).read_bytes()
        == (permit.backup / _STORE).read_bytes()
        == original
    )


@pytest.mark.parametrize("empty", [False, True])
def test_checkpoint_rollback_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    """Undo a pre-commit interruption and reconcile a lost reply after commit."""
    permit = _kit(tmp_path, empty=empty)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    finish = ImportCheckpoint.finish

    def interrupt(checkpoint: ImportCheckpoint) -> str:
        finish(checkpoint)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(ImportCheckpoint, "finish", interrupt)
        with pytest.raises(MaintenanceError):
            job.apply(plan)
    with closing(sqlite3.connect(_path(permit))) as db:
        assert db.execute("SELECT 1 FROM work_state").fetchall() == []
        assert db.execute("SELECT 1 FROM work_migrations").fetchall() == []
    receipt = job.apply(plan)
    assert plan.entities == (0 if empty else 4)
    assert ProjectWorkImport(lambda: permit).apply(plan) == receipt
    _blocked_after_reopen(permit)
    _change(permit, "DELETE FROM work_selection_state")
    with pytest.raises(MaintenanceError):
        job.apply(plan)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_entities SET status_raw='completed' WHERE entity_id='task'",
        "DELETE FROM work_history",
        "DELETE FROM work_members",
        "DELETE FROM work_operation_state",
        "DELETE FROM work_run_selection",
        "UPDATE work_migrations SET cursor='other'",
        "DELETE FROM work_migrations",
        "DROP INDEX work_entity_status",
    ],
)
def test_retry_detects_damage(tmp_path: Path, damage: str) -> None:
    """Recheck the projection and derived values, including the checkpoint itself."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    job.apply(plan)
    _change(permit, damage)
    with pytest.raises(MaintenanceError):
        job.apply(plan)
    with pytest.raises(MaintenanceError):
        job.plan()


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        (
            "INSERT INTO work_history SELECT project_id,seq+100,operation_id,"
            "entity_kind,entity_id,entity_revision+1,record_version,history_kind,"
            "body,body_hash,occurred_at FROM work_history WHERE seq=2",
            "work_import_incomplete",
        ),
        ("DELETE FROM work_history WHERE seq=5", "work_import_incomplete"),
        ("DELETE FROM work_operation_state", "work_import_checkpoint_mismatch"),
        (
            "UPDATE work_operation_state SET last_error_code='failed'",
            "work_import_checkpoint_mismatch",
        ),
        (
            "UPDATE work_operations SET accepted_seq=77",
            "work_import_checkpoint_mismatch",
        ),
        (
            "UPDATE work_operations SET accepted_body=request_body||' '",
            "work_import_checkpoint_mismatch",
        ),
        (
            "UPDATE work_state SET next_change_seq=700",
            "work_import_checkpoint_mismatch",
        ),
        (
            "UPDATE work_state SET migration_id=NULL,plan_hash=NULL",
            "work_import_checkpoint_mismatch",
        ),
        (
            "UPDATE work_entities SET changed_seq=100 WHERE changed_seq=2",
            "work_import_projection_mismatch",
        ),
        (
            "DELETE FROM work_members WHERE ordinal=256",
            "work_import_membership_mismatch",
        ),
        (
            "UPDATE work_members SET ordinal=257 WHERE ordinal=256",
            "work_import_membership_mismatch",
        ),
        (
            "INSERT INTO work_members SELECT project_id,run_id,run_kind,257,"
            "assignment_ref,member_status,member_payload FROM work_members "
            "WHERE ordinal=256",
            "work_import_membership_mismatch",
        ),
        (
            "UPDATE work_members SET assignment_ref='other' WHERE ordinal=255",
            "work_import_membership_mismatch",
        ),
        (
            "DELETE FROM work_selection_edges WHERE ordinal=256",
            "work_import_selection_mismatch",
        ),
        (
            "INSERT INTO work_selection_state VALUES('other',2,1)",
            "work_import_selection_mismatch",
        ),
        (
            "UPDATE work_selection_edges SET a='other' WHERE ordinal=255",
            "work_import_selection_mismatch",
        ),
        (
            "UPDATE work_selection_edges SET cur_local=0 WHERE ordinal=0",
            "work_import_selection_mismatch",
        ),
        (
            "UPDATE work_selection_edges SET ordinal=257 WHERE ordinal=256",
            "work_import_selection_mismatch",
        ),
        (
            "DELETE FROM work_selection_edges WHERE ordinal=-1",
            "work_import_selection_mismatch",
        ),
        (
            "UPDATE work_run_selection SET cat_local_n=0 WHERE r='closed'",
            "work_import_selection_mismatch",
        ),
        (
            "UPDATE work_standalone_selection SET process_raw='other'",
            "work_import_selection_mismatch",
        ),
    ],
)
def test_projection_before_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, reason: str
) -> None:
    """Check all rows across a fetch boundary before any receipt can mask damage."""
    permit = _kit(tmp_path)
    links = [dict(_LINKS[0], label=str(i)) for i in range(257)]
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/runs/closed/run.yaml",
            id="closed",
            status="completed",
            tasks=links,
        )
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    finish = ImportCheckpoint.finish

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        assert checkpoint.sql.execute(SqlStatement(damage)).affected_rows == 1
        return finish(checkpoint)

    with monkeypatch.context() as patch:
        patch.setattr(ImportCheckpoint, "finish", corrupt)
        with pytest.raises(MaintenanceError, match=reason):
            job.apply(plan)
    with closing(sqlite3.connect(_path(permit))) as conn:
        assert conn.execute("SELECT 1 FROM work_state").fetchone() is None
        assert conn.execute("SELECT 1 FROM work_migrations").fetchone() is None
        assert conn.execute("SELECT 1 FROM work_selection_edges").fetchone() is None
    receipt = job.apply(plan)
    assert receipt.plan.members == 257
    assert job.apply(plan) == receipt
    with _database(_path(permit), permit.binding).read() as sql:
        selected = CanonicalSelectionQueries(
            sql, project_uuid="project"
        ).current_active()
        assert [(row.assignment_id, row.key.ordinal) for row in selected.rows] == [
            (entry["id"], i) for i, entry in enumerate(links)
        ]


@pytest.mark.parametrize("size", [255, 256, 257])
def test_exact_batch_sizes(tmp_path: Path, size: int) -> None:
    """Compare equal numbers of entities, history rows, members and derived edges."""
    permit = _kit(tmp_path, empty=True)
    names = [f"task-{i:03d}" for i in range(size - 1)]
    links = [{"id": name, "status": "done"} for name in [*names, names[0]]]
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/runs/one/run.yaml", id="one", status="completed", tasks=links
        )
        for name in names:
            _write(
                root / f".pf/assignments/{name}.yaml",
                id=name,
                run_id="one",
                status="open",
            )
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert plan.entities == plan.members == size
    assert job.apply(plan) == job.apply(plan)
    with _database(_path(permit), permit.binding).read() as sql:
        result = CanonicalSelectionQueries(sql, project_uuid="project").current_active()
        assert [(row.assignment_id, row.key.ordinal) for row in result.rows] == [
            (entry["id"], i) for i, entry in enumerate(links)
        ]


def test_orchestration_artifacts_do_not_supply_a_process_pin(tmp_path: Path) -> None:
    """Keep the plan and resolution files opaque. Refuse an unproven worker pin."""
    permit = _kit(tmp_path)
    for root in (permit.project, permit.backup):
        for name in (
            "orchestrator-plan.yaml",
            "orchestrator-shell-plan.normalized.yaml",
            "config-resolution-report.yaml",
        ):
            _write(root / ".pf/runs/closed" / name, run={"id": "closed"})
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    assert plan.entities == 4
    for root in (permit.project, permit.backup):
        _write(
            root / ".pf/contexts/assignment-capsules/task.capsule.yaml",
            capsule={"assignment_id": "task"},
            process_execution={"capture_origin": "legacy_run_new_context"},
        )
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        job.plan()


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("where", ["backup", "second_check"])
def test_empty_publication_directory(tmp_path: Path, sealed: bool, where: str) -> None:
    """An empty witness directory is not a legacy catalog without an index."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    receipt = job.apply(plan) if sealed else None
    root = permit.backup if where == "backup" else permit.project
    directory = root / ".pf/runs/.start-publications"
    if where == "backup":
        directory.mkdir()

    def alter() -> WorkImportPermit:
        if where == "second_check":
            directory.mkdir()
        return permit

    answers = iter([lambda: permit, alter])
    with pytest.raises(MaintenanceError, match="work_import_incomplete_index"):
        ProjectWorkImport(lambda: next(answers)()).apply(plan)
    with closing(sqlite3.connect(_path(permit))) as db:
        assert db.execute("SELECT COUNT(*) FROM work_migrations").fetchone() == (
            int(sealed),
        )
    directory.rmdir()
    result = job.apply(plan)
    if receipt is not None:
        assert result == receipt
    assert job.apply(plan) == result


@pytest.mark.parametrize("empty", [False, True])
def test_checkpoint_alone_still_blocks_normal_writes(
    tmp_path: Path, empty: bool
) -> None:
    """Losing both state markers does not remove a persisted rehearsal receipt."""
    permit = _kit(tmp_path, empty=empty)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    job.apply(plan)
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    _blocked_after_reopen(permit)
    with pytest.raises(MaintenanceError):
        job.apply(plan)


@pytest.mark.parametrize("legacy", [False, True])
def test_surviving_records_or_legacy_receipt_block_writes(
    tmp_path: Path, legacy: bool
) -> None:
    """A missing or obsolete seal cannot authorize a compact-only mutation."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    job.apply(plan)
    _change(permit, "UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
    if legacy:
        _change(permit, "DELETE FROM work_records")
        _change(
            permit,
            "UPDATE work_migrations SET migration_id='work-catalog-rehearsal-v1', descriptor_version=1",
        )
    else:
        _change(permit, "DELETE FROM work_migrations")
    _blocked_after_reopen(permit)
    with pytest.raises(MaintenanceError):
        job.apply(plan)


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5])
def test_surviving_import_operation_blocks_writes(tmp_path: Path, version: int) -> None:
    """Losing the seal and every full body must not reopen an imported catalog."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    job.apply(job.plan())
    path = _path(permit)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE work_state SET migration_id=NULL, plan_hash=NULL")
        db.execute("DELETE FROM work_migrations")
        if version < 3:
            db.execute("DROP TABLE work_continuation_records")
            db.execute(
                "DELETE FROM pf_schema_versions WHERE namespace='work_continuation_records'"
            )
        if version < 4:
            db.execute("DROP TABLE work_handoff_records")
            db.execute(
                "DELETE FROM pf_schema_versions WHERE namespace='work_handoff_records'"
            )
        if version < 5:
            db.execute("DROP TABLE work_artifact_refs")
            db.execute(
                "DELETE FROM pf_schema_versions WHERE namespace='work_artifact_refs'"
            )
            operation = (f"work-catalog-rehearsal-v{version}",)
            db.execute("UPDATE work_operations SET operation_id=?", operation)
            db.execute("UPDATE work_operation_state SET operation_id=?", operation)
            db.execute("UPDATE work_history SET operation_id=?", operation)
        if version == 1:
            db.execute("DROP TABLE work_records")
            db.execute("DELETE FROM pf_schema_versions WHERE namespace='work_records'")
        else:
            db.execute("DELETE FROM work_records")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        before = list(db.iterdump())
    _blocked_after_reopen(permit)
    with closing(sqlite3.connect(path)) as db:
        assert list(db.iterdump()) == before


def test_ordinary_operation_id_is_not_an_import(tmp_path: Path) -> None:
    """An ordinary B3 operation can share an ID without inheriting the import fence."""
    from tests.work.test_work_repository import Harness

    store = Harness(tmp_path)
    plan = store.plan([("run", "r", {})], key=None)
    store.repo.apply(replace(plan, operation_id="work-catalog-rehearsal-v1"))
    update = store.plan([("run", "r", {})], key=None)
    assert store.repo.apply(update).acceptance == "accepted"


def test_unavailable_permit_does_not_expose_host_details() -> None:
    """Stop before any file access if the independent verifier fails."""

    def unavailable() -> WorkImportPermit:
        raise RuntimeError("private host diagnostics")

    with pytest.raises(MaintenanceError, match="^work_import_not_admitted$"):
        ProjectWorkImport(unavailable).plan()


@pytest.mark.parametrize("committed", [False, True])
def test_recheck_admission_and_backup(tmp_path: Path, committed: bool) -> None:
    """A saved plan or successful write conveys no host permission on retry."""
    permit = _kit(tmp_path)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    if committed:
        job.apply(plan)
    changed = replace(permit, safety=replace(permit.safety, generation="new"))
    with pytest.raises(MaintenanceError, match="work_import_plan_mismatch"):
        ProjectWorkImport(lambda: changed).apply(plan)
    for check in (1, 2):
        refused = replace(permit, safety=replace(permit.safety, evidence=()))
        answers = iter([permit] * (check - 1) + [refused])
        with pytest.raises(MaintenanceError, match="work_import_not_admitted"):
            ProjectWorkImport(lambda: next(answers)).apply(plan)
    (permit.backup / _TASK).unlink()
    with pytest.raises(MaintenanceError, match="work_import_backup_mismatch"):
        job.apply(plan)


def test_changed_source_same_time_and_size(tmp_path: Path) -> None:
    """Match contents on both sides of the independent host call."""
    permit = _kit(tmp_path)
    plan = ProjectWorkImport(lambda: permit).plan()
    source = permit.project / _TASK
    stamp = source.stat()

    def alter() -> WorkImportPermit:
        source.write_bytes(source.read_bytes().replace(b"open", b"done"))
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return permit

    answers = iter([lambda: permit, alter])
    with pytest.raises(MaintenanceError, match="migration_source_changed"):
        ProjectWorkImport(lambda: next(answers)()).apply(plan)
    shutil.copy2(source, permit.backup / _TASK)
    with pytest.raises(MaintenanceError, match="work_import_plan_mismatch"):
        ProjectWorkImport(lambda: permit).apply(plan)


@pytest.mark.parametrize(
    "entry,body",
    [
        (
            _TASK,
            '{"schema_version":1,"id":"task","status":"ready","status":"done","run_id":"closed"}',
        ),
        (
            _TASK,
            '{"schema_version":1,"id":"task","status":"unknown","run_id":"closed"}',
        ),
        (_TASK, '{"schema_version":1,"id":"task","status":"ready","run_id":"other"}'),
        (
            ".pf/assignments/orphan.yaml",
            '{"schema_version":1,"id":"orphan","status":"ready","run_id":"empty"}',
        ),
        (".pf/runs/empty/completion-intent.yaml", "{}"),
        (".pf/runs/closed/start-intent.json", "{}"),
        (".pf/runs/closed/start-failure.json", "{}"),
        (
            ".pf/assignments/first-assignment.yaml.candidate",
            '{"schema_version":1,"id":"first-assignment","status":"open",'
            '"run_id":"project-onboarding-project","process":"project-onboarding"}',
        ),
        (".pf/runs/empty/normalized.yaml", "{}"),
        (".pf/assignments/task.lock", ""),
        (".pf/data/pf.sqlite3-wal", ""),
    ],
)
def test_incomplete_or_ambiguous_source(tmp_path: Path, entry: str, body: str) -> None:
    """Refuse an invalid catalog even with matching backup bytes."""
    permit = _kit(tmp_path)
    for root in (permit.project, permit.backup):
        (root / entry).write_text(body, encoding="utf-8")
    with pytest.raises(MaintenanceError):
        ProjectWorkImport(lambda: permit).plan()


def test_plan_without_run_publication(tmp_path: Path) -> None:
    """Matching copies of an orchestration plan cannot supply the missing Run."""
    permit = _kit(tmp_path)
    for root in (permit.project, permit.backup):
        _write(root / ".pf/runs/pending/orchestrator-plan.yaml", id="pending")
    with pytest.raises(MaintenanceError, match="work_import_incomplete_run"):
        ProjectWorkImport(lambda: permit).plan()


def test_restore_boundaries(tmp_path: Path) -> None:
    """Reject the source itself, hard links and a valid but unrelated restore."""
    permit = _kit(tmp_path)
    nested = replace(permit, backup=permit.project)
    with pytest.raises(MaintenanceError, match="work_import_path_invalid"):
        ProjectWorkImport(lambda: nested).plan()
    _path(permit).unlink()
    os.link(permit.backup / _STORE, _path(permit))
    with pytest.raises(MaintenanceError, match="work_import_path_invalid"):
        ProjectWorkImport(lambda: permit).plan()
    _path(permit).unlink()
    shutil.copy2(permit.backup / _STORE, _path(permit))
    _change(permit, "CREATE TABLE unrelated(n INTEGER)")
    with pytest.raises(MaintenanceError, match="work_import_restore_mismatch"):
        ProjectWorkImport(lambda: permit).plan()


def test_published_numeric_strings_survive_import(tmp_path: Path) -> None:
    """Keep the literal read grant, source version and output ID across publication."""
    import processforge as core
    import yaml
    from process_execution_smoke_support import assignment, fixture, run

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.context import scope_allows

    project = tmp_path / "source"
    content = b"pinned input"
    checksum = "sha256:" + hashlib.sha256(content).hexdigest()
    output = {"id": "42", "path": "docs/out.md", "type": "document", "required": True}
    with fixture() as (workplace, original, _):
        (original / "0").write_bytes(content)
        execution = bind_process_events(
            ProcessExecutionService(original, workplace, core), ProcessEventRecorder()
        )
        started = execution.start(
            objective="Publish numeric strings",
            scope_intent={
                "schema_version": 1,
                "assignment": {
                    "allowed_actions": ["read", "write_product"],
                    "allowed_files": ["docs/out.md"],
                    "allowed_read_files": ["0"],
                    "required_sources": ["0"],
                    "required_outputs": [output],
                },
            },
        )
        assert started["action"] == "created_new"
        task_id = started["assignment_id"]
        state = execution.state(
            run_id=started["run_id"],
            assignment_id=task_id,
            context_id=started["context"]["id"],
        )
        assert state["context"] == started["context"]
        assert state["context"]["validation"]["status"] == "valid"
        assert state["execution_readiness"]["allowed_read_files"] == ["0"]
        shutil.copytree(original, project)

    task = assignment(project, started)
    raw = core.assignment_capsule_path(project, task_id).read_bytes()
    capsule = yaml.safe_load(raw)
    contract = capsule["execution_contract"]
    intent = contract["assignment_intent"]
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    assert state["context"]["checksum"] == digest
    for record in (run(project, started), task):
        assert record["process_execution"]["assignment_capsule_checksum"] == digest
    assert task["allowed_read_files"] == task["required_sources"] == ["0"]
    assert task["required_outputs"] == [output]
    assert intent["required_sources"] == ["0"]
    assert "0" in capsule["context"]["required_sources"]
    for view in (capsule, contract, intent):
        assert view["scope"]["allowed_read_files"] == ["0"]
        assert view["outputs"]["required_outputs"] == [output]
    assert scope_allows(contract["scope"], "0", "read")
    assert not scope_allows(contract["scope"], "00", "read")
    (source,) = contract["required_sources"]
    assert source["path"] == "0"
    assert source["checksum"] == checksum

    permit = _published_copies(tmp_path, project)
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    receipt = job.apply(plan)
    assert receipt.plan == plan

    # Matching copies still have to agree with the pinned intent.
    changed = dict(task, required_outputs=[dict(output, id="43")])
    for root in (project, permit.backup):
        _write(root / ".pf/assignments" / f"{task_id}.yaml", **changed)
    with pytest.raises(MaintenanceError, match="^work_import_contract_mismatch$"):
        job.plan()

    _disconnect_sources(permit)
    repo = SqlWorkRepository(_database(_path(permit), permit.binding), permit.binding)
    assert repo.imported_record(receipt.proof(EntityKey("assignment", task_id))) == task
    assert repo.imported_artifacts(receipt.artifact_proof("assignment", task_id)) == (
        ArtifactRef("/required_sources/0", "0"),
        ArtifactRef("/required_outputs/0", "docs/out.md", "42"),
        ArtifactRef(
            "/execution_contract/required_sources/0",
            "0",
            version="pinned",
            checksum=checksum,
            size=len(content),
        ),
    )


def _check_pinned_history(permit: WorkImportPermit, folder: Path) -> None:
    """Keep both local checksums valid while changing only a pinned scalar type."""
    import yaml

    from processforge_core.process_execution import canonical_fingerprint
    from processforge_core.work.start_intent import fingerprint

    start = folder / "start-intent.json"
    cancel = next(folder.glob("cancellation-*.yaml"))
    for source, applied, key, digest, value in (
        (start, folder / "start-applied.json", "run", fingerprint, True),
        (
            cancel,
            cancel.with_suffix(".applied.json"),
            "before_run",
            canonical_fingerprint,
            1.0,
        ),
    ):
        raw = source.read_bytes()
        saved = applied.read_bytes()
        intent = json.loads(raw) if source == start else yaml.safe_load(raw)
        receipt = json.loads(saved)
        original = intent.pop("checksum")
        assert original == receipt["checksum"] == digest(intent)
        definition = intent[key]["process_execution"]["definition"]
        assert type(definition["schema_version"]) is int
        assert definition["schema_version"] == value
        definition["schema_version"] = value
        checksum = digest(intent)
        assert checksum != receipt["checksum"]
        intent["checksum"] = receipt["checksum"] = checksum
        backup = permit.backup / folder.relative_to(permit.project)
        for root in (folder, backup):
            (root / source.name).write_text(json.dumps(intent), encoding="utf-8")
            (root / applied.name).write_text(json.dumps(receipt), encoding="utf-8")
        with pytest.raises(MaintenanceError, match="^work_import_invalid_catalog$"):
            ProjectWorkImport(lambda: permit).plan()
        for root in (folder, backup):
            (root / source.name).write_bytes(raw)
            (root / applied.name).write_bytes(saved)


def test_publication_session_and_continuations(tmp_path: Path) -> None:
    """Import real published Work and verify precise links without resuming it."""
    import processforge as core
    import yaml
    from process_execution_smoke_support import fixture

    from processforge_core.agents.process_events import ProcessEventRecorder
    from processforge_core.composition import bind_process_events
    from processforge_core.maintenance.work_evidence import frozen_contract
    from processforge_core.process_execution import ProcessExecutionService
    from processforge_core.work.continuation import ContinuationService

    project = tmp_path / "source"
    with fixture() as (workplace, original, first):
        events = ProcessEventRecorder()
        execution = bind_process_events(
            ProcessExecutionService(original, workplace, core), events
        )
        start = partial(
            execution.start,
            objective="Check project catalog",
            session_id="bound-session",
            scope_intent={
                "schema_version": 1,
                "assignment": {
                    "allowed_actions": ["read", "write_product", "write_artifact"],
                    "allowed_files": ["docs/**"],
                    "allowed_read_files": ["notes/**"],
                    "ownership": {
                        "owner_id": "author",
                        "writer": True,
                        "role": "developer",
                    },
                },
            },
        )
        with (
            patch.object(
                ProcessExecutionService,
                "_write_projection",
                side_effect=OSError("interrupted"),
            ),
            pytest.raises(OSError, match="interrupted"),
        ):
            start()
        started = start()
        selected = dict(
            run_id=started["run_id"],
            assignment_id=started["assignment_id"],
            context_id=started["context"]["id"],
        )
        service = ContinuationService(original, workplace, core, events=events)
        for name in ("next-one", "next-two"):
            service.create(continuation_id=name, **selected, apply=True)
        resume = partial(
            service.resume, continuation_id="next-one", session_id="bound-session"
        )
        write_yaml = ProcessExecutionService._atomic_yaml

        def fail_marker(
            owner: ProcessExecutionService, path: Path, value: dict
        ) -> None:
            if path.name == "next-one.yaml" and value.get("status") == "resumed":
                raise OSError("interrupted resume marker")
            write_yaml(owner, path, value)

        with patch.object(ProcessExecutionService, "_atomic_yaml", fail_marker):
            interrupted = resume()
        assert interrupted["action"] == "selection_committed"
        assert interrupted["remediation"] == "retry_same_resume"
        selections = original / ".pf/continuations/selections"
        saved = next(selections.glob("*.yaml")).read_bytes()
        assert resume()["action"] == "continued"
        assert next(selections.glob("*.yaml")).read_bytes() == saved
        service.cancel_work(
            run_id=first["run_id"],
            assignment_id=first["assignment_id"],
            context_id=first["context"]["id"],
            capsule_checksum=first["context"]["checksum"],
            reason="Finish isolated example",
            apply=True,
        )
        shutil.copytree(original, project)

    permit = _published_copies(tmp_path, project)
    binding = permit.binding
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    flow = project / ".pf"
    run = flow / "runs" / started["run_id"] / "run.yaml"
    cancelled = flow / "runs" / first["run_id"]
    capsule = core.assignment_capsule_path(project, started["assignment_id"])
    continuation = flow / "continuations/next-one.yaml"
    selection = next((flow / "continuations/selections").glob("*.yaml"))
    task = flow / "assignments" / (started["assignment_id"] + ".yaml")
    ended = flow / "assignments" / (first["assignment_id"] + ".yaml")

    def rejected(path: Path, *fields: str | int, value: object = None) -> None:
        raw = path.read_bytes()
        backup = permit.backup / path.relative_to(project)
        if fields:
            record = nested = yaml.safe_load(raw)
            for key in fields[:-1]:
                nested = nested[key]
            nested[fields[-1]] = value
            for entry in (path, backup):
                entry.write_text(json.dumps(record), encoding="utf-8")
        else:
            for entry in (path, backup):
                entry.unlink()
        with pytest.raises(MaintenanceError):
            job.plan()
        for entry in (path, backup):
            entry.write_bytes(raw)

    failure = run.parent / "start-failure.json"
    original_failure = failure.read_bytes()
    assert json.loads(original_failure)["phase"] == "projection"
    for field in ("run_id", "assignment_id", "checksum"):
        rejected(failure, field, value="other")
    rejected(run.parent / "start-applied.json")
    rejected(next(cancelled.glob("cancellation-*.applied.json")))
    rejected(capsule)
    rejected(continuation)
    rejected(run, "tasks", value=yaml.safe_load(run.read_bytes())["tasks"] * 2)
    rejected(capsule, "capsule", "immutable", value=False)
    rejected(continuation, "work", "context_id", value="other")
    rejected(selection, "work", "context_id", value="other")
    rejected(task, "session", "id", value="other")
    rejected(task, "context_id", value="foreign")
    rejected(ended, "result", "status", value="done")
    rejected(cancelled / "run.yaml", "status", value="in_progress")
    rejected(cancelled / "run.yaml", "tasks", 0, "status", value="in_progress")
    _check_pinned_history(permit, cancelled)

    # A parsed scope must still agree with the signed contract, including types.
    scope_copy = yaml.safe_load(capsule.read_bytes())
    check = partial(
        frozen_contract,
        project,
        binding.project_id,
        yaml.safe_load(run.read_bytes()),
        yaml.safe_load(task.read_bytes()),
        scope_copy,
        started["context"]["checksum"],
    )
    assert check() is not None
    assert scope_copy["scope"]["ownership"]["writer"] is True
    scope_copy["scope"]["ownership"]["writer"] = 1
    assert scope_copy["scope"] == scope_copy["execution_contract"]["scope"]
    assert check() is None
    assert job.plan() == plan
    receipt = job.apply(plan)
    assert receipt == job.apply(plan)
    for root in (project, permit.backup):
        assert (root / failure.relative_to(project)).read_bytes() == original_failure
    db = _database(_path(permit), binding)
    repo = SqlWorkRepository(db, binding)
    records = [
        (path.name == "run.yaml", yaml.safe_load(path.read_bytes()))
        for path in (run, cancelled / "run.yaml", task, ended)
    ]
    assert (plan.continuations, plan.selections) == (2, 1)
    originals = {
        path.stem: yaml.safe_load(path.read_bytes())
        for path in (flow / "continuations").glob("*.yaml")
    }
    _disconnect_sources(permit)
    for is_run, expected in records:
        key = EntityKey("run" if is_run else "assignment", expected["id"])
        assert repo.imported_record(receipt.proof(key)) == expected
    for name, status in (("next-one", "resumed"), ("next-two", "waiting")):
        key = EntityKey("continuation", name)
        assert repo.history(key).records
        assert repo.imported_record(receipt.proof(key)) == originals[name]
        result = repo.pinned_work(**selected, continuation_id=name)
        assert result.continuation_status == status
        assert result.pin.work.capsule_checksum == started["context"]["checksum"]
        assert len(result.memberships) == 1
    proof = receipt.selection_proof("bound-session")
    assert repo.imported_selection(proof) == yaml.safe_load(saved)
    with db.read() as sql:
        candidates = CanonicalSelectionQueries(
            sql, project_uuid=binding.project_id
        ).current_active()
        assert [(row.assignment_id, row.session_id) for row in candidates.rows] == [
            (started["assignment_id"], "bound-session")
        ]

    # The receipt and continuation can be intact while the selected Work is not.
    _change(permit, "DELETE FROM work_members")
    assert repo.imported_record(proof.record) == originals["next-one"]
    with pytest.raises(MutationError):
        repo.imported_selection(proof)
