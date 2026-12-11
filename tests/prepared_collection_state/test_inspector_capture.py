"""Automatic Inspector reuse of verified capture only."""

from __future__ import annotations

import os
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from processforge_core.common import file_change_time as change_clock
from processforge_core.prepared import collection, inspector_capture

from .test_capture_reader import captured as captured
from .test_capture_reader import guarded_history
from .test_verifier import accepted as accepted
from .test_verifier import rewrite_prepared


@pytest.fixture
def verifications(captured, monkeypatch):
    """Record verification reads made by the captured-attempt memo."""
    calls = []
    verify = collection.CapturedAttemptReader._read

    def track(project, selection, **kwargs):
        calls.append(selection.reference.attempt)
        return verify(project, selection, **kwargs)

    monkeypatch.setattr(collection.CapturedAttemptReader, "_read", staticmethod(track))
    return calls


def observe(memo, fixture):
    """Read the fixture's selected run through the inspector memo."""
    return memo.read(
        fixture["project"], fixture["task"], fixture["state"], run_id="run"
    )


def test_same_history_reuses_verification_only_in_that_instance(
    captured, monkeypatch, verifications
):
    """Reuse verified history within the memo that performed the read."""
    memo = inspector_capture.InspectorCaptureMemo()
    with guarded_history(captured, monkeypatch):
        first = observe(memo, captured)
        assert first is not None
        captured["task"]["stage"] = "stage-b"
        assert observe(memo, captured) == first
        assert observe(memo, captured) == first
        assert verifications == [1]
        assert observe(inspector_capture.InspectorCaptureMemo(), captured) == first
    assert verifications == [1, 1]


@pytest.mark.parametrize(
    "proof", ["receipt_path", "completion_path", "path", "capsule_path"]
)
def test_same_size_corruption_with_restored_mtime_is_seen(captured, proof):
    """Detect changed bytes even when size and modification time match."""
    memo = inspector_capture.InspectorCaptureMemo()
    assert observe(memo, captured) is not None

    path = captured[proof]
    original = path.read_bytes()
    previous = path.stat()
    path.write_bytes(b"!" + original[1:])
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert path.stat().st_mtime_ns == previous.st_mtime_ns
    assert observe(memo, captured) is None
    assert observe(inspector_capture.InspectorCaptureMemo(), captured) is None

    path.write_bytes(original)
    assert observe(memo, captured) is not None


def test_windows_unchanged_token_requires_fresh_receipt(captured, monkeypatch):
    """Reread the receipt when the Windows change token is unchanged."""
    monkeypatch.setattr(change_clock, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        inspector_capture, "file_change_time", lambda *_: 133_444_736_000_123_456
    )
    memo = inspector_capture.InspectorCaptureMemo()
    receipt = captured["receipt_path"]
    original = receipt.read_bytes()
    with guarded_history(captured, monkeypatch):
        first = observe(memo, captured)
        assert first is not None
        before = receipt.stat()
        receipt.write_bytes(b"!" + original[1:])
        os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = receipt.stat()
        assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        )

        fresh = collection.CapturedAttemptReader(captured["project"]).read(
            captured["task"], captured["state"], run_id="run"
        )
        assert fresh is None
        assert observe(memo, captured) == fresh

        receipt.write_bytes(original)
        assert observe(memo, captured) == first


def test_identical_replacement_requires_verification(captured, verifications):
    """Verify an identical file again when its identity has changed."""
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    proof = captured["receipt_path"]
    previous = proof.stat()
    replacement = proof.with_name("replacement.json")
    replacement.write_bytes(proof.read_bytes())
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(proof)
    assert proof.stat().st_ino != previous.st_ino
    assert observe(memo, captured) == first
    assert observe(memo, captured) == first
    assert verifications == [1, 1]


@pytest.mark.parametrize("first_age_ms", [1, 100])
def test_unsettled_timestamp_requires_current_proof_bytes(
    captured, monkeypatch, first_age_ms
):
    """Read current proof bytes while the file timestamp is unsettled."""
    stamp = 1_700_000_000_012_345_678
    observed = stamp + first_age_ms * 1_000_000
    monkeypatch.setattr(change_clock, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(inspector_capture, "file_change_time", lambda *_: stamp)
    monkeypatch.setattr(inspector_capture.time, "time_ns", lambda: observed)
    memo = inspector_capture.InspectorCaptureMemo()
    assert observe(memo, captured) is not None
    observed = stamp + 10_000_000
    receipt = captured["receipt_path"]
    before = receipt.stat()
    original = receipt.read_bytes()
    receipt.write_bytes(b"!" + original[1:])
    os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert observe(memo, captured) is None


def test_redirected_attempt_directory_cannot_reuse_proof(captured):
    """Refuse to reuse proof for an attempt directory redirected elsewhere."""
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    directory = captured["path"].parent
    moved = directory.rename(directory.with_name("moved"))
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(directory), str(moved)],
            check=True,
            capture_output=True,
            cwd=directory.parent,
        )
    else:
        directory.symlink_to(moved, target_is_directory=True)
    try:
        assert observe(memo, captured) is None
    finally:
        if os.name == "nt":
            directory.rmdir()
        else:
            directory.unlink()
        moved.rename(directory)
    assert observe(memo, captured) == first


