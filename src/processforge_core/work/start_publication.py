"""Publish an already permitted Work start through existing ordered operations."""

from __future__ import annotations

import hashlib
import json
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..project.metadata import ProjectMetadataReader
from .capsule_publication import publish_capsule_bytes
from .start_access import start_lock
from .start_index import Publications, publications
from .start_intent import (
    RENDERING_START,
    StartIntentError,
    applied,
    applied_path,
    fingerprint,
    intent_path,
    present,
    read_record,
    valid_identifier,
    validate,
)
from .start_witness import Witness


class StartEventWriter(Protocol):
    """Publish a Work start lifecycle event for the new run and assignment."""

    def __call__(
        self,
        event_type: str,
        run: dict[str, Any],
        assignment: dict[str, Any],
        stage_id: str,
        *,
        outcome: str,
        previous_stage_id: str = "",
        next_stage_id: str = "",
        event_id: str | None = None,
    ) -> None:
        """Publish the recorded event for the initial Work stage."""
        ...


class StartStateReader(Protocol):
    """Read the state of a newly published Work selection."""

    def __call__(
        self, *, run_id: str, assignment_id: str, session_id: str
    ) -> dict[str, Any]:
        """Read the state of the newly published Work selection."""
        ...


@dataclass(frozen=True, kw_only=True)
class WorkStartPublicationService:
    """Publish prepared start documents and return the resulting Work state."""

    run_path: Callable[[], Callable[[str], Path]] = field(repr=False, compare=False)
    assignment_path: Callable[[], Callable[[str], Path]] = field(
        repr=False, compare=False
    )
    atomic_yaml: Callable[[], Callable[[Path, dict[str, Any]], Any]] = field(
        repr=False, compare=False
    )
    atomic_text: Callable[[], Callable[[Path, str], Any]] = field(
        repr=False, compare=False
    )
    write_task_index: Callable[[], Callable[[dict[str, Any]], Any]] = field(
        repr=False, compare=False
    )
    emit: Callable[[], StartEventWriter] = field(repr=False, compare=False)
    state: Callable[[], StartStateReader] = field(repr=False, compare=False)
    write_projection: Callable[[], Callable[[dict[str, Any]], Any]] = field(
        repr=False, compare=False
    )

    def publish(
        self,
        *,
        run_id: str,
        assignment_id: str,
        run: dict[str, Any],
        assignment: dict[str, Any],
        stage_id: str,
        objective: str,
        stages: list[dict[str, Any]],
        stage_override: str,
        session_id: str,
        project_id: str,
        capsule_text: str,
        request: dict[str, Any],
        admission: Callable[[], AbstractContextManager[Any]] = nullcontext,
    ) -> dict[str, Any]:
        """Write the prepared Work-start intent and publish its records."""
        intent = {
            "schema_version": 1,
            "kind": "pf.work.start-intent",
            "project_id": project_id,
            "run": run,
            "assignment": assignment,
            "stage_id": stage_id,
            "objective": objective,
            "stages": [str(item.get("id")) for item in stages],
            "stage_override": stage_override,
            "capsule_text": capsule_text,
            "request": request,
        }
        intent["checksum"] = fingerprint(intent)
        if run.get("id") != run_id or assignment.get("id") != assignment_id:
            raise StartIntentError()
        return self._publish(intent, session_id, admission, new=True)

    def replay(
        self,
        intent: dict[str, Any],
        *,
        session_id: str,
        admission: Callable[[], AbstractContextManager[Any]] = nullcontext,
    ) -> dict[str, Any]:
        """Recover publication of a previously prepared Work start."""
        return self._publish(intent, session_id, admission, new=False)

    def _publish(
        self,
        intent: dict[str, Any],
        session_id: str,
        admission: Callable[[], AbstractContextManager[Any]],
        *,
        new: bool,
    ) -> dict[str, Any]:
        try:
            run_id, assignment_id = intent["run"]["id"], intent["assignment"]["id"]
        except (KeyError, TypeError) as error:
            raise StartIntentError() from error
        if not valid_identifier(run_id) or not valid_identifier(assignment_id):
            raise StartIntentError()
        run_path = self.run_path()(run_id)
        assignment_path = self.assignment_path()(assignment_id)
        flow = run_path.parents[2]
        metadata = ProjectMetadataReader(flow.parent)
        if (
            flow != metadata.flow_root()
            or run_path != flow / "runs" / run_id / "run.yaml"
            or assignment_path != flow / "assignments" / f"{assignment_id}.yaml"
        ):
            raise StartIntentError()
        with start_lock(flow) as lease:
            lease.compatible = None
            project_id = metadata.project_id()
            validate(intent, run_path, project_id)
            records = publications(flow, project_id)
            records.check_request(intent, new=new)
            capsule = (
                flow / "contexts/assignment-capsules" / f"{assignment_id}.capsule.yaml"
            )
            present(assignment_path.parent, directory=True)
            present(flow / "contexts", directory=True)
            present(capsule.parent, directory=True)
            return self._commit(
                intent,
                session_id,
                admission,
                records,
                run_path,
                assignment_path,
                capsule,
            )

    def _commit(
        self,
        intent: dict[str, Any],
        session_id: str,
        admission: Callable[[], AbstractContextManager[Any]],
        records: Publications,
        run_path: Path,
        assignment_path: Path,
        capsule: Path,
    ) -> dict[str, Any]:
        run, assignment = intent["run"], intent["assignment"]
        run_id, assignment_id = run["id"], assignment["id"]
        stage_id, objective = intent["stage_id"], intent["objective"]
        journal = intent_path(run_path)
        raw = intent["capsule_text"].encode("utf-8")
        documents = ((run_path, run), (assignment_path, assignment))
        phase = "admission"
        try:
            # Keep this scope short: exact authoritative files and the four SQL
            # admissions only. Mandatory dispatch closes the context; state and
            # projections run after the admission/native/identity gates release.
            with admission():
                if records.pending:
                    if not present(journal):
                        raise StartIntentError("work_start_intent_missing")
                    if read_record(journal) != intent or applied(intent, run_path):
                        raise StartIntentError("work_start_concurrent_change")
                else:
                    records.check_request(intent, new=True)
                if present(capsule) and capsule.read_bytes() != raw:
                    raise StartIntentError("work_start_concurrent_change")
                import yaml

                for path, document in documents:
                    if present(path):
                        try:
                            current = yaml.safe_load(path.read_text(encoding="utf-8"))
                        except (OSError, ValueError, yaml.YAMLError) as error:
                            raise StartIntentError(
                                "work_start_concurrent_change"
                            ) from error
                        if current != document:
                            raise StartIntentError("work_start_concurrent_change")
                phase = "reservation"
                copies = records.reserve(intent)
                phase = "intent"
                if not records.pending:
                    self.atomic_text()(
                        journal,
                        json.dumps(intent, ensure_ascii=False, sort_keys=True) + "\n",
                    )
                if read_record(journal) != intent:
                    raise StartIntentError()
                entry = Witness.from_intent(intent)
                others = tuple(w for w in records.entries if w.run_id != run_id)
                copies = copies.replace((*others, entry))
                phase = "documents"
                if not present(capsule):
                    publish_capsule_bytes(capsule, raw)
                for path, document in documents:
                    if not present(path):
                        self.atomic_yaml()(path, document)
                self.atomic_text()(
                    run_path.parent / "plan.md",
                    f"# Run Plan: {objective[:80]}\n\nObjective: {objective}\n",
                )
                self.write_task_index()(run)
                phase = "events"
                for event_type in (
                    "run.created",
                    "task.created",
                    "assignment.created",
                    "process.stage.started",
                ):
                    event_id = (
                        "evt_"
                        + hashlib.sha256(
                            (intent["checksum"] + event_type).encode()
                        ).hexdigest()[:32]
                    )
                    self.emit()(
                        event_type,
                        run,
                        assignment,
                        stage_id,
                        outcome="started",
                        previous_stage_id="",
                        next_stage_id=stage_id
                        if event_type == "process.stage.started"
                        else "",
                        event_id=event_id,
                    )
                phase = "event_commit_and_dispatch"
            phase = "projection"
            token = RENDERING_START.set((str(run_path), intent["checksum"]))
            try:
                state = self.state()(
                    run_id=run_id, assignment_id=assignment_id, session_id=session_id
                )
            finally:
                RENDERING_START.reset(token)
            self.write_projection()(state)
            phase = "receipt"
            self.atomic_text()(
                applied_path(run_path),
                json.dumps(
                    {
                        "schema_version": 1,
                        "checksum": intent["checksum"],
                        "status": "applied",
                    },
                    sort_keys=True,
                )
                + "\n",
            )
            if not applied(intent, run_path):
                raise StartIntentError()
            phase = "retire"
            copies.replace(others)
        except BaseException as error:
            # The original mandatory failure still escapes. This private receipt
            # makes a committed/partially committed start distinguishable from
            # admission refusal, even when MCP exposes only the original code.
            if journal.exists():
                try:
                    self.atomic_text()(
                        run_path.parent / "start-failure.json",
                        json.dumps(
                            {
                                "schema_version": 1,
                                "checksum": intent["checksum"],
                                "run_id": run_id,
                                "assignment_id": assignment_id,
                                "phase": phase,
                                "code": getattr(error, "code", type(error).__name__),
                            },
                            sort_keys=True,
                        )
                        + "\n",
                    )
                except (OSError, ValueError):
                    pass  # A diagnostic write must never replace the cause.
            raise
        return {
            "schema_version": 1,
            "kind": "pf.work.start",
            "action": "created_new",
            "project": state.get("project", {}),
            "run_id": run_id,
            "assignment_id": assignment_id,
            "stage": stage_id,
            "valid_stages": intent["stages"],
            "stage_selection": "preferred"
            if intent["stage_override"]
            else "process_initial_stage",
            "session": {"status": "bound", "id": session_id}
            if session_id
            else {"status": "absent"},
            "obligations": state.get("obligations", []),
            "gates": state.get("gates", {}),
            "work_state": state,
            "context": state.get("context", {}),
        }
