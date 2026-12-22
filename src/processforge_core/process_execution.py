"""Resolve process selection, stage obligations and execution fingerprints."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, cast

from .common import clock as _canonical_clock
from .common.checks import Check
from .common.request_scope import scoped_request
from .common.yaml_dump import dump_yaml as _canonical_dump_yaml
from .common.yaml_io import _parse_simple_yaml
from .documents.reader import YamlDocumentReader
from .evidence.collection import EvidenceCollectionPolicy
from .work.consistency import RunTaskInputReader
from .work.creation_scope import CreationScopeService
from .work.inventory import WorkInventory
from .work.outputs import WorkOutputPolicy
from .work.start_documents import WorkStartDocumentBuilder
from .work.state import WorkStatePolicy

if TYPE_CHECKING:
    from .agents.process_events import ProcessEventRecorder
    from .completion.documents import CompletionDocumentService
    from .completion.intent_builder import CompletionIntentBuilder
    from .completion.intent_read import CompletionIntentReadService
    from .completion.intent_replay import CompletionIntentReplayService
    from .completion.intent_validation import CompletionIntentValidationService
    from .completion.policy import RunCompletionPolicy
    from .completion.request import WorkCompletionRequestService
    from .diagnostics import Logger
    from .evidence.readiness import StageReadinessPolicy
    from .evidence.validation import EvidenceValidationService
    from .ports import (
        ProcessDefinitionReadPort,
        ProjectSnapshotReadPort,
        WorkContextReadPort,
        WorkRecordReadPort,
    )
    from .presentation.work_summaries import WorkSummaryRenderer
    from .process_catalog.models import ProcessDefinitionRef
    from .process_catalog.pin import ProcessPinReadService
    from .process_catalog.selection import ProcessSelectionService
    from .project.context_read import ExecutionProjectReadService
    from .work.automation_readiness import AutomationReadinessService
    from .work.boundary_advisory import WorkBoundaryAdvisoryService
    from .work.events import WorkEventPublisher
    from .work.metadata import WorkMetadataReadPass
    from .work.publication import WorkDocumentPublisher
    from .work.record_catalog import WorkRecordCatalogService
    from .work.selection import WorkSelectionService
    from .work.transition_commit import WorkTransitionCommitService
    from .work.transition_rejection import TransitionRejectionPolicy


ACTIVE_RUN_STATUSES = {"draft", "open", "in_progress", "blocked", "review"}
ACTIVE_ASSIGNMENT_STATUSES = {
    "draft",
    "ready",
    "open",
    "pending",
    "in_progress",
    "blocked",
    "debugging",
    "review",
    "ready_for_review",
}
TERMINAL_ASSIGNMENT_STATUSES = {"done", "completed", "cancelled", "failed"}
TERMINAL_RUN_STATUSES = {"completed", "cancelled", "failed"}

SAFE_ID_RE = re.compile(r"^(?:[a-z0-9]|[a-z0-9][a-z0-9-]*[a-z0-9])$")


def scope_handoff_predecessor(
    project: Path, metadata: dict[str, Any], core: Any
) -> str:
    """Recognize only the exact immutable predecessor of an explicit local handoff."""
    import yaml

    from .prepared.input import bounded_read
    from .work.context import ContextContractError, portable_path

    coordination = metadata.get("coordination_requirements") or {}
    if not isinstance(coordination, dict):
        return ""
    prior = coordination.get("scope_predecessor")
    handoff = coordination.get("scope_handoff")
    if not prior or not handoff:
        return ""
    try:
        CreationScopeService.validate(
            {
                "schema_version": 1,
                "assignment": {},
                "predecessor": prior,
                "predecessor_handoff": handoff["path"],
            }
        )
        source = bounded_read(
            core.assignment_capsule_path(project, prior["assignment_id"])
        )
        note = bounded_read(project / portable_path(handoff["path"]))
        identity = yaml.safe_load(source.decode("utf-8-sig"))["execution_contract"][
            "identity"
        ]
        if (
            isinstance(identity, dict)
            and "sha256:" + hashlib.sha256(source).hexdigest()
            == prior["capsule_checksum"]
            and "sha256:" + hashlib.sha256(note).hexdigest() == handoff["checksum"]
            and identity.get("project_id") == core.project_id(project)
            and identity.get("run_id") == prior["run_id"]
            and identity.get("assignment_id") == prior["assignment_id"]
        ):
            return prior["assignment_id"]
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        ContextContractError,
    ):
        pass
    return ""


def _stable_ids(value: Any) -> list[str]:
    values = (
        value
        if isinstance(value, list)
        else ([] if value is None or value == "" else [value])
    )
    result: list[str] = []
    for item in values:
        candidate = str(
            item.get("id") if isinstance(item, dict) else item or ""
        ).strip()
        if candidate and candidate not in result:
            result.append(candidate)
    return result


def project_process_selection(manifest: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy `process` and additive multi-process selection input."""
    legacy = str(manifest.get("process") or "").strip()
    declared = manifest.get("processes")
    if isinstance(declared, dict):
        allowed = _stable_ids(declared.get("allowed"))
        default = str(declared.get("default") or legacy or "").strip()
        return {
            "default": default,
            "allowed": allowed or ([legacy] if legacy else ["task-batch-execution"]),
            "source": "processes",
        }
    selected = legacy or "task-batch-execution"
    return {
        "default": selected,
        "allowed": [selected],
        "source": "legacy_process" if legacy else "fallback",
    }


def project_specialization_selection(
    manifest: dict[str, Any], process: dict[str, Any]
) -> dict[str, list[str]]:
    """Keep project authorization distinct from the active Work specialization set."""
    declared = manifest.get("specializations")
    if isinstance(declared, dict):
        allowed = _stable_ids(declared.get("allowed"))
        active = _stable_ids(declared.get("active") or declared.get("default"))
        raw_policy = process.get("specialization_policy")
        policy = raw_policy if isinstance(raw_policy, dict) else {}
        if not active:
            # A process may constrain an explicitly selected project profile,
            # but it must not invent a profile from ad-hoc legacy fields.
            active = _stable_ids(policy.get("default"))
        policy_allowed = _stable_ids(policy.get("allowed"))
        forbidden = set(_stable_ids(policy.get("forbidden")))
        return {
            "allowed": allowed,
            "active": [
                item
                for item in active
                if item in allowed
                and item not in forbidden
                and (not policy_allowed or item in policy_allowed)
            ],
        }
    legacy = _stable_ids(declared)
    # A legacy list was the already-selected profile. Preserve that behaviour.
    return {"allowed": legacy, "active": legacy}