def test_incomplete_and_missing_proof_is_reconciled_again(captured, verifications):
    """Retry reconciliation when proof was incomplete or missing."""
    memo = inspector_capture.InspectorCaptureMemo()
    completion = captured["completion_path"]
    original = completion.read_bytes()
    completion.unlink()
    assert observe(memo, captured) is None
    assert observe(memo, captured) is None
    completion.write_bytes(original)
    assert observe(memo, captured) is not None
    completion.unlink()
    assert observe(memo, captured) is None
    completion.write_bytes(original)
    assert observe(memo, captured) is not None
    assert verifications == [1, 1, 1, 1]


def test_inaccessible_proof_is_never_reused(captured, monkeypatch, verifications):
    """Refuse to reuse memoized proof when access is lost."""
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    open_path = Path.open

    def deny_proof(path, *args, **kwargs):
        if path == captured["capsule_path"]:
            raise PermissionError("fixture denied")
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", deny_proof)
        assert observe(memo, captured) is None
        assert observe(inspector_capture.InspectorCaptureMemo(), captured) is None
    assert observe(memo, captured) == first
    assert verifications == [1, 1, 1]


def test_proof_that_changes_during_verification_does_not_seed_memo(
    captured, monkeypatch, verifications
):
    """Avoid caching proof that changes while it is being verified."""
    memo = inspector_capture.InspectorCaptureMemo()
    receipt = captured["receipt_path"]
    original = receipt.read_bytes()
    validate_outputs = collection._collection_outputs

    def change_receipt(*args):
        validate_outputs(*args)
        receipt.write_bytes(b"!" + original[1:])

    with monkeypatch.context() as patch:
        patch.setattr(collection, "_collection_outputs", change_receipt)
        assert observe(memo, captured) is None
    receipt.write_bytes(original)
    assert observe(memo, captured) is not None
    assert verifications == [1, 1]


def test_new_attempt_with_its_own_proof_is_observed(captured, verifications):
    """Observe a new attempt using its own capture evidence."""
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None and first.attempt == 1

    newer = deepcopy(captured)
    newer["state"]["attempt"] = 2
    assert observe(memo, newer) is None
    directory = captured["path"].parent.with_name("2")
    directory.mkdir()
    for key in ("path", "receipt_path", "completion_path"):
        newer[key] = directory / captured[key].name
    newer["state"]["prepared_input"]["path"] = (
        newer["path"].relative_to(newer["project"]).as_posix()
    )
    newer["document"]["identity"]["attempt"] = 2
    newer["receipt"]["identity"]["attempt"] = 2
    rewrite_prepared(newer)

    second = observe(memo, newer)
    assert second is not None and second.attempt == 2
    assert second.receipt_id != first.receipt_id
    assert observe(memo, newer) == second
    assert verifications == [1, 2]


def test_current_selection_and_project_identity_are_required(captured, tmp_path):
    """Scope memoized proof to the current selection and project."""
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    project, task, state = (captured[key] for key in ("project", "task", "state"))
    assert memo.read(project, task, state, run_id="another") is None
    assert memo.read(project, dict(task, id="another"), state, run_id="run") is None
    for changes in (
        {"status": "running"},
        {"attempt": True},
        {"task_id": "another"},
        {"capsule_path": "other.yaml"},
        {"prepared_input": dict(state["prepared_input"], extra=True)},
    ):
        assert memo.read(project, task, {**state, **changes}, run_id="run") is None
    incorrect = dict(task["process_execution"], assignment_capsule_checksum="wrong")
    assert (
        memo.read(project, dict(task, process_execution=incorrect), state, run_id="run")
        is None
    )

    other = tmp_path / "other"
    shutil.copytree(project, other)
    assert memo.read(other, task, state, run_id="run") is None
    manifest = project / ".pf/process-forge.yaml"
    manifest.write_text("project:\n  id: other\n", encoding="utf-8")
    assert observe(memo, captured) is None


def test_prepared_context_must_match_verified_capsule(captured):
    """Require prepared context to agree with the verified capsule."""
    memo = inspector_capture.InspectorCaptureMemo()
    assert observe(memo, captured) is not None
    captured["document"]["identity"]["context_id"] = "different-context"
    captured["document"]["input"]["identity"]["context_id"] = "different-context"
    captured["receipt"]["identity"]["context_id"] = "different-context"
    rewrite_prepared(captured)
    assert observe(memo, captured) is None


def test_historical_v1_without_assignment_pin_remains_observable(
    captured, verifications
):
    """Read historical version 1 capture without an assignment pin."""
    del captured["task"]["process_execution"]
    captured["state"]["attempt"] = "1"
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    assert observe(memo, captured) == first
    assert verifications == [1]


def test_proof_exceeding_memo_budget_is_still_verified(
    captured, monkeypatch, verifications
):
    """Verify proof that exceeds the memo budget without caching it."""
    monkeypatch.setattr(inspector_capture, "_MAX_CACHED_BYTES", 1)
    memo = inspector_capture.InspectorCaptureMemo()
    first = observe(memo, captured)
    assert first is not None
    assert observe(memo, captured) == first
    assert verifications == [1, 1]
