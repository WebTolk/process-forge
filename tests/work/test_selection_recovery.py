"""Exercise interrupted publication and recovery of imported session selections."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from processforge_core.database import DatabaseFactory, SqlRow, SqlStatement, SqlValue
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_import import (
    ProjectWorkImport,
    WorkImportPermit,
)
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work.import_records import encode_document
from processforge_core.work.import_store import ImportCheckpoint, _fingerprint
from processforge_core.work.mutation_codec import digest, encode
from processforge_core.work.mutation_model import EntityKey, MutationError
from tests.work.test_catalog_import import (
    _copies,
    _database,
    _disconnect_sources,
    _path,
    _write,
)
from tests.work.test_full_rehearsal import _reopen
from tests.work.test_selection_rehearsal import published_permit
from tests.work.test_work_attempt import _attempt, _host, _records
from tests.work.test_work_repository import ObservedDriver

_SESSION = "explicit-session"
_SELECTED = EntityKey("continuation", "selected-one")
_RECORD = Path(".pf/continuations") / f"{_SELECTED.entity_id}.yaml"
_BINDING_ID = hashlib.sha256(_SESSION.encode()).hexdigest()
_SELECTION = _RECORD.parent / "selections" / f"{_BINDING_ID}.yaml"


@pytest.fixture(scope="module")
def published(tmp_path_factory: pytest.TempPathFactory) -> WorkImportPermit:
    return published_permit(tmp_path_factory.mktemp("published"))


@pytest.fixture
def permit(tmp_path: Path, published: WorkImportPermit) -> WorkImportPermit:
    project = shutil.copytree(published.project, tmp_path / "source")
    return _copies(tmp_path, project, published.binding)


def _assert_frozen(permit: WorkImportPermit, manifest: str) -> None:
    for root in (permit.project, permit.backup):
        assert inventory(root).fingerprint == manifest


@pytest.mark.parametrize("damage", ["marker", "reference", "session"])
def test_selection_requires_completed_publication(
    permit: WorkImportPermit, damage: str
) -> None:
    path = _RECORD if damage == "marker" else _SELECTION
    original = (permit.project / path).read_bytes()
    record = yaml.safe_load(original)
    if damage == "marker":
        # The selection was published, but the owner has yet to retry resume.
        assert record["status"] == "resumed"
        record["status"] = "waiting"
        del record["resumed_at"]
    elif damage == "reference":
        record["continuation_id"] = "missing"
    else:
        # Keep the explicit session's filename while replacing the payload key.
        record["session_id"] = "origin-session"

    paths = (permit.project / path, permit.backup / path)
    for entry in paths:
        _write(entry, **record)
    frozen = inventory(permit.project)
    assert inventory(permit.backup) == frozen
    before = _path(permit).read_bytes()
    job = ProjectWorkImport(lambda: permit)
    with pytest.raises(MaintenanceError):
        job.plan()
    _assert_frozen(permit, frozen.fingerprint)
    assert _path(permit).read_bytes() == before

    # Only the file owner can supply a completed publication and new cold copy.
    for entry in paths:
        entry.write_bytes(original)
    assert job.plan().manifest == inventory(permit.project).fingerprint


def _rehashed_change(permit: WorkImportPermit, target: str) -> SqlStatement:
    """Change one unprojected value while keeping the local checksum valid."""
    if target == "continuation":
        data = yaml.safe_load((permit.project / _RECORD).read_bytes())
        data["resume"]["instruction"] += " (edited)"
        update = (
            "UPDATE work_continuation_records SET body=?,body_hash=? "
            "WHERE continuation_id='selected-one'"
        )
    else:
        data = yaml.safe_load((permit.project / _SELECTION).read_bytes())
        data["selected_at"] = "2001-01-01T00:00:00Z"
        update = "UPDATE work_bindings SET payload=?,hash=?"
    body = encode_document(data)
    checksum = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    return SqlStatement(update, (body, checksum))


@pytest.mark.parametrize("target", ["continuation", "selection"])
def test_rehashed_change_before_seal_rolls_back(
    permit: WorkImportPermit, target: str
) -> None:
    job = ProjectWorkImport(lambda: permit)
    plan = job.plan()
    before = _path(permit).read_bytes()
    change = _rehashed_change(permit, target)
    verify = ImportCheckpoint._verify
    injected = False

    def corrupt(checkpoint: ImportCheckpoint) -> str:
        nonlocal injected
        result = checkpoint.sql.execute(change)
        assert result.affected_rows == 1
        injected = True
        return verify(checkpoint)

    with patch.object(ImportCheckpoint, "_verify", corrupt):
        with pytest.raises(MaintenanceError):
            job.apply(plan)
    assert injected
    assert _path(permit).read_bytes() == before
    assert job.inspect(plan) is None
    receipt = job.apply(plan)
    assert receipt.selection_proof(_SESSION).record == receipt.proof(_SELECTED)


@pytest.mark.parametrize("target", ["continuation", "selection", "sequence"])
def test_damage_denies_recovery_and_saved_selection(
    tmp_path: Path, permit: WorkImportPermit, target: str
) -> None:
    attempt = _attempt(tmp_path, permit)
    job = ProjectWorkImport(attempt.verify)
    plan = job.plan()
    receipt = attempt.start(plan)
    proof = receipt.selection_proof(_SESSION)
    (confirmed,) = _records(attempt.host)
    assert confirmed[-1] == receipt.verification_hash
    change = (
        SqlStatement("UPDATE work_bindings SET changed_seq=changed_seq+1")
        if target == "sequence"
        else _rehashed_change(permit, target)
    )
    with _database(_path(permit), permit.binding).transaction() as sql:
        result = sql.execute(change)
        assert result.affected_rows == 1

    damaged = _path(permit).read_bytes()
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    with patch.object(ProjectWorkImport, "apply", side_effect=AssertionError):
        with pytest.raises(MaintenanceError):
            job.inspect(plan)
        with pytest.raises(MaintenanceError):
            reopened.recover(plan)
    assert _records(reopened.host) == [confirmed]
    _assert_frozen(permit, plan.manifest)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    with pytest.raises(MutationError):
        repo.imported_selection(proof)
    if target == "continuation":
        with pytest.raises(MutationError):
            repo.imported_record(proof.record)
    assert _path(permit).read_bytes() == damaged


@pytest.mark.parametrize("damage", ["duplicate", "moved", "payload", "parents"])
def test_offline_selection_checks_exact_work_link(
    permit: WorkImportPermit, damage: str
) -> None:
    """Matching local parents and a valid receipt cannot replace the original link."""
    import json

    job = ProjectWorkImport(lambda: permit)
    proof = job.apply(job.plan()).selection_proof(_SESSION)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    work = repo.imported_selection(proof)["work"]
    ref = work["assignment_id"]
    with _database(_path(permit), permit.binding).transaction() as sql:
        if damage == "parents":
            for kind, ident in (("run", work["run_id"]), ("assignment", ref)):
                key = (kind, ident)
                stored = sql.fetch_one(
                    SqlStatement(
                        "SELECT payload FROM work_entities WHERE kind=? AND entity_id=?",
                        key,
                    )
                )
                assert stored is not None and isinstance(stored["payload"], str)
                data = json.loads(stored["payload"])
                data["pin"]["process_fingerprint"] = "sha256:" + "d" * 64
                replacement = encode(data)
                result = sql.execute(
                    SqlStatement(
                        "UPDATE work_entities SET payload=?,payload_hash=? "
                        "WHERE kind=? AND entity_id=?",
                        (replacement.body.decode(), digest(replacement), *key),
                    )
                )
                assert result.affected_rows == 1
        else:
            statements = {
                "duplicate": "INSERT INTO work_members SELECT project_id,run_id,run_kind,"
                "ordinal+1,assignment_ref,member_status,member_payload "
                "FROM work_members WHERE assignment_ref=?",
                "moved": "UPDATE work_members SET ordinal=ordinal+1 WHERE assignment_ref=?",
                "payload": "UPDATE work_members SET member_payload=? WHERE assignment_ref=?",
            }
            params: tuple[str, ...] = (ref,)
            if damage == "payload":
                stored = sql.fetch_one(
                    SqlStatement(
                        "SELECT member_payload FROM work_members WHERE assignment_ref=?",
                        params,
                    )
                )
                assert stored is not None and isinstance(stored["member_payload"], str)
                edited = dict(json.loads(stored["member_payload"]), extra="changed")
                params = (encode(edited).body.decode(), ref)
            assert (
                sql.execute(SqlStatement(statements[damage], params)).affected_rows == 1
            )

    # These are readable B3 rows. Only the archived selection requires the exact pair.
    snapshot = repo.pinned_work(
        run_id=work["run_id"],
        assignment_id=ref,
        context_id=work["context_id"],
        continuation_id=_SELECTED.entity_id,
    )
    assert len(snapshot.memberships) == (2 if damage == "duplicate" else 1)
    with pytest.raises(MutationError):
        repo.imported_selection(proof)


def _damage_checkpoint(permit: WorkImportPermit, damage: str) -> None:
    # Simulate external damage to a committed copy, outside the normal SQL writer.
    with closing(sqlite3.connect(_path(permit))) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA ignore_check_constraints=ON")
        if damage == "membership":
            db.execute("UPDATE work_members SET run_kind='assignment'")
        else:
            db.execute(
                "INSERT INTO work_state SELECT 'another-project',2,authority,"
                "readiness,generation,catalog_revision,next_change_seq,active_coverage,"
                "protocol_version,required_features,migration_id,plan_hash FROM work_state"
            )


def _reseal(permit: WorkImportPermit) -> None:
    # The host has no digest yet. Recomputing the local one must not suffice.
    with _database(_path(permit), permit.binding).transaction() as sql:
        result = sql.execute(
            SqlStatement(
                "UPDATE work_migrations SET verification_hash=?", (_fingerprint(sql),)
            )
        )
        assert result.affected_rows == 1


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "membership",
        "checkpoint",
        "selection",
        "projection",
        "ordinal",
        "migration",
    ],
)
def test_lost_commit_response_recovers_selection_once(
    tmp_path: Path, permit: WorkImportPermit, damage: str | None
) -> None:
    selected = yaml.safe_load((permit.project / _RECORD).read_bytes())
    selection = yaml.safe_load((permit.project / _SELECTION).read_bytes())
    attempt = _attempt(tmp_path, permit)
    plan = ProjectWorkImport(attempt.verify).plan()

    # The host already has its own driver. Lose only the project commit reply.
    observed = ObservedDriver()
    observed.native_commit_failure = True
    driver = DatabaseFactory.resolve_driver()
    with (
        patch.object(driver, "_connect", observed._connect),
        patch.object(DatabaseFactory, "resolve_driver", return_value=driver),
        pytest.raises(MaintenanceError, match="work_import_database_unconfirmed"),
    ):
        attempt.start(plan)
    assert not observed.native_commit_failure
    committed = _path(permit).read_bytes()
    reopened = replace(attempt, host=_host(tmp_path / "office"))
    (pending,) = _records(reopened.host)
    assert pending[-1] is None
    if damage in {"selection", "projection", "ordinal", "migration"}:
        # SQLite normally stores an integral REAL as INTEGER. Exercise the
        # detached SQL contract, including the locally recomputed receipt.
        marker, field, reason = {
            "selection": ("binding_id", "revision", "selection"),
            "projection": ("changed_seq", "revision", "projection"),
            "ordinal": ("member_payload", "ordinal", "membership"),
            "migration": ("descriptor_version", "revision", "checkpoint"),
        }[damage]

        def mistyped(columns: tuple[str, ...], values: tuple[SqlValue, ...]) -> SqlRow:
            if marker in columns and field in columns:
                index = columns.index(field)
                value = values[index]
                assert type(value) is int
                values = (*values[:index], float(value), *values[index + 1 :])
            return SqlRow(columns, values)

        with patch("processforge_core.database.sqlite.SqlRow", side_effect=mistyped):
            _reseal(permit)
            damaged = _path(permit).read_bytes()
            with pytest.raises(
                MaintenanceError, match=f"^work_import_{reason}_mismatch$"
            ):
                reopened.recover(plan)
            assert _records(reopened.host) == [pending]
            assert _path(permit).read_bytes() == damaged
        _assert_frozen(permit, plan.manifest)
        return
    if damage is not None:
        _damage_checkpoint(permit, damage)
        _reseal(permit)
        damaged = _path(permit).read_bytes()
        code = f"^work_import_{damage}_mismatch$"
        with pytest.raises(MaintenanceError, match=code):
            ProjectWorkImport(reopened.verify).inspect(plan)
        with (
            patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
            pytest.raises(MaintenanceError, match=code),
        ):
            reopened.recover(plan)
        assert _records(reopened.host) == [pending]
        assert _path(permit).read_bytes() == damaged
        _assert_frozen(permit, plan.manifest)
        return
    with (
        patch.object(ProjectWorkImport, "apply", side_effect=AssertionError),
        patch.object(DatabaseFactory, "resolve_driver", return_value=observed),
    ):
        receipt = reopened.recover(plan)
        assert reopened.recover(plan) == receipt
    assert observed.write_count == 0
    assert _path(permit).read_bytes() == committed
    assert _records(reopened.host) == [(*pending[:-1], receipt.verification_hash)]

    _assert_frozen(permit, plan.manifest)
    _disconnect_sources(permit)
    repo = _reopen(permit)
    proof = receipt.selection_proof(_SESSION)
    assert proof.record == receipt.proof(_SELECTED)
    assert repo.imported_record(proof.record) == selected
    assert repo.imported_selection(proof) == selection
    (event,) = repo.history(_SELECTED).records
    assert proof.sequence == event.seq
    _damage_checkpoint(permit, "checkpoint")
    with pytest.raises(MutationError):
        repo.imported_selection(proof)
