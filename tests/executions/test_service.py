"""ExecutionService policy over the existing SQLite attempt and receipt tables."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest

from processforge_core.database import DatabaseError, SqlStatement
from processforge_core.executions.model import ExecutionError, ExecutionKey
from processforge_core.executions.projection import canonical_json
from processforge_core.executions.service import ExecutionService
from processforge_core.executions.sqlite_repository import SQLiteExecutionRepository

from .test_repository import (
    PROCESS,
    TOKEN,
    Harness,
    cutover,
    historical,
    import_batch,
    make_harness,
    payload,
    receipt,
)
from .test_repository import harness as harness
from .test_repository import isolated_path as isolated_path


def test_duplicate_checks_birth_even_with_same_admission(harness: Harness) -> None:
    """Isolate process ownership from the upstream receipt checksum check."""
    service = ExecutionService(harness.repo)
    proof = receipt(harness.start(), "process", 5)
    running = service.observe(proof, expected_revision=2, generation=1)
    other = replace(proof, process=replace(PROCESS, birth_id="reused"))
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        service.observe(other, expected_revision=2, generation=1)
    assert harness.repo.load(proof.key) == running


@pytest.mark.parametrize(
    ("revision", "generation", "code"),
    [(True, 1, "stale_revision"), (2, True, "stale_generation")],
)
def test_duplicate_checks_counter_types(
    harness: Harness, revision: int, generation: int, code: str
) -> None:
    """A previously admitted checksum must not make a boolean a counter."""
    service = ExecutionService(harness.repo)
    proof = receipt(harness.start(), "process")
    saved = service.observe(proof, expected_revision=2, generation=1)
    with pytest.raises(ExecutionError, match=code):
        service.observe(proof, expected_revision=revision, generation=generation)
    assert harness.repo.load(proof.key) == saved


@pytest.mark.parametrize("sequence", [4, 5])
def test_old_observation_keeps_later_stop(harness: Harness, sequence: int) -> None:
    """A lower sequence or identical receipt remains a no-op after another CAS."""
    service = ExecutionService(harness.repo)
    proof = receipt(harness.start(), "heartbeat", 5)
    running = service.observe(proof, expected_revision=2, generation=1)
    stopped = harness.repo.request_stop(
        proof.key, launch_token=TOKEN, expected_revision=running.revision, generation=1
    )
    checksum = proof.checksum if sequence == 5 else "sha256:" + "c" * 64
    old = replace(proof, sequence=sequence, checksum=checksum)
    assert service.observe(old, expected_revision=2, generation=1) == stopped
    assert harness.repo.load(proof.key) == stopped


def test_conflicting_checksum_keeps_repository_error(harness: Harness) -> None:
    """A different checksum at the same sequence is not an identity shortcut."""
    service = ExecutionService(harness.repo)
    proof = receipt(harness.start(), "process")
    saved = service.observe(proof, expected_revision=2, generation=1)
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.observe(
            replace(proof, checksum="sha256:" + "d" * 64),
            expected_revision=2,
            generation=1,
        )
    assert harness.repo.load(proof.key) == saved


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("driver_id", "other"),
        ("exit_code", 1),
        ("exit_code", False),
        ("pid", 456),
        ("status", "failed"),
        ("attempt", True),
        ("expected_report_path", "other.md"),
        ("stdout_path", "other.log"),
        ("failure_reason", "invented"),
    ],
)
def test_first_collection_checks_original_payload(
    harness: Harness, field: str, value: object
) -> None:
    """Reject each substitution independently, before projection can mask it."""
    done = harness.finish(harness.start())
    changed = json.loads(done.payload_json)
    changed[field] = value
    foreign = replace(done, payload_json=canonical_json(changed))
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        ExecutionService(harness.repo).record_collection(foreign, "collected")
    assert harness.repo.load(done.key) == done


def test_collection_retains_typed_extensions(harness: Harness) -> None:
    """Python equality alone conflates a nested integer and a boolean."""
    data = json.loads(payload())
    data["old_extension"] = {"items": [1]}
    ready = harness.repo.allocate_attempt(
        "run", "task", canonical_json(data), generation=1
    )
    start = harness.repo.reserve_start(
        ready.key, expected_revision=ready.revision, generation=1, launch_token=TOKEN
    )
    done = harness.finish(start)
    changed = json.loads(done.payload_json)
    changed["old_extension"]["items"] = [True]
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        ExecutionService(harness.repo).record_collection(
            replace(done, payload_json=canonical_json(changed)), "collected"
        )
    assert harness.repo.load(done.key) == done


@pytest.mark.parametrize(
    "changes",
    [
        {"key": ExecutionKey("project", "run", "task", 2)},
        {"launch_token": "d" * 32},
        {"process": replace(PROCESS, birth_id="other")},
        {"history_seq": 2},
    ],
)
def test_collection_belongs_to_one_attempt(
    harness: Harness, changes: dict[str, Any]
) -> None:
    """A valid payload cannot substitute for the stored attempt identity."""
    done = harness.finish(harness.start())
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        ExecutionService(harness.repo).record_collection(
            replace(done, **changes), "collected"
        )
    assert harness.repo.load(done.key) == done


@pytest.mark.parametrize("exit_code", [None, 7])
def test_absence_without_success_cannot_collect(
    harness: Harness, exit_code: int | None
) -> None:
    """The normal CLI path only collects completed workers."""
    service = ExecutionService(harness.repo)
    proof = receipt(harness.start(), "exit", exit_code=exit_code, tree_absent=True)
    done = service.observe(proof, expected_revision=2, generation=1)
    with pytest.raises(ExecutionError, match="execution_activity_unknown"):
        service.record_collection(done, "collected")
    assert harness.repo.load(proof.key) == done


@pytest.mark.parametrize("result", ["collected", "failed"])
def test_recover_refusal_on_exact_old_attempt(
    harness: Harness, result: Literal["collected", "failed"]
) -> None:
    """Keep the original reason on success and the actual failure on failure."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    reason = "required_source_changed"
    refused = service.record_collection(done, "refused", failure_reason=reason)
    head = harness.prepare(attempt=2)
    error = "missing outputs: report.md" if result == "failed" else None
    saved = service.record_collection(refused, result, failure_reason=error)
    assert saved.history_seq == done.history_seq and saved.outcome == "completed"
    assert saved.collection == result and saved.revision == done.revision + 2
    assert service.payload(saved)["failure_reason"] == (error or reason)
    assert harness.repo.load_latest("run", "task") == head


