"""Exact Inspector observations independent of clocks, files and process probes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from processforge_core.executions.model import ExecutionRecord
from processforge_core.runtime.inspector_observations import (
    AttemptEvidence,
    AttemptObservation,
    AttemptVersion,
    RetryFailure,
    observe_attempt,
)
from tests.executions.test_repository import (
    PROCESS,
    TOKEN,
    historical,
    make_harness,
    receipt,
)


def _observe(
    record: ExecutionRecord,
    evidence: AttemptEvidence | None,
    *,
    now: int = 10,
    failure: RetryFailure | None = None,
    dependencies: str = "inputs",
    explicit: bool = False,
    access: bool = True,
) -> AttemptObservation:
    return observe_attempt(
        record.key,
        record,
        access_current=access,
        dependencies=dependencies,
        now=now,
        evidence=evidence,
        failure=failure,
        explicit=explicit,
    )


def test_physical_exit_needs_tree_absence(tmp_path: Path) -> None:
    """Follow real execution phases without treating exit as collection."""
    h = make_harness(tmp_path)
    started = h.start()
    assert _observe(started, None).phase == "starting"
    running = h.repo.apply_observation(
        receipt(started, "process"), expected_revision=started.revision, generation=1
    )
    assert _observe(running, None).phase == "running"
    exited = h.repo.apply_observation(
        receipt(running, "exit", exit_code=0),
        expected_revision=running.revision,
        generation=1,
    )
    unresolved = _observe(exited, None)
    assert unresolved.phase == "unresolved" and unresolved.outcome is None
    assert unresolved.history_seq is None and unresolved.check == "unknown"
    absent = h.repo.apply_observation(
        receipt(exited, "absence", tree_absent=True),
        expected_revision=exited.revision,
        generation=1,
    )
    proof = AttemptEvidence(AttemptVersion.of(absent, "inputs"), False, False)
    result = _observe(absent, proof)
    assert result.outcome == "completed" and result.history_seq == 1
    assert result.collection == result.check == "pending"
    assert result.acceptance == "unknown"


def test_recovery_and_acceptance_require_their_own_evidence() -> None:
    """A verified capture supersedes an old refusal without granting approval."""
    record = replace(historical("task"), collection="refused")
    version = AttemptVersion.of(record, "inputs")
    assert _observe(record, None).check == "unknown"
    held = AttemptEvidence(version, False, True)
    assert _observe(record, held).check == "recovery_required"
    evidence = replace(held, captured=True, acceptance="pending")
    view = _observe(record, evidence)
    assert view.collection == "refused" and view.check == "verified"
    assert view.acceptance == "pending"
    agreed = replace(evidence, acceptance="accepted")
    assert _observe(record, agreed).acceptance == "accepted"
    assert _observe(record, replace(agreed, captured=None)).acceptance == "unknown"


@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        ({"acceptance": "collected"}, "invalid acceptance"),
        ({"captured": 1}, "invalid collection evidence"),
    ],
)
def test_invalid_owner_evidence(invalid: dict[str, Any], error: str) -> None:
    """Reject malformed input before a report can be treated as accepted."""
    version = AttemptVersion.of(historical("task"), "inputs")
    evidence = AttemptEvidence(version, True, False)
    with pytest.raises(ValueError, match=error):
        replace(evidence, **invalid)


def test_partial_capture_invalidates_previous_refusal(tmp_path: Path) -> None:
    """A new receipt can invalidate recovery before SQL records collection."""
    h = make_harness(tmp_path)
    done = h.finish(h.start())
    refused = h.repo.record_collection(
        done.key,
        "refused",
        done.payload_json,
        expected_revision=done.revision,
        generation=1,
    )
    version = AttemptVersion.of(refused, "inputs")
    failure = RetryFailure.record(
        version,
        reason="prepared_input_changed",
        evidence_ref="fact",
        now=1,
        retry_at=20,
    )
    held = _observe(refused, AttemptEvidence(version, False, True), failure=failure)
    assert (held.check, held.recheck) == ("recovery_required", "deferred")

    partial = AttemptVersion.of(refused, "new-receipt")
    for recovery, expected in ((False, "pending"), (None, "unknown")):
        result = _observe(
            refused,
            AttemptEvidence(partial, False, recovery),
            dependencies=partial.dependencies,
            failure=failure,
        )
        assert result.collection == "refused" and result.acceptance == "unknown"
        assert (result.check, result.recheck) == (expected, "due")
    assert failure.count == 1 and h.repo.load(refused.key) == refused


def test_manual_collection_does_not_invent_history(tmp_path: Path) -> None:
    """Distinguish prepared, manually collected and historical unknown exits."""
    h = make_harness(tmp_path)
    prepared = h.prepare()
    proof = AttemptEvidence(AttemptVersion.of(prepared, "inputs"), False, False)
    assert _observe(prepared, proof).check == "not_due"
    manual = replace(prepared, collection="collected", revision=2)
    result = _observe(
        manual, AttemptEvidence(AttemptVersion.of(manual, "inputs"), True, False)
    )
    assert result.check == "verified" and result.phase == "prepared"
    assert result.outcome is result.history_seq is None
    unknown = replace(historical("other"), outcome="unknown_exit")
    view = _observe(
        unknown, AttemptEvidence(AttemptVersion.of(unknown, "inputs"), False, False)
    )
    assert view.phase == "absent" and view.outcome == "unknown_exit"
    assert view.check == "unknown" and view.acceptance == "unknown"


def test_attempt_version_rejects_late_evidence() -> None:
    """Reject a stale version, including a reused PID under a new owner."""
    old = replace(historical("task"), launch_token=TOKEN, process=PROCESS)
    version = AttemptVersion.of(old, "inputs")
    proof = AttemptEvidence(version, True, False, "accepted")
    failure = RetryFailure.record(
        version, reason="source_changed", evidence_ref="fact-1", now=1, retry_at=20
    )
    assert TOKEN not in repr(proof) and PROCESS.birth_id not in repr(failure)
    for record in (
        replace(old, key=replace(old.key, attempt=2)),
        replace(old, process=replace(PROCESS, birth_id="next")),
        replace(old, generation=2),
        replace(old, revision=2),
        replace(old, launch_token="c" * 32),
    ):
        result = _observe(record, proof, failure=failure)
        assert result.acceptance == result.check == "unknown"
        assert result.recheck == "due"
    for missing in (None, historical("different")):
        result = observe_attempt(
            old.key,
            missing,
            access_current=True,
            dependencies="inputs",
            now=1,
            evidence=proof,
        )
        assert result == AttemptObservation()


def test_retry_changes_only_on_a_real_check() -> None:
    """Keep the original failure time and react to access and input changes."""
    record = replace(historical("task"), collection="failed")
    version = AttemptVersion.of(record, "inputs")
    proof = AttemptEvidence(version, False, True)
    first = RetryFailure.record(
        version, reason="source_changed", evidence_ref="fact-1", now=10, retry_at=20
    )
    assert _observe(record, proof, failure=first, now=19).recheck == "deferred"
    assert first.count == 1 and first.first_at == first.last_at == 10
    assert _observe(record, proof, failure=first, now=20).recheck == "due"
    assert _observe(record, proof, failure=first, explicit=True).recheck == "due"
    changed = _observe(record, proof, failure=first, dependencies="changed")
    assert changed.recheck == "due" and changed.check == "unknown"
    assert _observe(record, proof, failure=first, access=False) == AttemptObservation()
    again = RetryFailure.record(
        version,
        reason=first.reason,
        evidence_ref="fact-2",
        now=20,
        retry_at=40,
        previous=first,
    )
    assert (again.first_at, again.last_at, again.count) == (10, 20, 2)
    assert again.evidence_ref == "fact-2"
    different = RetryFailure.record(
        version,
        reason="result_missing",
        evidence_ref="fact-3",
        now=21,
        retry_at=41,
        previous=again,
    )
    assert (different.first_at, different.last_at, different.count) == (21, 21, 1)
    success = _observe(record, replace(proof, captured=True), failure=again, now=21)
    assert success.recheck == "resolved" and success.acceptance == "unknown"
    with pytest.raises(ValueError, match="invalid failure evidence"):
        replace(first, reason="raw failure details")
