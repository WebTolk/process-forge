"""Pure lifecycle policy over exact attempt facts; no process or filesystem I/O."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Literal

from .model import ExecutionError, ExecutionObservation, ExecutionRecord
from .ports import ExecutionRepository
from .projection import canonical_json, compatibility_payload, with_projection


def apply_evidence(
    record: ExecutionRecord, observation: ExecutionObservation
) -> ExecutionRecord:
    """Interpret already authenticated evidence, preserving uncertain ownership.

    Receipt/path/checksum authentication and proof of owned-tree absence precede
    this call. An exit alone does not establish physical inactivity. No elapsed
    time, heartbeat age or signal result retires an execution.
    """
    if observation.key != record.key or observation.launch_token != record.launch_token:
        raise ExecutionError("execution_identity_conflict")
    if record.phase == "prepared":
        raise ExecutionError("execution_activity_unknown")
    if record.process is not None and observation.process != record.process:
        raise ExecutionError("execution_identity_conflict")
    payload = compatibility_payload(record.payload_json, record.key)
    process = record.process or observation.process
    phase = record.phase
    outcome = record.outcome
    kind = observation.receipt_kind
    if kind == "spawn_failed":
        if (
            record.process is not None
            or record.phase != "starting"
            or not observation.tree_absent
        ):
            raise ExecutionError("execution_activity_unknown")
        phase, outcome = "absent", "failed"
        payload.update(
            finished_at=observation.observed_at, failure_reason="spawn failed"
        )
    elif kind in {"process", "heartbeat"}:
        if process is None:
            raise ExecutionError("execution_activity_unknown")
        if record.phase == "absent" and record.process is None:
            raise ExecutionError("execution_identity_conflict")
        if record.phase != "absent":
            phase = (
                "stopping"
                if record.phase == "stopping" or payload["status"] == "cancelled"
                else "running"
            )
            payload["pid"] = process.pid
            if payload["started_at"] is None:
                payload["started_at"] = observation.observed_at
        if kind == "heartbeat":
            previous = payload["last_heartbeat_at"]
            if previous is None or datetime.fromisoformat(
                str(previous).replace("Z", "+00:00")
            ) < datetime.fromisoformat(observation.observed_at.replace("Z", "+00:00")):
                payload["last_heartbeat_at"] = observation.observed_at
    elif kind in {"exit", "absence"}:
        if process is None:
            raise ExecutionError("execution_activity_unknown")
        if kind == "exit" and observation.exit_code is not None:
            previous_code = payload["exit_code"]
            if previous_code is not None and previous_code != observation.exit_code:
                raise ExecutionError("receipt_conflict")
            payload["exit_code"] = observation.exit_code
        if observation.tree_absent:
            phase = "absent"
            if outcome is None or (
                outcome == "unknown_exit"
                and kind == "exit"
                and observation.exit_code is not None
            ):
                if payload["exit_code"] is None:
                    outcome = "unknown_exit"
                elif observation.status in {"timed_out", "cancelled"}:
                    outcome = observation.status
                elif payload["status"] == "cancelled":
                    outcome = "cancelled"
                else:
                    outcome = "completed" if payload["exit_code"] == 0 else "failed"
                if payload["finished_at"] is None:
                    payload["finished_at"] = observation.observed_at
        elif record.phase != "absent":
            phase = "unresolved"
    # The repository assigns the first history sequence in its transaction.
    changed = replace(
        record,
        process=process,
        phase=phase,
        outcome=outcome,
        history_seq=(record.history_seq or 1) if phase == "absent" else None,
        payload_json=canonical_json(payload),
    )
    return with_projection(changed)


class ExecutionService:
    """Expose lifecycle interpretation and DTO production without OS composition."""

    def __init__(self, repository: ExecutionRepository) -> None:
        """Bind execution lifecycle operations to the selected repository."""
        self.repository = repository

    def observe(
        self,
        observation: ExecutionObservation,
        *,
        expected_revision: int,
        generation: int,
    ) -> ExecutionRecord:
        """Apply validated exact-attempt evidence through repository CAS."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ExecutionError("stale_revision")
        record = self.repository.apply_observation(
            observation, expected_revision=expected_revision, generation=generation
        )
        # V1 can return an admitted receipt before CAS and apply_evidence.
        # Keep its sequence/checksum decision, but verify the returned owner.
        if (
            record.key != observation.key
            or record.launch_token != observation.launch_token
            or record.process != observation.process
        ):
            raise ExecutionError("execution_identity_conflict")
        return record

    def _collection_snapshot(self, expected: ExecutionRecord) -> ExecutionRecord:
        current = self.repository.load(expected.key)
        if (
            current is None
            or current.key != expected.key
            or current.launch_token != expected.launch_token
            or current.process != expected.process
        ):
            raise ExecutionError("execution_identity_conflict")
        if current.generation != expected.generation:
            raise ExecutionError("stale_generation")
        if current.revision < expected.revision:
            raise ExecutionError("stale_revision")
        # Projection acknowledgement alone does not advance the attempt.
        # Compare canonical JSON as text to retain types in unknown extensions.
        if current.revision == expected.revision and current != replace(
            expected, projected_revision=current.projected_revision
        ):
            raise ExecutionError("execution_identity_conflict")
        return current

    def record_collection(
        self,
        expected: ExecutionRecord,
        collection: Literal["collected", "failed", "refused"],
        *,
        failure_reason: str | None = None,
    ) -> ExecutionRecord:
        """Record one checked worker result, independently of Work acceptance."""
        current = self._collection_snapshot(expected)
        if expected.phase != "absent" or expected.outcome != "completed":
            raise ExecutionError("execution_activity_unknown")
        if collection not in ("collected", "failed", "refused"):
            raise ValueError("invalid collection")
        if expected.collection not in ("pending", "refused", collection):
            raise ExecutionError("receipt_conflict")
        imported = (
            expected.revision == 1
            and expected.launch_token is None
            and expected.process is None
        )
        if (
            imported
            and current.revision == expected.revision
            and expected.collection == collection == "collected"
            and failure_reason is None
        ):
            # The snapshot already matched the entire V1 result except its ack.
            # Projecting it would erase the original activity reason.
            original = compatibility_payload(current.payload_json, current.key)
            if (
                original["status"] != current.outcome
                or canonical_json(original) != current.payload_json
            ):
                raise ExecutionError("receipt_conflict")
            return self._confirm_replay(current)

        payload = self.payload(expected)
        if current.revision != expected.revision:
            source = payload
            # V1 imports retain the original DTO until the first write. Restore
            # only the reason resolved by projection when checking that input.
            if imported and expected.collection == "pending":
                original = compatibility_payload(expected.payload_json, expected.key)
                source = dict(payload, failure_reason=original["failure_reason"])
            if canonical_json(source) != expected.payload_json:
                raise ExecutionError("execution_identity_conflict")
        if failure_reason is not None:
            if collection == "collected" or type(failure_reason) is not str:
                raise ExecutionError("receipt_conflict")
            payload["failure_reason"] = failure_reason
        payload_json = canonical_json(payload)
        if current.revision == expected.revision and current.collection != collection:
            try:
                return self.repository.record_collection(
                    expected.key,
                    collection,
                    payload_json,
                    expected_revision=expected.revision,
                    generation=expected.generation,
                )
            except ExecutionError as exc:
                if exc.code != "stale_revision":
                    raise
                current = self._collection_snapshot(expected)

        # Only the exact projected result can confirm a replay or a lost CAS.
        if current.collection != collection:
            raise ExecutionError("stale_revision")
        result = replace(
            expected,
            collection=collection,
            payload_json=payload_json,
            revision=current.revision,
            projected_revision=current.projected_revision,
        )
        if current != with_projection(result):
            raise ExecutionError("receipt_conflict")
        return self._confirm_replay(current)

    def _confirm_replay(self, current: ExecutionRecord) -> ExecutionRecord:
        # A read-only replay skips the repository's write-time generation check.
        state = self.repository.readiness()
        if not state.ready:
            raise ExecutionError(state.reason or "execution_storage_not_ready")
        if state.generation != current.generation:
            raise ExecutionError("stale_generation")
        return current

    def payload(self, record: ExecutionRecord) -> dict[str, object]:
        """Produce the existing public status DTO without storage bookkeeping."""
        from .projection import projected_payload

        return projected_payload(record)