@pytest.mark.parametrize("result", ["collected", "refused", "failed"])
def test_exact_replay_does_not_write(
    harness: Harness, result: Literal["collected", "refused", "failed"]
) -> None:
    """Check fresh and original callers, including the failed status projection."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    reason = None if result == "collected" else "original failure"
    saved = service.record_collection(done, result, failure_reason=reason)
    assert saved.revision == done.revision + 1
    snapshot = harness.repo.current()
    assert service.record_collection(done, result, failure_reason=reason) == saved
    assert service.record_collection(saved, result, failure_reason=reason) == saved
    assert harness.repo.load(done.key) == saved and harness.repo.current() == snapshot


@pytest.mark.parametrize(
    ("prior", "result"),
    [
        ("collected", "refused"),
        ("collected", "failed"),
        ("failed", "refused"),
        ("failed", "collected"),
    ],
)
def test_cannot_replace_terminal_collection(
    harness: Harness,
    prior: Literal["collected", "failed"],
    result: Literal["collected", "refused", "failed"],
) -> None:
    """Only a refusal keeps a completed worker eligible for a new result."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    saved = service.record_collection(done, prior)
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.record_collection(saved, result)
    assert harness.repo.load(saved.key) == saved


def test_refusal_replay_cannot_replace_reason(harness: Harness) -> None:
    """Keep the original refusal until an actual recovery transition."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    saved = service.record_collection(done, "refused", failure_reason="original")
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.record_collection(saved, "refused", failure_reason="other")
    assert harness.repo.load(done.key) == saved


def test_replay_does_not_hide_changed_status(harness: Harness) -> None:
    """Compare the original snapshot even when the outcome projects completed."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    saved = service.record_collection(done, "collected")
    changed = dict(json.loads(done.payload_json), status="failed")
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        service.record_collection(
            replace(done, payload_json=canonical_json(changed)), "collected"
        )
    assert harness.repo.load(done.key) == saved