def canonical_fingerprint(value: Any) -> str:
    """Compute the canonical fingerprint of a structured JSON value."""
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def executable_stages(process: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the process stages eligible for execution."""
    raw_stages = process.get("stages")
    stages = raw_stages if isinstance(raw_stages, list) else []
    return [
        copy.deepcopy(item)
        for item in stages
        if isinstance(item, dict)
        and item.get("id")
        and item.get("executable", True) is not False
    ]


def initial_stage_id(process: dict[str, Any]) -> str:
    """Select the initial executable stage of a process."""
    stages = executable_stages(process)
    stage_ids = [str(item["id"]) for item in stages]
    declared = str(process.get("initial_stage") or "").strip()
    if declared:
        if declared not in stage_ids:
            raise ValueError(f"initial stage is not executable: {declared}")
        return declared
    return stage_ids[0] if stage_ids else ""


def normalized_outcomes(process: dict[str, Any], stage_id: str) -> list[dict[str, Any]]:
    """Normalize outcomes and their destinations for the selected stage."""
    stages = executable_stages(process)
    index = next(
        (
            offset
            for offset, stage in enumerate(stages)
            if str(stage.get("id")) == stage_id
        ),
        -1,
    )
    if index < 0:
        return []
    default_next = str(stages[index + 1].get("id")) if index + 1 < len(stages) else ""
    raw = stages[index].get("outcomes")
    outcomes: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        for outcome_id, target in raw.items():
            item = dict(target) if isinstance(target, dict) else {"next_stage": target}
            item["id"] = str(item.get("id") or outcome_id)
            outcomes.append(item)
    elif isinstance(raw, list):
        for value in raw:
            if isinstance(value, str):
                outcomes.append({"id": value})
            elif isinstance(value, dict) and value.get("id"):
                outcomes.append(copy.deepcopy(value))
    if not outcomes:
        outcomes = [{"id": "completed", "next_stage": default_next}]
    stage_ids = {str(item.get("id")) for item in stages}
    normalized: list[dict[str, Any]] = []
    for item in outcomes:
        outcome_id = str(item.get("id") or "").strip()
        if not outcome_id:
            continue
        next_stage = str(item.get("next_stage") or default_next).strip()
        if next_stage and next_stage not in stage_ids:
            raise ValueError(
                f"outcome {outcome_id} routes to an unknown stage: {next_stage}"
            )
        normalized.append(
            {
                "id": outcome_id,
                "next_stage": next_stage,
                "title": str(item.get("title") or outcome_id),
            }
        )
    return normalized


@dataclass(frozen=True)
class ProcessExecutionService:
    """Execute Work transitions using governed project state and admission."""

    project_root: Path
    workplace_root: Path | None
    core: Any
    _event_paths: Callable[[Path], tuple[Path, Any]] | None = field(
        default_factory=lambda: RunTaskInputReader().event_runtime_paths,
        init=False,
        repr=False,
        compare=False,
    )
    _clock: Callable[[], str] = field(
        default_factory=lambda: _canonical_clock.now_utc,
        init=False,
        repr=False,
        compare=False,
    )
    # Instance composition preserves the original dataclass field contract.
    _process_events = None  # type: ProcessEventRecorder | None
    _work_summaries = None  # type: WorkSummaryRenderer | None
    observer: Logger | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    records: WorkRecordReadPort | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    context: WorkContextReadPort | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    definitions: ProcessDefinitionReadPort | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    snapshots: ProjectSnapshotReadPort | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    work_metadata: Callable[[], WorkMetadataReadPass] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    output_checks: Callable[[Path, dict[str, Any]], list[Check]] | None = field(
        default_factory=lambda: WorkOutputPolicy().checks,
        kw_only=True,
        repr=False,
        compare=False,
    )
    verification_fingerprint: Callable[[Path, dict[str, Any]], str] | None = field(
        default_factory=lambda: WorkOutputPolicy().fingerprint,
        kw_only=True,
        repr=False,
        compare=False,
    )

    @scoped_request
    def start(
        self,
        *,
        objective: str,
        process_id: str = "",
        session_id: str = "",
        stage_override: str = "",
        security: dict | None = None,
        scope_intent: dict | None = None,
    ) -> dict[str, Any]:
        """Start a Work under the project's write admission."""
        from .work.start_intent import StartIntentError

        with self._work_write_admission(starting=True) as blocker:
            if blocker is not None:
                return blocker
            try:
                return self._start_locked(
                    objective=objective,
                    process_id=process_id,
                    session_id=session_id,
                    stage_override=stage_override,
                    security=security,
                    scope_intent=scope_intent,
                )
            except StartIntentError as error:
                return self._blocked(error.code)

    @scoped_request
    def start_publications(self, *, apply: bool = False) -> dict[str, Any]:
        """Audit primary start records or explicitly repair their pending set."""
        from .diagnostics import refuse_project_write
        from .project.coordination_state import ProjectCoordinationStateService
        from .work.start_access import inspect_publications
        from .work.start_intent import StartIntentError

        if type(apply) is not bool:
            return self._admission_refusal("work_start_options_invalid")
        try:
            if apply:
                with self._work_write_admission(starting=True) as blocker:
                    if blocker is not None:
                        return blocker
                    return inspect_publications(self.project_root, apply=True)

            refuse_project_write()
            coordination = ProjectCoordinationStateService()
            owner, refusal = coordination.work_write_route(
                self.project_root, self.workplace_root, None
            )
            if refusal:
                return self._admission_refusal(refusal)
            declared = coordination.resolve_project_workplace_manifest(
                self.project_root
            )
            blocker = self._storage_write_blocker(check_only_legacy=True)
            if blocker is not None:
                return blocker
            result = inspect_publications(self.project_root, apply=False)
            _, refusal = coordination.work_write_route(
                self.project_root, self.workplace_root, owner
            )
            if refusal or declared != coordination.resolve_project_workplace_manifest(
                self.project_root
            ):
                return self._admission_refusal(
                    refusal or "work_coordination_owner_changed"
                )
            return result
        except StartIntentError as error:
            return self._admission_refusal(error.code)
        except OSError:
            return self._admission_refusal("work_start_index_unavailable")

    def _scope_blocker(
        self, assignment: dict[str, Any], scope: dict[str, Any], *, replay: bool
    ) -> dict[str, Any] | None:
        from .work.context import normalized_assignment_contract
        from .work.start_intent import present

        path = self._assignment_path(assignment["id"])
        if replay:
            if present(path) and self.core.load_yaml_document(path) != assignment:
                return self._blocked("work_start_concurrent_change")
            saved = assignment.get("coordination_requirements") or {}
            prior = scope.get("predecessor")
            handoff = scope.get("predecessor_handoff")
            if (
                not isinstance(saved, dict)
                or saved.get("scope_predecessor") != prior
                or not isinstance(saved.get("scope_handoff", {}), dict)
                or saved.get("scope_handoff", {}).get("path") != handoff
                or (
                    handoff
                    and (
                        not isinstance(prior, dict)
                        or scope_handoff_predecessor(
                            self.project_root, assignment, self.core
                        )
                        != prior["assignment_id"]
                    )
                )
            ):
                return self._blocked("predecessor_changed")
        normalized = normalized_assignment_contract(
            self.project_root, path, assignment, self.core
        )
        requested = scope["assignment"].get("allowed_actions", [])
        if set(requested) - set(normalized["scope"]["allowed_actions"]):
            return self._blocked("work_scope_conflict")
        overlap = self.core.validate_assignment_scope_overlaps(
            self.project_root, assignment, assignment_path=path
        )
        if overlap["status"] != "pass":
            return self._blocked("write_scope_overlap", conflicts=overlap["conflicts"])
        return None

    def _start_locked(
        self,
        *,
        objective: str,
        process_id: str = "",
        session_id: str = "",
        stage_override: str = "",
        security: dict | None = None,
        scope_intent: dict | None = None,
    ) -> dict[str, Any]:
        objective = str(objective or "").strip()
        if not objective:
            return self._blocked("objective_required")
        from .work.context import (
            ContextContractError,
            assignment_intent,
        )

        if scope_intent is not None:
            import yaml

            try:
                scope_intent = CreationScopeService.validate(scope_intent)
                prior = scope_intent.get("predecessor")
                if prior:
                    from .prepared.input import bounded_read

                    prior_path = self.core.assignment_capsule_path(
                        self.project_root, prior["assignment_id"]
                    )
                    raw = bounded_read(prior_path)
                    identity = yaml.safe_load(raw.decode("utf-8-sig"))[
                        "execution_contract"
                    ]["identity"]
                    if (
                        not isinstance(identity, dict)
                        or "sha256:" + hashlib.sha256(raw).hexdigest()
                        != prior["capsule_checksum"]
                        or identity.get("project_id")
                        != self.core.project_id(self.project_root)
                        or identity.get("run_id") != prior["run_id"]
                        or identity.get("assignment_id") != prior["assignment_id"]
                    ):
                        return self._blocked("predecessor_changed")
                if scope_intent.get("predecessor_handoff"):
                    from .prepared.input import bounded_read

                    handoff = self.project_root / scope_intent["predecessor_handoff"]
                    bounded_read(handoff)
            except ContextContractError as exc:
                return self._blocked(exc.code, **exc.details)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                yaml.YAMLError,
            ):
                return self._blocked("work_scope_invalid")
        if security is not None:
            from .egress.contracts import EgressError, digest, security_intent

            try:
                security = security_intent(security)
                predecessor = security.get("predecessor")
                if predecessor:
                    previous_path = self.core.assignment_capsule_path(
                        self.project_root, predecessor["assignment_id"]
                    )
                    from .prepared.input import bounded_read

                    if (
                        digest(bounded_read(previous_path))
                        != predecessor["capsule_checksum"]
                    ):
                        return self._blocked("predecessor_changed")
            except (
                EgressError,
                OSError,
                ValueError,
            ):
                return self._blocked("egress_contract_invalid")
        check = self._context_check()
        if str(check.get("status") or "") not in {"fresh", "fresh_with_updates"}:
            return self._blocked(
                "snapshot_not_fresh",
                context={
                    "status": check.get("status"),
                    "recommended_action": check.get("recommended_action"),
                },
            )
        from .work.start_intent import find_pending

        pending = find_pending(
            self._flow_root(), objective, self.core.project_id(self.project_root)
        )
        if pending is not None:
            request = {
                "scope_intent": scope_intent,
                "security": security,
                "stage_override": stage_override,
            }
            if pending["request"] != request or (
                process_id and process_id != pending["run"]["process"]
            ):
                return self._blocked(
                    "scope_intent_mismatch",
                    remediation="resume_original_work_start_request",
                )
            if scope_intent is not None:
                try:
                    blocker = self._scope_blocker(
                        pending["assignment"], scope_intent, replay=True
                    )
                except ContextContractError as exc:
                    return self._blocked(exc.code, **exc.details)
                if blocker is not None:
                    return blocker
            return self._start_publication_service().replay(
                pending,
                session_id=session_id,
                admission=lambda: self._start_admission(pending["run"]),
            )
        duplicate = self._find_by_objective(objective)
        if duplicate.get("active"):
            if scope_intent is not None:
                active = self.core.load_yaml_document(
                    self._assignment_path(
                        str(duplicate["active"].get("assignment_id") or "")
                    )
                )
                try:
                    desired = self._with_creation_scope(active, scope_intent)
                    path = self._assignment_path(str(active["id"]))
                    if assignment_intent(
                        self.project_root, path, active, self.core
                    ) != assignment_intent(self.project_root, path, desired, self.core):
                        return self._blocked(
                            "scope_intent_mismatch",
                            remediation="create_successor_work_with_new_objective",
                        )
                except ContextContractError as exc:
                    return self._blocked(exc.code, **exc.details)
            if security is not None:
                active = self.core.load_yaml_document(
                    self._assignment_path(
                        str(duplicate["active"].get("assignment_id") or "")
                    )
                )
                if (
                    active.get("egress") != security["egress"]
                    or sorted(active.get("allowed_read_files") or [])
                    != security["allowed_read_files"]
                    or active.get("egress_predecessor") != security.get("predecessor")
                ):
                    return self._blocked(
                        "security_intent_mismatch",
                        remediation="create_successor_work_with_new_objective",
                    )
            state = self.state(
                run_id=str(duplicate["active"].get("run_id") or ""),
                assignment_id=str(duplicate["active"].get("assignment_id") or ""),
                session_id=session_id,
            )
            return {
                "schema_version": 1,
                "kind": "pf.work.start",
                "action": "continue_existing",
                "project": state.get("project", {}),
                "run_id": state.get("run", {}).get("id"),
                "assignment_id": state.get("assignment", {}).get("id"),
                "stage": state.get("stage", {}).get("id"),
                "session": {"status": "bound", "id": session_id}
                if session_id
                else {"status": "absent"},
                "work_state": state,
                "context": state.get("context", {}),
            }
        if duplicate.get("historical"):
            return self._blocked(
                "completed_historical_work_matches_objective",
                action="operator_choice_required",
                historical=duplicate["historical"][:5],
            )

        selection = self._project_process_selection()
        requested_process = str(process_id or "").strip()
        selected_process, selection_result = self._select_process(
            selection, requested_process
        )
        if not selected_process:
            return selection_result
        try:
            definition = self._resolve_definition(self.project_root, selected_process)
        except (
            OSError,
            SystemExit,
            ValueError,
        ):
            return self._blocked(
                "process_definition_unavailable", process_id=selected_process
            )
        process = copy.deepcopy(definition.process)
        stages = executable_stages(process)
        if not stages:
            return self._blocked(
                "process_has_no_executable_stages", process_id=selected_process
            )
        try:
            stage_id = initial_stage_id(process)
            if stage_override:
                valid = {str(item.get("id")) for item in stages}
                if stage_override not in valid:
                    return self._blocked(
                        "invalid_preferred_stage",
                        action="operator_choice_required",
                        valid_stages=sorted(valid),
                    )
                stage_id = stage_override
            for stage in stages:
                normalized_outcomes(process, str(stage.get("id")))
        except ValueError as exc:
            return self._blocked(
                "invalid_process_definition",
                message=str(exc),
                process_id=selected_process,
            )

        now = self._clock()
        flow_root = self._flow_root()
        run_id = self._unique_id(
            flow_root / "runs", "garage-" + self.core.safe_id(objective, "work")
        )
        assignment_id = self._unique_id(
            flow_root / "assignments", self.core.safe_id(objective, "task")
        )
        specialization_selection = project_specialization_selection(
            self._manifest(), process
        )
        active_specializations = specialization_selection["active"]
        selected_resource_ids = self._selected_resource_ids()
        pin = self._process_pin(
            process,
            definition.path,
            active_specializations=active_specializations,
            selected_resource_ids=selected_resource_ids,
            allowed_processes=selection["allowed"],
        )
        run, assignment = WorkStartDocumentBuilder().build(
            objective=objective,
            selected_process=selected_process,
            now=now,
            run_id=run_id,
            assignment_id=assignment_id,
            active_specializations=active_specializations,
            pin=pin,
            stage_id=stage_id,
        )
        if session_id:
            assignment["session"] = {"status": "bound", "id": session_id}
        if security is not None:
            if (
                scope_intent is not None
                and "allowed_read_files" in scope_intent["assignment"]
            ):
                if (
                    sorted(scope_intent["assignment"]["allowed_read_files"])
                    != security["allowed_read_files"]
                ):
                    return self._blocked("scope_security_conflict")
            assignment["egress"] = copy.deepcopy(security["egress"])
            assignment["allowed_read_files"] = list(security["allowed_read_files"])
            if security.get("predecessor"):
                assignment["egress_predecessor"] = copy.deepcopy(
                    security["predecessor"]
                )
        try:
            if scope_intent is not None:
                assignment = self._with_creation_scope(assignment, scope_intent)
                blocker = self._scope_blocker(assignment, scope_intent, replay=False)
                if blocker is not None:
                    return blocker
                # Preflight readiness before the immutable capsule is published.
                from .work.context import build_context_fields

                snapshot = self._snapshot_reader().load()
                fields = build_context_fields(
                    self.project_root,
                    self._assignment_path(assignment_id),
                    assignment,
                    snapshot,
                    self.core,
                    workplace=self.workplace_root,
                    pin=pin,
                    run_record=run,
                )
                if fields["execution_contract"]["readiness"]["status"] != "ready":
                    return self._blocked(
                        "work_scope_not_ready",
                        blockers=fields["execution_contract"]["readiness"]["blockers"],
                    )
                from .work.permissions import permission_readiness

                permissions = permission_readiness(
                    fields["execution_contract"]["scope"],
                    fields["execution_contract"]["assignment_intent"]["execution_mode"],
                )
                if permissions["status"] != "ready":
                    return self._blocked(
                        "work_scope_not_ready",
                        blockers=permissions["blockers"],
                        execution_readiness=permissions,
                    )
            from .composition import build_assignment_capsule_publisher

            capsule_file, capsule_bytes = build_assignment_capsule_publisher(
                self, stable_ids=_stable_ids
            ).prepare(run, assignment, pin)
            capsule_path = self.core.rel(capsule_file, self.project_root)
            capsule_checksum = "sha256:" + hashlib.sha256(capsule_bytes).hexdigest()
        except ContextContractError as exc:
            return self._blocked(exc.code, **exc.details)
        run["process_execution"]["assignment_capsule"] = capsule_path
        run["process_execution"]["assignment_capsule_checksum"] = capsule_checksum
        assignment["process_execution"]["assignment_capsule"] = capsule_path
        assignment["process_execution"]["assignment_capsule_checksum"] = (
            capsule_checksum
        )

        return self._start_publication_service().publish(
            run_id=run_id,
            assignment_id=assignment_id,
            run=run,
            assignment=assignment,
            stage_id=stage_id,
            objective=objective,
            stages=stages,
            stage_override=stage_override,
            session_id=session_id,
            project_id=self.core.project_id(self.project_root),
            capsule_text=capsule_bytes.decode("utf-8"),
            request={
                "scope_intent": scope_intent,
                "security": security,
                "stage_override": stage_override,
            },
            admission=lambda: self._start_admission(run),
        )

    def _start_publication_service(self) -> Any:
        from .composition import build_work_start_publication_service

        return build_work_start_publication_service(
            run_path=lambda: self._run_path,
            assignment_path=lambda: self._assignment_path,
            atomic_yaml=lambda: self._atomic_yaml,
            atomic_text=lambda: self._atomic_text,
            write_task_index=lambda: self._write_task_index,
            emit=lambda: self._emit,
            state=lambda: self.state,
            write_projection=lambda: self._write_projection,
        )

    def _start_admission(
        self, run: dict[str, Any]
    ) -> contextlib.AbstractContextManager[Any]:
        if self._process_events is None:
            return contextlib.nullcontext()
        return self._process_events.publication(
            self.project_root,
            self.workplace_root,
            event_time=str(run["created_at"]),
        )

    def _with_creation_scope(
        self, assignment: dict[str, Any], intent: dict[str, Any]
    ) -> dict[str, Any]:
        from .composition import build_creation_scope_service

        return build_creation_scope_service(self.project_root, self.core).apply(
            assignment, intent
        )

    def state(
        self,
        *,
        run_id: str = "",
        assignment_id: str = "",
        session_id: str = "",
        context_id: str = "",
    ) -> dict[str, Any]:
        """Read the state of the selected Work."""
        from . import diagnostics

        logger = self.observer if self.observer is not None else diagnostics.current()
        observation = diagnostics.operation(
            logger,
            "work",
            "work.state",
            run_id=None,
            assignment_id=None,
            stage_id=None,
            session_id=session_id or None,
        )
        observation.__enter__()
        try:
            payload = self._state(
                run_id=run_id,
                assignment_id=assignment_id,
                session_id=session_id,
                context_id=context_id,
            )
            diagnostics.emit(
                "debug",
                "work.state.result",
                {"action": payload.get("action"), "reason": payload.get("reason")},
                component="work",
            )
        except BaseException as exc:
            try:
                observation.__exit__(type(exc), exc, exc.__traceback__)
            except BaseException:
                # contextlib may rewrite a frozen exception's traceback after
                # operation has already logged it and reset its context tokens.
                pass
            raise
        else:
            observation.__exit__(None, None, None)
            return payload

    @scoped_request
    def _state(
        self,
        *,
        run_id: str = "",
        assignment_id: str = "",
        session_id: str = "",
        context_id: str = "",
    ) -> dict[str, Any]:
        try:
            selected = self._select_work(
                run_id=run_id, assignment_id=assignment_id, session_id=session_id
            )
        except ValueError as exc:
            return self._blocked(str(exc))
        if not selected:
            if run_id or assignment_id or context_id:
                return self._blocked("work_not_found")
            return {
                "schema_version": 1,
                "kind": "pf.work.state",
                "action": "start_recommended",
                "project": {"id": self.core.project_id(self.project_root)},
            }
        run, assignment = selected
        if context_id and context_id != f"{assignment['id']}-capsule":
            return self._blocked("work_context_mismatch")
        process, pin_status = self._effective_process(run)
        from . import diagnostics

        diagnostics.select_work(
            self.project_root, str(run.get("id") or ""), assignment.get("id")
        )
        stage_id = str(assignment.get("stage") or "")
        stage = self._stage(process, stage_id)
        diagnostics.annotate(stage_id=stage_id)
        current_evidence = self._current_evidence(assignment)
        accumulated_evidence = self._accumulated_evidence(assignment)
        required_inputs = [
            self._requirement_state("input", str(item), accumulated_evidence)
            for item in self._string_list(stage.get("required_inputs"))
        ]
        required_artifact_ids = self._required_artifact_ids(process, stage)
        artifacts = [
            self._requirement_state("artifact", item, current_evidence)
            for item in required_artifact_ids
        ]
        required_evidence = [
            self._requirement_state("evidence", item, current_evidence)
            for item in self._string_list(stage.get("required_evidence"))
        ]
        entry_gates = [
            self._gate_state(process, str(gate_id), accumulated_evidence, phase="entry")
            for gate_id in self._string_list(stage.get("entry_gates"))
        ]
        exit_gates = [
            self._gate_state(process, str(gate_id), current_evidence, phase="exit")
            for gate_id in self._string_list(stage.get("exit_gates"))
        ]
        obligations = self._automation_states(process, stage, assignment)
        incomplete = self._stage_requirements(
            required_inputs,
            artifacts,
            required_evidence,
            entry_gates + exit_gates,
            obligations,
        )
        policy = WorkStatePolicy()
        incomplete = policy.completion_requirements(
            process, stage, assignment, current_evidence, incomplete
        )
        try:
            outcomes = normalized_outcomes(process, stage_id)
        except ValueError as exc:
            outcomes = []
            incomplete.append(
                {
                    "code": "invalid_process_definition",
                    "message": str(exc),
                    "stage_id": stage_id,
                }
            )
        trace = diagnostics.span("work.state.validation")
        trace.__enter__()
        try:
            contract_validation = self._contract_validation(assignment)
        finally:
            trace.__exit__(None, None, None)
        decision = policy.decide(run, assignment, contract_validation, incomplete)
        from .work.context import ContextContractError
        from .work.permissions import permission_readiness

        try:
            normalized = self._context_reader().normalized_assignment(assignment)
            permissions = permission_readiness(
                normalized["scope"], normalized["assignment"]["execution_mode"]
            )
        except ContextContractError as exc:
            permissions = {"status": "blocked", "blockers": [exc.code]}
        pending_start = str(contract_validation.get("reason") or "")
        if pending_start.startswith("work_start_"):
            permissions = {"status": "blocked", "blockers": [pending_start]}
        return policy.project_state(
            action=decision.action,
            permissions=permissions,
            project_id=self.core.project_id(self.project_root),
            run=run,
            assignment=assignment,
            process=process,
            pin_status=pin_status,
            stage_id=stage_id,
            stage=stage,
            decision=decision,
            contract_validation=contract_validation,
            required_inputs=required_inputs,
            required_evidence=required_evidence,
            obligations=obligations,
            artifacts=artifacts,
            entry_gates=entry_gates,
            exit_gates=exit_gates,
            outcomes=outcomes,
            incomplete=incomplete,
            current_evidence=current_evidence,
            fingerprint=lambda value: canonical_fingerprint(value),
            stable_ids=lambda value: _stable_ids(value),
        )

    def allowed_transitions(
        self, *, run_id: str = "", assignment_id: str = "", session_id: str = ""
    ) -> dict[str, Any]:
        """Report transitions allowed by the selected Work state."""
        state = self.state(
            run_id=run_id, assignment_id=assignment_id, session_id=session_id
        )
        return {
            "schema_version": 1,
            "kind": "pf.work.allowed_transitions",
            "run": state.get("run", {}),
            "assignment": state.get("assignment", {}),
            "stage": state.get("stage", {}),
            "allowed_outcomes": state.get("allowed_outcomes", []),
            "blockers": state.get("blockers", []),
        }

    @scoped_request
    def transition(
        self,
        *,
        outcome: str,
        evidence: Any = None,
        notes: str = "",
        run_id: str = "",
        assignment_id: str = "",
        session_id: str = "",
        context_id: str = "",
        _completion_only: bool = False,
    ) -> dict[str, Any]:
        """Apply an outcome to the selected Work under write admission."""
        with self._work_write_admission() as blocker:
            if blocker is not None:
                return blocker
            return self._transition_admitted(
                outcome=outcome,
                evidence=evidence,
                notes=notes,
                run_id=run_id,
                assignment_id=assignment_id,
                session_id=session_id,
                context_id=context_id,
                _completion_only=_completion_only,
            )

    def _transition_admitted(
        self,
        *,
        outcome: str,
        evidence: Any,
        notes: str,
        run_id: str,
        assignment_id: str,
        session_id: str,
        context_id: str,
        _completion_only: bool,
    ) -> dict[str, Any]:
        try:
            selected = self._select_work(
                run_id=run_id, assignment_id=assignment_id, session_id=session_id
            )
        except ValueError as exc:
            return self._blocked(str(exc))
        if not selected:
            return self._blocked("active_work_not_found")
        run, assignment = selected
        if context_id and context_id != f"{assignment['id']}-capsule":
            return self._blocked("work_context_mismatch")
        if not isinstance(run.get("process_execution"), dict) or not isinstance(
            run["process_execution"].get("definition"), dict
        ):
            return self._blocked(
                "process_not_pinned",
                run_id=run.get("id"),
                assignment_id=assignment.get("id"),
            )
        with self._run_lock(str(run.get("id") or "")):
            run = self._load_run(str(run.get("id") or ""))
            assignment = self._load_assignment(str(assignment.get("id") or ""))
            for pending_cancel in self._run_path(str(run["id"])).parent.glob(
                "cancellation-*.yaml"
            ):
                if not pending_cancel.with_suffix(".applied.json").is_file():
                    return self._blocked("cancellation_recovery_pending")
            contract_validation = self._contract_validation(assignment)
            if contract_validation.get("status") == "blocked":
                return self._blocked(
                    contract_validation.get("reason") or "execution_contract_invalid",
                    remediation="create_successor_work",
                )
            pending_intent, intent_error = self._load_completion_intent(run, assignment)
            if pending_intent is not None:
                return self._replay_completion_intent(
                    pending_intent, session_id=session_id
                )
            if intent_error:
                return self._blocked(
                    "completion_intent_invalid",
                    run_id=run.get("id"),
                    assignment_id=assignment.get("id"),
                    detail=intent_error,
                )
            if (
                str(run.get("status") or "") in TERMINAL_RUN_STATUSES
                or str(assignment.get("status") or "") in TERMINAL_ASSIGNMENT_STATUSES
            ):
                return self._blocked(
                    "work_is_terminal",
                    run_id=run.get("id"),
                    assignment_id=assignment.get("id"),
                    run_status=run.get("status"),
                    assignment_status=assignment.get("status"),
                )
            process, pin_status = self._effective_process(run)
            if pin_status != "pinned":
                return self._blocked(
                    "process_pin_invalid",
                    run_id=run.get("id"),
                    assignment_id=assignment.get("id"),
                    pin_status=pin_status,
                )
            stage_id = str(assignment.get("stage") or "")
            if _completion_only:
                try:
                    completion_outcomes = normalized_outcomes(process, stage_id)
                except ValueError:
                    return self._blocked(
                        "invalid_process_definition", stage_id=stage_id
                    )
                if not any(
                    not str(item.get("next_stage") or "")
                    for item in completion_outcomes
                ):
                    return self._blocked(
                        "not_final_stage",
                        run_id=run["id"],
                        assignment_id=assignment["id"],
                        stage_id=stage_id,
                    )
                # Match the dictionary lookup used below when IDs repeat.
                selected_outcome = {
                    str(item.get("id")): item for item in completion_outcomes
                }.get(outcome, {})
                if str(selected_outcome.get("next_stage") or ""):
                    return self._blocked(
                        "not_terminal_outcome",
                        run_id=run["id"],
                        assignment_id=assignment["id"],
                        stage_id=stage_id,
                        outcome=outcome,
                    )
            normalized_evidence, evidence_blockers = self._normalize_evidence(evidence)
            if evidence_blockers:
                return self._transition_rejected(
                    run=run,
                    assignment=assignment,
                    session_id=session_id,
                    reason="invalid_evidence",
                    blockers=evidence_blockers,
                )
            try:
                allowed_outcomes = {
                    str(item.get("id")): item
                    for item in normalized_outcomes(process, stage_id)
                    if isinstance(item, dict)
                }
            except ValueError as exc:
                return self._transition_rejected(
                    run=run,
                    assignment=assignment,
                    session_id=session_id,
                    reason="invalid_process_definition",
                    blockers=[
                        {
                            "code": "invalid_process_definition",
                            "message": str(exc),
                            "stage_id": stage_id,
                        }
                    ],
                )
            if outcome not in allowed_outcomes:
                return self._transition_rejected(
                    run=run,
                    assignment=assignment,
                    session_id=session_id,
                    reason="outcome_not_allowed",
                    blockers=[
                        {
                            "code": "outcome_not_allowed",
                            "outcome": outcome,
                            "allowed": sorted(allowed_outcomes),
                        }
                    ],
                )
            stored_execution = assignment.get("stage_execution")
            stage_execution = (
                stored_execution if isinstance(stored_execution, dict) else {}
            )
            stored_blockers = (
                stage_execution.get("blockers")
                if isinstance(stage_execution.get("blockers"), list)
                else []
            )
            if stored_blockers:
                if not all(
                    self._is_recoverable_transition_rejection(item)
                    for item in stored_blockers
                    if isinstance(item, dict)
                ):
                    return self.state(
                        run_id=str(run.get("id") or ""),
                        assignment_id=str(assignment.get("id") or ""),
                        session_id=session_id,
                    )
                # Older releases persisted request-validation failures as a
                # stage block. A valid retry is the recovery operation; do not
                # require users to repair assignment YAML by hand.
                stage_execution.pop("blockers", None)
                stage_execution.pop("blocked_at", None)
                if str(assignment.get("stage_status") or "") == "blocked":
                    assignment["stage_status"] = "in_progress"
            stage_execution = {
                **stage_execution,
                "evidence": self._merge_evidence(
                    stage_execution.get("evidence"), normalized_evidence
                ),
                "notes": str(notes or stage_execution.get("notes") or ""),
            }
            assignment["stage_execution"] = stage_execution
            assignment["updated_at"] = self._clock()
            self._atomic_yaml(self._assignment_path(str(assignment["id"])), assignment)
            preview = self.state(
                run_id=str(run.get("id") or ""),
                assignment_id=str(assignment.get("id") or ""),
                session_id=session_id,
            )
            preview_blockers = list(preview.get("blockers") or [])
            preview_incomplete = list(preview.get("incomplete") or [])
            outcomes = {
                str(item.get("id")): item
                for item in preview.get("allowed_outcomes", [])
                if isinstance(item, dict)
            }
            next_stage_id = str(outcomes.get(outcome, {}).get("next_stage") or "")
            if next_stage_id:
                next_stage = self._stage(process, next_stage_id)
                accumulated = self._accumulated_evidence(assignment)
                for gate_id in self._string_list(next_stage.get("entry_gates")):
                    gate = self._gate_state(
                        process, gate_id, accumulated, phase="entry"
                    )
                    if not gate["satisfied"] and gate.get("blocking", True):
                        preview_incomplete.append(
                            {
                                "code": "entry_gate_evidence_missing",
                                "gate_id": gate_id,
                                "stage_id": next_stage_id,
                            }
                        )
            if preview_blockers:
                return self._transition_rejected(
                    run=run,
                    assignment=assignment,
                    session_id=session_id,
                    reason="stage_transition_rejected",
                    blockers=preview_blockers,
                )

            if preview_incomplete:
                incomplete_state = self.state(
                    run_id=str(run["id"]),
                    assignment_id=str(assignment["id"]),
                    session_id=session_id,
                )
                self._write_projection(incomplete_state)
                return {
                    **incomplete_state,
                    "action": "incomplete",
                    "reason": "stage_requirements_incomplete",
                    "incomplete": preview_incomplete,
                }

            if not next_stage_id:
                completion_blockers = self._run_completion_blockers(
                    process, run, assignment
                )
                if completion_blockers:
                    incomplete_state = self.state(
                        run_id=str(run["id"]),
                        assignment_id=str(assignment["id"]),
                        session_id=session_id,
                    )
                    self._write_projection(incomplete_state)
                    return {
                        **incomplete_state,
                        "action": "incomplete",
                        "reason": "run_completion_incomplete",
                        "incomplete": completion_blockers,
                    }

            return self._work_transition_commit_service().commit(
                run,
                assignment,
                process,
                stage_id=stage_id,
                next_stage_id=next_stage_id,
                outcome=outcome,
                notes=notes,
                session_id=session_id,
            )

    def _work_transition_commit_service(self) -> WorkTransitionCommitService:
        from .composition import build_work_transition_commit_service

        return build_work_transition_commit_service(
            now_utc=lambda: self._clock(),
            set_run_task_status=lambda run, assignment_id, status: (
                self._set_run_task_status(run, assignment_id, status)
            ),
            build_completion_intent=lambda *args, **kwargs: (
                self._build_completion_intent(*args, **kwargs)
            ),
            completion_intent_path=lambda run_id: self._completion_intent_path(run_id),
            atomic_text=lambda path, text: self._atomic_text(path, text),
            replay_completion_intent=lambda intent, **kwargs: (
                self._replay_completion_intent(intent, **kwargs)
            ),
            state=lambda **selectors: self.state(**selectors),
            next_work_advisory=lambda process, run: self._next_work_advisory(
                process, run
            ),
        )

    def can_complete(
        self, *, run_id: str = "", assignment_id: str = "", session_id: str = ""
    ) -> dict[str, Any]:
        """Read readiness for completing the selected Work."""
        return self._completion_request_service().can_complete(
            run_id=run_id, assignment_id=assignment_id, session_id=session_id
        )

    def complete(
        self,
        *,
        outcome: str = "completed",
        evidence: Any = None,
        notes: str = "",
        run_id: str = "",
        assignment_id: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        """Submit the completion request for the selected Work."""
        return self._completion_request_service().complete(
            outcome=outcome,
            evidence=evidence,
            notes=notes,
            run_id=run_id,
            assignment_id=assignment_id,
            session_id=session_id,
        )

    def _execution_project_read_service(self) -> ExecutionProjectReadService:
        from .composition import build_execution_project_read_service

        return build_execution_project_read_service(
            project_root=self.project_root,
            workplace_root=self.workplace_root,
            context_checker=lambda: self.core.project_context_check_result,
            document_loader=lambda: self.core.load_yaml_document,
            flow_root=lambda: self._flow_root(),
        )

    def _context_check(self) -> dict[str, Any]:
        return self._execution_project_read_service().context_check()

    def _manifest(self) -> dict[str, Any]:
        return self._execution_project_read_service().manifest()

    def _project_process_selection(self) -> dict[str, Any]:
        return project_process_selection(self._manifest())

    def _resolve_definition(
        self, project_root: Path, process_or_path: str
    ) -> ProcessDefinitionRef:
        from .composition import build_process_catalog_read_service

        catalog = build_process_catalog_read_service(
            project_root, distribution_root=getattr(self.core, "ROOT", None)
        )
        return catalog.resolve_definition(process_or_path)

    def _process_selection_service(self) -> ProcessSelectionService:
        from .composition import build_process_selection_service

        return build_process_selection_service(
            project_root=self.project_root,
            stable_ids=_stable_ids,
            resolve_definition=self._resolve_definition,
            blocked=self._blocked,
            candidates=self._process_candidates,
        )

    def _select_process(
        self, selection: dict[str, Any], requested: str
    ) -> tuple[str, dict[str, Any]]:
        return self._process_selection_service().select(selection, requested)

    def _process_candidates(
        self, process_ids: list[str], *, default: str = ""
    ) -> list[dict[str, Any]]:
        return self._process_selection_service().process_candidates(
            process_ids, default=default
        )

    def _transition_rejection_policy(self) -> TransitionRejectionPolicy:
        from .composition import build_transition_rejection_policy

        return build_transition_rejection_policy(
            state=lambda **selectors: self.state(**selectors)
        )

    @staticmethod
    def _is_recoverable_transition_rejection(blocker: Any) -> bool:
        from .work.transition_rejection import TransitionRejectionPolicy

        return TransitionRejectionPolicy.is_recoverable(blocker)

    def _transition_rejected(
        self,
        *,
        run: dict[str, Any],
        assignment: dict[str, Any],
        session_id: str,
        reason: str,
        blockers: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return self._transition_rejection_policy().rejected(
            run=run,
            assignment=assignment,
            session_id=session_id,
            reason=reason,
            blockers=blockers,
        )

    def _process_pin_read_service(self) -> ProcessPinReadService:
        from .composition import build_process_pin_read_service

        return build_process_pin_read_service(
            project_root=self.project_root,
            flow_root=self._flow_root,
            snapshots=self._snapshot_reader,
            fingerprint=canonical_fingerprint,
            stable_ids=_stable_ids,
        )

    def _process_pin(
        self,
        process: dict[str, Any],
        source_path: Path,
        *,
        active_specializations: list[str],
        selected_resource_ids: list[str],
        allowed_processes: list[str],
    ) -> dict[str, Any]:
        return self._process_pin_read_service().pin(
            process,
            source_path,
            active_specializations=active_specializations,
            selected_resource_ids=selected_resource_ids,
            allowed_processes=allowed_processes,
        )

    def _selected_resource_ids(self) -> list[str]:
        return self._process_pin_read_service().selected_resource_ids()

    def _snapshot_reader(self) -> ProjectSnapshotReadPort:
        if self.snapshots is not None:
            return self.snapshots
        from .composition import build_project_snapshot_read_service

        return build_project_snapshot_read_service(self.project_root)

    def _work_boundary_advisory_service(self) -> WorkBoundaryAdvisoryService:
        from .composition import build_work_boundary_advisory_service

        return build_work_boundary_advisory_service(
            flow_root=lambda: self._flow_root(),
            stable_ids=_stable_ids,
            load_document=lambda path: self.core.load_yaml_document(path),
        )

    def _next_work_advisory(
        self, process: dict[str, Any], run: dict[str, Any]
    ) -> dict[str, Any]:
        return self._work_boundary_advisory_service().advisory(process, run)

    def _effective_process(self, run: dict[str, Any]) -> tuple[dict[str, Any], str]:
        return self._process_reader().effective_process(run)

    def _process_reader(self) -> ProcessDefinitionReadPort:
        if self.definitions is not None:
            return self.definitions
        from .composition import build_process_definition_read_service

        return build_process_definition_read_service(self.project_root)

    def _stage(self, process: dict[str, Any], stage_id: str) -> dict[str, Any]:
        return next(
            (
                stage
                for stage in executable_stages(process)
                if str(stage.get("id")) == stage_id
            ),
            {"id": stage_id},
        )

    def _work_selection_service(self) -> WorkSelectionService:
        from .composition import build_work_selection_service

        return build_work_selection_service(
            bound_selection=self._bound_work_selection,
            valid_selector=lambda value: bool(SAFE_ID_RE.fullmatch(value)),
            records=self._work_records,
            prefer=self._preferred_record,
            load_run=self._load_run,
            load_assignment=self._load_assignment,
        )

    def _bound_work_selection(self, session_id: str) -> dict[str, Any] | None:
        from .work.continuation import ContinuationService

        return ContinuationService(
            self.project_root,
            self.workplace_root,
            self.core,
            events=self._process_events,
            summaries=self._work_summaries,
        ).selected(session_id)

    def _select_work(
        self, *, run_id: str = "", assignment_id: str = "", session_id: str = ""
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        return self._work_selection_service().select(
            run_id=run_id, assignment_id=assignment_id, session_id=session_id
        )

    def _preferred_record(
        self, records: list[dict[str, Any]], session_id: str
    ) -> dict[str, Any] | None:
        return self._work_selection_service().preferred_record(records, session_id)

    def _work_record_catalog_service(self) -> WorkRecordCatalogService:
        from .composition import build_work_record_catalog_service

        return build_work_record_catalog_service(
            record_reader=lambda: self.records,
            inventory_factory=lambda: WorkInventory,
            flow_root=lambda: self._flow_root,
            document_loader=lambda: self._work_documents().load,
            identifier_pattern=lambda: SAFE_ID_RE,
            intent_reader=lambda: self._load_completion_intent,
            active_assignment_statuses=lambda: ACTIVE_ASSIGNMENT_STATUSES,
            active_run_statuses=lambda: ACTIVE_RUN_STATUSES,
            work_metadata=self.work_metadata,
            intent_path=self._completion_intent_path,
        )

    def _work_records(self, *, include_historical: bool) -> list[dict[str, Any]]:
        return self._work_record_catalog_service().records(
            include_historical=include_historical
        )

    def _find_by_objective(self, objective: str) -> dict[str, Any]:
        return self._work_selection_service().find_by_objective(objective)

    def _current_evidence(self, assignment: dict[str, Any]) -> list[dict[str, Any]]:
        return EvidenceCollectionPolicy().current(assignment)

    def _accumulated_evidence(self, assignment: dict[str, Any]) -> list[dict[str, Any]]:
        return EvidenceCollectionPolicy().accumulated(
            assignment, current=self._current_evidence
        )

    def _stage_readiness_policy(self) -> StageReadinessPolicy:
        from .composition import build_stage_readiness_policy

        return build_stage_readiness_policy(
            file_diagnostic=self._evidence_file_diagnostic,
            string_list=self._string_list,
            stage_definitions=executable_stages,
            blocker_callback=self._requirement_blocker,
        )

    def _required_artifact_ids(
        self, process: dict[str, Any], stage: dict[str, Any]
    ) -> list[str]:
        return self._stage_readiness_policy().required_artifact_ids(process, stage)

    def _requirement_state(
        self, kind: str, identifier: str, evidence: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return self._stage_readiness_policy().requirement(kind, identifier, evidence)

    def _gate_state(
        self,
        process: dict[str, Any],
        gate_id: str,
        evidence: list[dict[str, Any]],
        *,
        phase: str,
    ) -> dict[str, Any]:
        return self._stage_readiness_policy().gate(
            process, gate_id, evidence, phase=phase
        )

    def _automation_readiness_service(self) -> AutomationReadinessService:
        from .composition import build_automation_readiness_service

        return build_automation_readiness_service(
            project_root=self.project_root,
            has_output_checks=lambda: self.output_checks is not None,
            output_checks=lambda root, assignment: cast(
                Callable[[Path, dict[str, Any]], list[Check]], self.output_checks
            )(root, assignment),
            has_fingerprint=lambda: self.verification_fingerprint is not None,
            fingerprint=lambda root, assignment: cast(
                Callable[[Path, dict[str, Any]], str], self.verification_fingerprint
            )(root, assignment),
            has_event_paths=lambda: self._event_paths is not None,
            event_paths=lambda root: cast(
                Callable[[Path], tuple[Path, Any]], self._event_paths
            )(root),
            latest_event=self._latest_assignment_event,
        )

    def _automation_states(
        self, process: dict[str, Any], stage: dict[str, Any], assignment: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return self._automation_readiness_service().states(process, stage, assignment)

    def _stage_requirements(
        self,
        inputs: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
        required_evidence: list[dict[str, Any]],
        gates: list[dict[str, Any]],
        obligations: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return self._stage_readiness_policy().requirements(
            inputs, artifacts, required_evidence, gates, obligations
        )

    def _requirement_blocker(
        self, code: str, identifier_key: str, requirement: dict[str, Any]
    ) -> dict[str, Any]:
        return self._stage_readiness_policy().blocker(code, identifier_key, requirement)

    def _evidence_validator(self) -> EvidenceValidationService:
        from .composition import build_evidence_validation_service

        return build_evidence_validation_service(
            lambda: self.project_root,
            now_utc=lambda: self._clock(),
            relative_path=lambda path: self.core.rel(path, self.project_root),
            sha256_file=self._sha256_file,
            path_resolver=self._safe_evidence_path,
        )

    def _normalize_evidence(
        self, evidence: Any
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return self._evidence_validator().normalize(evidence)

    def _safe_evidence_path(self, value: str) -> Path | None:
        return self._evidence_validator().safe_path(value)

    def _merge_evidence(
        self, existing: Any, incoming: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return EvidenceCollectionPolicy().merge(
            existing, incoming, identity=self._evidence_merge_identity
        )

    def _evidence_merge_identity(self, item: dict[str, Any]) -> tuple[str, str]:
        return EvidenceCollectionPolicy().identity(item)

    def _evidence_file_diagnostic(
        self, evidence: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return self._evidence_validator().diagnostic(evidence)

    def _latest_assignment_event(
        self, assignment_id: str, event_types: set[str]
    ) -> dict[str, Any] | None:
        return self._automation_readiness_service().latest_assignment_event(
            assignment_id, event_types
        )

    def _run_completion_policy(self) -> RunCompletionPolicy:
        from .composition import build_run_completion_policy

        return build_run_completion_policy(
            accumulated_evidence=self._accumulated_evidence,
            string_list=self._string_list,
            gate_state=self._gate_state,
        )

    def _run_completion_blockers(
        self, process: dict[str, Any], run: dict[str, Any], assignment: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return self._run_completion_policy().blockers(process, run, assignment)

    def _completion_intent_read_service(self) -> CompletionIntentReadService:
        from .composition import build_completion_intent_read_service

        return build_completion_intent_read_service(
            run_path=lambda run_id: self._run_path(run_id),
            intent_path=lambda run_id: self._completion_intent_path(run_id),
            valid_id=lambda value: bool(SAFE_ID_RE.fullmatch(value)),
            load_document=lambda path: self.core.load_yaml_document(path),
            validate=lambda intent, run, assignment, path: (
                self._validate_completion_intent(intent, run, assignment, path)
            ),
        )

    def _completion_intent_path(self, run_id: str) -> Path:
        return self._completion_intent_read_service().path(run_id)

    def _completion_intent_builder(self) -> CompletionIntentBuilder:
        from .composition import build_completion_intent_builder

        return build_completion_intent_builder(
            project_root=self.project_root,
            accumulated_evidence=lambda assignment: self._accumulated_evidence(
                assignment
            ),
            set_task_status=lambda run, assignment_id, status: (
                self._set_run_task_status(run, assignment_id, status)
            ),
            run_path=lambda run_id: self._run_path(run_id),
            assignment_path=lambda assignment_id: self._assignment_path(assignment_id),
            flow_root=lambda: self._flow_root(),
            summary=lambda run, assignment: self._render_summary(run, assignment),
            has_task_index=lambda: (
                self._work_summaries is not None
                and hasattr(self._work_summaries, "render_task_index")
            ),
            task_index=lambda root, run: cast(
                "WorkSummaryRenderer", self._work_summaries
            ).render_task_index(root, run),
            rel=lambda path, root: self.core.rel(path, root),
            intent_path=lambda run_id: self._completion_intent_path(run_id),
            project_id=lambda root: self.core.project_id(root),
            fingerprint=canonical_fingerprint,
        )

    def _build_completion_intent(
        self,
        run: dict[str, Any],
        assignment: dict[str, Any],
        process: dict[str, Any],
        *,
        outcome: str,
        notes: str,
        completed_at: str,
        next_stage_id: str = "",
    ) -> dict[str, Any]:
        return self._completion_intent_builder().build(
            run,
            assignment,
            process,
            outcome=outcome,
            notes=notes,
            completed_at=completed_at,
            next_stage_id=next_stage_id,
        )

    def _load_completion_intent(
        self, run: dict[str, Any], assignment: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        return self._completion_intent_read_service().load(run, assignment)

    def _completion_intent_validation_service(
        self,
    ) -> CompletionIntentValidationService:
        from .composition import build_completion_intent_validation_service

        return build_completion_intent_validation_service(
            project_root=self.project_root,
            fingerprint=canonical_fingerprint,
            terminal_assignment_statuses=lambda: TERMINAL_ASSIGNMENT_STATUSES,
            effective_process=self._effective_process,
            rel=lambda path, root: self.core.rel(path, root),
            run_path=self._run_path,
            assignment_path=self._assignment_path,
            flow_root=self._flow_root,
            has_project_id=lambda: hasattr(self.core, "project_id"),
            project_id=lambda root: self.core.project_id(root),
        )

    def _validate_completion_intent(
        self,
        intent: Any,
        run: dict[str, Any],
        assignment: dict[str, Any],
        journal_path: Path,
    ) -> str | None:
        return self._completion_intent_validation_service().validate(
            intent, run, assignment, journal_path
        )

    def _completion_intent_replay_service(self) -> CompletionIntentReplayService:
        from .composition import build_completion_intent_replay_service

        return build_completion_intent_replay_service(
            assignment_path=lambda assignment_id: self._assignment_path(assignment_id),
            run_path=lambda run_id: self._run_path(run_id),
            flow_root=lambda: self._flow_root(),
            atomic_yaml=lambda path, document: self._atomic_yaml(path, document),
            atomic_text=lambda path, text: self._atomic_text(path, text),
            state=lambda **selectors: self.state(**selectors),
            write_projection=lambda state: self._write_projection(state),
            emit=lambda *args, **kwargs: self._emit(*args, **kwargs),
            intent_path=lambda run_id: self._completion_intent_path(run_id),
        )

    def _replay_completion_intent(
        self,
        intent: dict[str, Any],
        *,
        session_id: str = "",
        remove_intent: bool = True,
    ) -> dict[str, Any]:
        return self._completion_intent_replay_service().replay(
            intent, session_id=session_id, remove_intent=remove_intent
        )

    def _complete_locked(
        self,
        run: dict[str, Any],
        assignment: dict[str, Any],
        process: dict[str, Any],
        *,
        outcome: str,
        notes: str,
        completed_at: str,
    ) -> None:
        run_id = str(run["id"])
        assignment_id = str(assignment["id"])
        assignment["stage_status"] = "completed"
        assignment["status"] = "done"
        assignment["updated_at"] = completed_at
        artifacts = [
            str(item.get("path"))
            for item in self._accumulated_evidence(assignment)
            if isinstance(item, dict) and item.get("path")
        ]
        assignment["result"] = {
            "status": "done",
            "summary": str(
                notes or f"Completed declarative process with outcome {outcome}."
            ),
            "artifacts": sorted(set(artifacts)),
        }
        self._set_run_task_status(run, assignment_id, "done")
        run["status"] = "completed"
        run["updated_at"] = completed_at
        summary_path = self._run_path(run_id).parent / "summary.md"
        handoff_path = self._flow_root() / "handoffs" / "runs" / f"{run_id}-handoff.md"
        summary = self._render_summary(run, assignment)
        handoff = f"# Run Handoff: {run_id}\n\nStatus: `completed`\n\nSummary: `{self.core.rel(summary_path, self.project_root)}`\n"
        run["final_artifacts"] = [
            self.core.rel(summary_path, self.project_root),
            self.core.rel(handoff_path, self.project_root),
        ]
        emitted = (
            run.setdefault("events", {}).setdefault("emitted", [])
            if isinstance(run.setdefault("events", {}), dict)
            else []
        )
        for event_type in [
            "process.stage.completed",
            "process.stage.transitioned",
            "task.completed",
            "assignment.completed",
            "run.completed",
            "run.summary.created",
        ]:
            if isinstance(emitted, list) and event_type not in emitted:
                emitted.append(event_type)
        self._atomic_yaml(self._assignment_path(assignment_id), assignment)
        self._atomic_yaml(self._run_path(run_id), run)
        self._atomic_text(summary_path, summary)
        self._atomic_text(handoff_path, handoff)
        self._write_task_index(run)

    def _completion_document_service(self) -> CompletionDocumentService:
        from .composition import build_completion_document_service

        return build_completion_document_service(
            project_root=self.project_root,
            run_path=lambda run_id: self._run_path(run_id),
            has_task_index=lambda: (
                self._work_summaries is not None
                and hasattr(self._work_summaries, "render_task_index")
            ),
            task_index=lambda root, run: cast(
                "WorkSummaryRenderer", self._work_summaries
            ).render_task_index(root, run),
            atomic_text=lambda path, text: self._atomic_text(path, text),
        )

    def _render_summary(self, run: dict[str, Any], assignment: dict[str, Any]) -> str:
        return self._completion_document_service().summary(run, assignment)

    def _contract_validation(self, assignment: dict[str, Any]) -> dict[str, Any]:
        return self._context_reader().validation(assignment)

    def _context_reader(self) -> WorkContextReadPort:
        if self.context is not None:
            return self.context
        from .composition import build_work_context_read_service

        return build_work_context_read_service(self.project_root)

    def _write_capsule(
        self, run: dict[str, Any], assignment: dict[str, Any], pin: dict[str, Any]
    ) -> tuple[str, str]:
        from .composition import build_assignment_capsule_publisher

        return build_assignment_capsule_publisher(self, stable_ids=_stable_ids).publish(
            run, assignment, pin
        )

    def _write_projection(self, state: dict[str, Any]) -> None:
        path = (
            self._flow_root()
            / "artifacts"
            / "projections"
            / "process-execution-state.json"
        )
        payload = {
            "schema_version": 1,
            "kind": "process-execution-state",
            "generated_at": self._clock(),
            "source": {"authority": "run+assignment+pinned-process"},
            "state": state,
        }
        self._atomic_text(
            path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def _write_task_index(self, run: dict[str, Any]) -> None:
        self._completion_document_service().write_task_index(run)

    def _work_event_publisher(self) -> WorkEventPublisher:
        from .composition import build_work_event_publisher

        return build_work_event_publisher(
            project_root=self.project_root,
            has_emitter=lambda: self._process_events is not None,
            emitter=lambda: (
                cast("ProcessEventRecorder", self._process_events).emit_process_event
            ),
        )

    def _emit(
        self,
        event_type: str,
        run: dict[str, Any],
        assignment: dict[str, Any],
        stage_id: str,
        *,
        outcome: str,
        previous_stage_id: str = "",
        next_stage_id: str = "",
        blockers: list[dict[str, Any]] | None = None,
        event_id: str | None = None,
    ) -> None:
        self._work_event_publisher().publish(
            event_type,
            run,
            assignment,
            stage_id,
            outcome=outcome,
            previous_stage_id=previous_stage_id,
            next_stage_id=next_stage_id,
            blockers=blockers,
            event_id=event_id,
        )

    @contextlib.contextmanager
    def _run_lock(self, run_id: str) -> Iterator[None]:
        if hasattr(self.core, "registry_file_lock"):
            with self.core.registry_file_lock(self._run_path(run_id)):
                yield
        else:
            yield

    def _set_run_task_status(
        self, run: dict[str, Any], assignment_id: str, status: str
    ) -> None:
        self._run_completion_policy().set_task_status(run, assignment_id, status)

    def _work_document_publisher(self) -> WorkDocumentPublisher:
        from .composition import build_work_document_publisher

        return build_work_document_publisher(
            text_writer=lambda: self._atomic_text,
            yaml_formatter=lambda: _canonical_dump_yaml,
        )

    def _atomic_yaml(self, path: Path, value: dict[str, Any]) -> None:
        self._work_document_publisher().write_yaml(path, value)

    def _atomic_text(self, path: Path, content: str) -> None:
        self._work_document_publisher().write_text(path, content)

    def _work_documents(self) -> YamlDocumentReader:
        return YamlDocumentReader(_parse_simple_yaml)

    def _load_run(self, run_id: str) -> dict[str, Any]:
        if self.records is not None:
            return self.records.load_run(self._validated_id(run_id, "run"))
        return self._work_documents().load(self._run_path(run_id))

    def _load_assignment(self, assignment_id: str) -> dict[str, Any]:
        if self.records is not None:
            return self.records.load_assignment(
                self._validated_id(assignment_id, "assignment")
            )
        return self._work_documents().load(self._assignment_path(assignment_id))

    def _run_path(self, run_id: str) -> Path:
        return (
            self._flow_root() / "runs" / self._validated_id(run_id, "run") / "run.yaml"
        )

    def _assignment_path(self, assignment_id: str) -> Path:
        return (
            self._flow_root()
            / "assignments"
            / f"{self._validated_id(assignment_id, 'assignment')}.yaml"
        )

    def _validated_id(self, value: str, kind: str) -> str:
        identifier = str(value or "")
        if not SAFE_ID_RE.fullmatch(identifier):
            raise ValueError(f"unsafe {kind} id: {identifier!r}")
        return identifier

    def _flow_root(self) -> Path:
        return self.project_root / ".pf"

    def _unique_id(self, root: Path, seed: str) -> str:
        base = "-".join(str(seed or "work").lower().split())[:72].strip("-") or "work"
        candidate = base
        index = 2
        while (root / candidate).exists() or (root / f"{candidate}.yaml").exists():
            suffix = f"-{index}"
            candidate = base[: 72 - len(suffix)] + suffix
            index += 1
        return candidate

    def _sha256_file(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _string_list(self, value: Any) -> list[str]:
        return (
            [str(item) for item in value if str(item)]
            if isinstance(value, list)
            else []
        )

    @contextlib.contextmanager
    def _work_write_admission(
        self, *, requires_storage: bool = True, starting: bool = False
    ) -> Iterator[dict[str, Any] | None]:
        from .executions.model import ExecutionError
        from .project.coordination_state import ProjectCoordinationStateService
        from .work.start_access import admitted_start
        from .work.start_intent import StartIntentError

        coordination = ProjectCoordinationStateService()
        owner, refusal = coordination.work_write_route(
            self.project_root, self.workplace_root, None
        )
        blocker = self._admission_refusal(refusal) if refusal else None
        if blocker is None and requires_storage:
            blocker = self._storage_write_blocker(check_only_legacy=True)
        if blocker is not None:
            yield blocker
            return
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(
                    admitted_start(
                        self.project_root, self.workplace_root, coordination, owner
                    )
                    if starting
                    else coordination.mutation_admission(
                        self.project_root, self.workplace_root
                    )
                )
            except (ExecutionError, StartIntentError) as error:
                yield self._admission_refusal(error.code)
                return
            _, refusal = coordination.work_write_route(
                self.project_root, self.workplace_root, owner
            )
            blocker = self._admission_refusal(refusal) if refusal else None
            if blocker is None and requires_storage:
                blocker = self._storage_write_blocker()
            yield blocker

    def _storage_write_blocker(
        self, *, check_only_legacy: bool = False
    ) -> dict[str, Any] | None:
        from .configuration import ConfigurationError
        from .database import DatabaseError
        from .executions.model import ExecutionError
        from .maintenance.contracts import MaintenanceError
        from .maintenance.first_write import (
            ensure_execution_storage_ready,
            preflight_existing_execution_storage,
        )
        from .maintenance.remediation import storage_remediation

        try:
            if check_only_legacy:
                preflight_existing_execution_storage(
                    self.project_root, self.workplace_root
                )
            else:
                ensure_execution_storage_ready(self.project_root, self.workplace_root)
        except (
            ConfigurationError,
            DatabaseError,
            ExecutionError,
            MaintenanceError,
        ) as error:
            kind = (
                "executions"
                if error.code == "storage_migration_required"
                else "unknown"
            )
            return self._admission_refusal(
                error.code,
                **storage_remediation(
                    error.code,
                    scope="project",
                    kind=kind,
                    optional_bindings=("workplace_root",),
                ),
            )
        return None

    def _admission_refusal(self, reason: str, **details: Any) -> dict[str, Any]:
        from .diagnostics import refuse_project_write

        refuse_project_write()
        return self._blocked(reason, project_write_allowed=False, **details)

    def _blocked(
        self, reason: str, *, action: str = "blocked", **extra: Any
    ) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": "pf.work.execution",
            "action": action,
            "reason": reason,
            **extra,
        }

    def _complete_transition(self, **parameters: Any) -> dict[str, Any]:
        return self.transition(**parameters, _completion_only=True)

    def _completion_request_service(self) -> WorkCompletionRequestService:
        from .composition import build_work_completion_request_service

        return build_work_completion_request_service(
            work_selector=lambda: self._select_work,
            blocked_result=lambda: self._blocked,
            process_reader=lambda: self._effective_process,
            outcomes_reader=lambda: normalized_outcomes,
            state_reader=lambda: self.state,
            run_blockers=lambda: self._run_completion_blockers,
            intent_reader=lambda: self._load_completion_intent,
            completion_readiness=lambda: self.can_complete,
            transition=lambda: self._complete_transition,
        )