def test_collection_replay_checks_store_generation(harness: Harness) -> None:
    """An old row cannot authorize a replay under a different generation."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    saved = service.record_collection(done, "collected")
    with harness.database.transaction() as session:
        session.execute(SqlStatement("UPDATE execution_state SET generation=2"))
    with pytest.raises(ExecutionError, match="stale_generation"):
        service.record_collection(done, "collected")
    assert harness.repo.load(done.key) == saved


@pytest.mark.parametrize("reason", ["missing outputs", "different reason"])
def test_lost_cas_checks_committed_payload(harness: Harness, reason: str) -> None:
    """Commit through a second client between the exact read and real CAS."""
    done = harness.finish(harness.start())
    service = ExecutionService(harness.repo)
    other = ExecutionService(SQLiteExecutionRepository(harness.database, "project"))
    write = harness.repo.record_collection

    def race(*args, **kwargs):
        other.record_collection(done, "failed", failure_reason=reason)
        return write(*args, **kwargs)

    with patch.object(harness.repo, "record_collection", side_effect=race) as attempt:
        if reason == "missing outputs":
            saved = service.record_collection(done, "failed", failure_reason=reason)
            assert saved == harness.repo.load(done.key)
        else:
            with pytest.raises(ExecutionError, match="receipt_conflict"):
                service.record_collection(
                    done, "failed", failure_reason="missing outputs"
                )
    attempt.assert_called_once()
    winner = harness.repo.load(done.key)
    assert winner is not None and winner.revision == done.revision + 1
    assert service.payload(winner)["failure_reason"] == reason


def test_lost_reply_is_not_retried(harness: Harness) -> None:
    """Surface an ambiguous write and confirm it only on an explicit replay."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    write = harness.repo.record_collection

    def lost_reply(*args, **kwargs):
        write(*args, **kwargs)
        raise DatabaseError("database_io_failed")

    with patch.object(
        harness.repo, "record_collection", side_effect=lost_reply
    ) as attempt:
        with pytest.raises(DatabaseError, match="database_io_failed"):
            service.record_collection(done, "collected")
    attempt.assert_called_once()
    saved = service.record_collection(done, "collected")
    assert saved.revision == done.revision + 1 and saved == harness.repo.load(done.key)


@pytest.mark.parametrize("lost_reply", [True, False], ids=["lost-reply", "lost-cas"])
def test_imported_collection_replay(isolated_path: Path, lost_reply: bool) -> None:
    """Confirm the same result from the imported and committed snapshots."""
    h = make_harness(isolated_path, importing=True)
    record = historical("task", attempt=7)
    data = json.loads(record.payload_json)
    data.update(exit_code=0, failure_reason="execution activity unknown")
    data["old_extension"]["items"] = [1]
    imported = replace(record, payload_json=canonical_json(data))
    import_batch(h, (imported,))
    cutover(h)
    original = h.repo.load(record.key)
    assert original is not None and original == imported
    expected = replace(
        original,
        revision=2,
        collection="collected",
        payload_json=canonical_json(dict(data, failure_reason=None)),
    )
    service = ExecutionService(h.repo)
    write = h.repo.record_collection

    def interleave(*args, **kwargs):
        if lost_reply:
            write(*args, **kwargs)
            raise DatabaseError("database_io_failed")
        other = ExecutionService(SQLiteExecutionRepository(h.database, "project"))
        other.record_collection(original, "collected")
        return write(*args, **kwargs)

    with patch.object(h.repo, "record_collection", side_effect=interleave) as attempt:
        if lost_reply:
            with pytest.raises(DatabaseError, match="database_io_failed"):
                service.record_collection(original, "collected")
        else:
            assert service.record_collection(original, "collected") == expected
        fresh = h.repo.load(record.key)
        assert fresh is not None and fresh == expected
        for snapshot in (original, fresh, original):
            assert service.record_collection(snapshot, "collected") == expected

        changed = canonical_json(dict(data, status="failed"))
        for forged in (
            replace(original, launch_token=TOKEN),
            replace(original, payload_json=changed),
        ):
            with pytest.raises(ExecutionError, match="execution_identity_conflict"):
                service.record_collection(forged, "collected")
        data["old_extension"]["items"] = [True]
        with pytest.raises(ExecutionError, match="receipt_conflict"):
            service.record_collection(
                replace(original, payload_json=canonical_json(data)), "collected"
            )
    attempt.assert_called_once()
    assert h.repo.load(record.key) == expected


def test_imported_completion_requires_exact_snapshot(isolated_path: Path) -> None:
    """Keep the original reason, typed extensions and attempt identity on replay."""
    h = make_harness(isolated_path, importing=True)
    record = historical("task")
    data = json.loads(record.payload_json)
    data.update(exit_code=0, failure_reason="execution activity unknown")
    data["old_extension"]["items"] = [1]
    saved = replace(record, collection="collected", payload_json=canonical_json(data))
    import_batch(h, (saved,))
    cutover(h)
    service = ExecutionService(h.repo)
    h.driver.trace.clear()
    assert service.record_collection(saved, "collected") == saved
    reads = [sql for sql in h.driver.trace if "execution_attempts" in sql]
    assert len(reads) == 1 and "AND attempt=?" in reads[0]
    assert not any("execution_heads" in sql for sql in h.driver.trace)

    for change in (
        {"status": "failed"},
        {"failure_reason": None},
        {"failure_reason": "different"},
        {"exit_code": False},
        {"old_extension": dict(data["old_extension"], items=[True])},
    ):
        changed = replace(saved, payload_json=canonical_json(data | change))
        with pytest.raises(ExecutionError, match="execution_identity_conflict"):
            service.record_collection(changed, "collected")
    for other in (
        replace(saved, collection="pending"),
        replace(saved, collection="refused"),
        replace(saved, collection="failed"),
        replace(saved, outcome="failed"),
        replace(saved, history_seq=2),
        replace(saved, payload_json=saved.payload_json + " "),
    ):
        with pytest.raises(ExecutionError, match="execution_identity_conflict"):
            service.record_collection(other, "collected")
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.record_collection(saved, "collected", failure_reason="new")
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.record_collection(saved, "failed")
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        service.record_collection(saved, "refused")
    with pytest.raises(ExecutionError, match="stale_revision"):
        service.record_collection(replace(saved, revision=2), "collected")
    with pytest.raises(ExecutionError, match="stale_generation"):
        service.record_collection(replace(saved, generation=2), "collected")
    unavailable = replace(h.repo.readiness(), ready=False)
    with (
        patch.object(h.repo, "readiness", return_value=unavailable),
        pytest.raises(ExecutionError, match="execution_storage_not_ready"),
    ):
        service.record_collection(saved, "collected")
    assert all(sql.startswith("SELECT ") for sql in h.driver.trace)
    assert h.repo.load(saved.key) == saved

    with h.database.transaction() as session:
        session.execute(SqlStatement("UPDATE execution_state SET generation=2"))
    with pytest.raises(ExecutionError, match="stale_generation"):
        service.record_collection(saved, "collected")


def test_imported_replay_checks_stored_status(isolated_path: Path) -> None:
    """Even matching V1 bytes must describe the recorded worker outcome."""
    h = make_harness(isolated_path, importing=True)
    record = historical("task")
    data = dict(json.loads(record.payload_json), status="failed")
    invalid = replace(record, collection="collected", payload_json=canonical_json(data))
    import_batch(h, (invalid,))
    cutover(h)
    with pytest.raises(ExecutionError, match="receipt_conflict"):
        ExecutionService(h.repo).record_collection(invalid, "collected")
    assert h.repo.load(invalid.key) == invalid


def test_native_replay_rejects_injected_unknown_reason(harness: Harness) -> None:
    """A completed native snapshot has already passed through projection."""
    service = ExecutionService(harness.repo)
    done = harness.finish(harness.start())
    saved = service.record_collection(done, "collected")
    data = json.loads(done.payload_json)
    data["failure_reason"] = "execution activity unknown"
    with pytest.raises(ExecutionError, match="execution_identity_conflict"):
        service.record_collection(
            replace(done, payload_json=canonical_json(data)), "collected"
        )
    assert harness.repo.load(done.key) == saved
