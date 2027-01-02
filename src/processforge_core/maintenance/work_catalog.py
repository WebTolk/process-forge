"""Translate one complete, frozen project catalog into the existing B3 write model."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from ..process_execution import (
    ACTIVE_ASSIGNMENT_STATUSES,
    ACTIVE_RUN_STATUSES,
    TERMINAL_ASSIGNMENT_STATUSES,
    TERMINAL_RUN_STATUSES,
    canonical_fingerprint,
)
from ..work.artifact_pins import artifact_pins
from ..work.artifact_references import artifact_references
from ..work.cancellation_replay import cancellation_result
from ..work.import_artifacts import ArtifactGroup, ArtifactRef
from ..work.import_bindings import SessionSelection
from ..work.import_continuations import ContinuationRecord
from ..work.import_records import FullRecord, decode_document, encode_document
from ..work.import_store import CatalogImport
from ..work.mutation_codec import document, encode
from ..work.mutation_model import (
    EntityAfter,
    EntityEdit,
    EntityKey,
    MemberChange,
    StoreBinding,
)
from ..work.pinned_state import WorkLink
from ..work.start_index import publications
from ..work.start_intent import valid_identifier
from ..work.start_witness import DIRECTORY, FILENAMES, Copies
from .contracts import JsonObject, MaintenanceError
from .execution_migration import _digest
from .import_checks import mapping
from .journal_scan import execution_json
from .work_evidence import frozen_contract
from .work_handoffs import prepare_handoffs
from .work_inventory import BINDING, CAPSULES, STORE, WorkInventory

_TASK = ACTIVE_ASSIGNMENT_STATUSES | TERMINAL_ASSIGNMENT_STATUSES
_RUN = ACTIVE_RUN_STATUSES | TERMINAL_RUN_STATUSES
_PIN = (
    "process_id",
    "process_version",
    "process_fingerprint",
    "snapshot_id",
    "snapshot_checksum",
)
_METADATA = ("id", "status", "objective", "process", "created_at", "updated_at")
_RUN_DOCUMENTS = {
    "start-intent.json",
    "start-applied.json",
    "start-failure.json",
    # Orchestration artifacts stay in the frozen file set, never in the grant.
    "orchestrator-plan.yaml",
    "orchestrator-shell-plan.normalized.yaml",
    "config-resolution-report.yaml",
}


def _require(ok: object) -> None:
    if not ok:
        raise MaintenanceError("work_import_invalid_catalog")


def _version(data: JsonObject) -> None:
    _require(type(data["schema_version"]) is int and data["schema_version"] == 1)


def _same_pin(original: JsonObject, current: JsonObject) -> bool:
    """Keep scalar types inside the pinned definition distinct across publications."""
    return encode_document(original["process_execution"]) == encode_document(
        current["process_execution"]
    )


def _check_failure(raw: bytes, start: JsonObject) -> None:
    """Keep earlier diagnostics only for this exact, independently applied start."""
    failure = execution_json(raw)
    _version(failure)
    _require(
        failure["run_id"] == start["run"]["id"]
        and failure["assignment_id"] == start["assignment"]["id"]
        and failure["checksum"] == start["checksum"]
        and isinstance(failure["phase"], str)
        and bool(failure["phase"].strip())
        and type(failure["code"]) in (str, int)
    )


def _edit(
    key: EntityKey, data: JsonObject, path: str, raw: bytes, metadata: JsonObject
) -> EntityEdit:
    # Preserve the installer assignment's logical Run in history, even when it
    # has no physical membership. Source YAML stays in the checked file set.
    history = {"path": path, "sha256": _digest(raw), "run_id": data.get("run_id")}
    when = data.get("updated_at", data.get("created_at", ""))
    if not isinstance(when, str):
        raise MaintenanceError("work_import_invalid_catalog")
    order = key.entity_id if key.kind == "run" else PurePosixPath(path).name
    return EntityEdit(EntityAfter(key, encode(metadata), order), encode(history), when)


def _metadata(data: JsonObject, *, assignment: bool = False) -> JsonObject:
    result = {key: data[key] for key in _METADATA if key in data}
    process = result.get("process")
    if assignment and isinstance(process, dict):
        # A legacy declaration supplies a display ID, never an execution pin.
        _require(
            "process_execution" not in data
            and valid_identifier(process.get("id"))
            and isinstance(process.get("version"), str)
        )
        result["process"] = process["id"]
    _require(all(isinstance(value, str) for value in result.values()))
    if "process_execution" in data:
        pin = data["process_execution"]
        result["pin"] = {key: pin[key] for key in _PIN}
    return result


class WorkCatalog:
    """Own transient joins between documents for a single frozen scan."""

    def __init__(self, project: Path, binding: StoreBinding, source: WorkInventory):
        """Keep all mutable parsing state local to the admitted operation."""
        self.project = project
        self.binding = binding
        self.source = source
        self.files = source.documents
        self.runs: dict[str, JsonObject] = {}
        self.tasks: dict[str, JsonObject] = {}
        self.links: dict[str, JsonObject] = {}
        self.pins: dict[str, tuple[ArtifactRef, ...]] = {}
        self.number_text: dict[EntityKey, dict[tuple[str, ...], str]] = {}
        self.edits: list[EntityEdit] = []
        self.members: list[MemberChange] = []

    def prepare(self, descriptor: str) -> CatalogImport:
        """Refuse incomplete publications and mismatched links before SQL."""
        self._identity()
        self._records()
        self._runs()
        self._assignments()
        continuations, selections = self._continuations()
        records: list[FullRecord] = []
        artifacts: list[ArtifactGroup] = []
        for edit in self.edits:
            key = edit.after.key
            document(
                edit.after.payload, key.kind, key.entity_id, self.binding.project_id
            )
            if key.kind != "continuation":
                source = self.runs if key.kind == "run" else self.tasks
                data = source[key.entity_id]
                record = FullRecord.prepare(key, data)
                records.append(record)
                refs = artifact_references(
                    key.kind, data, number_text=self.number_text.pop(key)
                )
                if key.kind == "assignment":
                    refs += self.pins.get(key.entity_id, ())
                artifacts.append(
                    ArtifactGroup(key.kind, key.entity_id, record.body_hash, refs)
                )
        handoffs = prepare_handoffs(self.files, self.runs, self.binding.project_id)
        for pair in handoffs:
            refs = artifact_references("handoff", decode_document(pair.body))
            artifacts.append(
                ArtifactGroup("handoff", pair.handoff_id, pair.body_hash, refs)
            )
        return CatalogImport(
            descriptor,
            self.source.fingerprint,
            tuple(self.edits),
            tuple(self.members),
            tuple(records),
            continuations,
            selections,
            handoffs,
            tuple(artifacts),
        )

    def _identity(self) -> None:
        project_id = self.binding.project_id
        _require(
            mapping(self.files["process-forge.yaml"])["project"]["id"] == project_id
        )
        binding = execution_json(self.files[BINDING])
        _version(binding)
        _require(
            binding
            == {
                "schema_version": 1,
                "project_id": project_id,
                "store_id": self.binding.store_id,
                "profile_id": "project_main",
                "target_relative_path": STORE,
            }
        )
        flow = self.project / ".pf"
        copies = Copies.read(flow, project_id)
        if (copies.head and not copies.matches(())) or publications(
            flow, project_id, audit=True
        ).pending:
            raise MaintenanceError("work_import_pending_start")

    def _records(self) -> None:
        for name, raw in self.files.items():
            path = PurePosixPath(name)
            if name.endswith(".lock.guard"):
                continue
            if name.startswith("assignments/"):
                numbers: dict[tuple[str, ...], str] = {}
                assignment = mapping(raw, number_text=numbers)
                _version(assignment)
                task = assignment["id"]
                _require(valid_identifier(task) and name == f"assignments/{task}.yaml")
                _require(assignment["status"] in _TASK)
                _require(
                    assignment.get("project_id", self.binding.project_id)
                    == self.binding.project_id
                )
                self.tasks[task] = assignment
                self.number_text[EntityKey("assignment", task)] = numbers
            elif name.startswith("runs/"):
                parent = path.parent.name
                if parent == DIRECTORY:
                    _require(path.name in FILENAMES)
                    execution_json(raw)
                elif path.name == "run.yaml":
                    numbers = {}
                    run = mapping(raw, number_text=numbers)
                    _version(run)
                    _require(run["id"] == parent and run["status"] in _RUN)
                    _require(
                        run.get("project_id", self.binding.project_id)
                        == self.binding.project_id
                    )
                    self.runs[parent] = run
                    self.number_text[EntityKey("run", parent)] = numbers
                elif path.name == "completion-intent.yaml":
                    raise MaintenanceError("work_import_pending_completion")
                elif path.name.startswith("cancellation-"):
                    stem = path.name.removeprefix("cancellation-")
                    task = stem.removesuffix(".applied.json").removesuffix(".yaml")
                    _require(valid_identifier(task))
                    _require(stem in {task + ".applied.json", task + ".yaml"})
                elif path.name not in _RUN_DOCUMENTS:
                    _require(path.suffix == ".md")

    def _runs(self) -> None:
        for run_id, run in sorted(self.runs.items()):
            prefix = f"runs/{run_id}/"
            name = prefix + "run.yaml"
            tasks = run["tasks"]
            _require(isinstance(tasks, list))
            for ordinal, entry in enumerate(tasks):
                task = entry["id"]
                _require(
                    self.tasks[task]["run_id"] == run_id
                    and entry.get("run_id", run_id) == run_id
                    and entry.get("assignment", f".pf/assignments/{task}.yaml")
                    == f".pf/assignments/{task}.yaml"
                    and entry["status"] in _TASK
                )
                self.members.append(MemberChange(run_id, ordinal, encode(entry)))
            failure = self.files.get(prefix + "start-failure.json")
            if "process_execution" in run:
                start = execution_json(self.files[prefix + "start-intent.json"])
                applied = execution_json(self.files[prefix + "start-applied.json"])
                _version(start)
                _version(applied)
                if failure is not None:
                    _check_failure(failure, start)
                initial = start["assignment"]
                task = self.tasks[initial["id"]]
                pin = run["process_execution"]
                _require(
                    task["run_id"] == run_id
                    and task.get("session") == initial.get("session")
                    and _same_pin(initial, task)
                    and _same_pin(start["run"], run)
                    and pin["definition"]["id"] == pin["process_id"]
                    and pin["definition"]["version"] == pin["process_version"]
                )
            else:
                _require(
                    failure is None and prefix + "start-intent.json" not in self.files
                )
            self.edits.append(
                _edit(
                    EntityKey("run", run_id),
                    run,
                    name,
                    self.files[name],
                    _metadata(run),
                )
            )

    def _assignments(self) -> None:
        linked = {entry["id"] for run in self.runs.values() for entry in run["tasks"]}
        capsules = set()
        for task, assignment in sorted(self.tasks.items()):
            name = f"assignments/{task}.yaml"
            capsule = f"{CAPSULES}/{task}.capsule.yaml"
            raw = self.files.get(capsule)
            metadata = _metadata(assignment, assignment=True)
            run_id = assignment["run_id"]
            if task in linked:
                metadata["run_id"] = run_id
            else:
                _require(
                    task == "first-assignment"
                    and run_id == f"project-onboarding-{self.binding.project_id}"
                    and run_id not in self.runs
                    and metadata["process"] == "project-onboarding"
                    and "pin" not in metadata
                )
            if "context_id" in assignment:
                _require(isinstance(assignment["context_id"], str))
                metadata["context_id"] = assignment["context_id"]
            if "session" in assignment:
                metadata["session"] = assignment["session"]
            if raw is not None:
                capsules.add(capsule)
                data = mapping(raw)
                _require(data["capsule"]["assignment_id"] == task)
                if "pin" in metadata:
                    self._bind(assignment, data, _digest(raw), metadata)
                else:
                    # Compatibility worker capsules stay file-only.
                    _require(not data.get("process_execution"))
                    _require(
                        (data.get("execution_contract") or {})
                        .get("identity", {})
                        .get("kind")
                        != "work"
                    )
            else:
                _require("pin" not in metadata)
            self.edits.append(
                _edit(
                    EntityKey("assignment", task),
                    assignment,
                    name,
                    self.files[name],
                    metadata,
                )
            )
        for path in self.files:
            if path.startswith(CAPSULES + "/") and not path.endswith(".lock.guard"):
                _require(path in capsules)
            if path.startswith("runs/") and PurePosixPath(path).name.startswith(
                "cancellation-"
            ):
                self._cancellation(path)

    def _bind(
        self, task: JsonObject, capsule: JsonObject, checksum: str, metadata: JsonObject
    ) -> None:
        run = self.runs[task["run_id"]]
        contract = frozen_contract(
            self.project, self.binding.project_id, run, task, capsule, checksum
        )
        if contract is None:
            raise MaintenanceError("work_import_contract_mismatch")
        self.pins[task["id"]] = artifact_pins(contract)
        identity = contract["identity"]
        stages = run["process_execution"]["definition"]["stages"]
        _require(
            task.get("context_id", identity["context_id"]) == identity["context_id"]
            and task["stage"] in {stage["id"] for stage in stages}
            and task["stage_status"] in {"in_progress", "completed", "blocked"}
        )
        if task["status"] == "cancelled":
            record = f"runs/{run['id']}/cancellation-{task['id']}.yaml"
            _require(record in self.files)
        metadata["context_id"] = identity["context_id"]
        metadata["pin"].update(
            stage=task["stage"],
            stage_status=task["stage_status"],
            capsule_checksum=checksum,
        )
        self.links[task["id"]] = {
            "project_id": self.binding.project_id,
            "run_id": task["run_id"],
            "assignment_id": task["id"],
            "context_id": identity["context_id"],
            "capsule_checksum": checksum,
        }

    def _cancellation(self, name: str) -> None:
        if name.endswith(".applied.json"):
            _require(name.removesuffix(".applied.json") + ".yaml" in self.files)
            return
        numbers: dict[tuple[str, ...], str] = {}
        intent = mapping(self.files[name], number_text=numbers)
        _version(intent)
        run_id = PurePosixPath(name).parent.name
        task = intent["work"]["assignment_id"]
        receipt = self.files.get(name.removesuffix(".yaml") + ".applied.json")
        if receipt is None:
            raise MaintenanceError("work_import_pending_cancellation")
        checksum = intent.pop("checksum")
        assignment = self.tasks[task]
        run = self.runs[run_id]
        previous = intent["before_assignment"]
        before = intent["before_run"]
        _require(
            name == f"runs/{run_id}/cancellation-{task}.yaml"
            and intent["kind"] == "pf.work.cancellation"
            and canonical_fingerprint(intent) == checksum
            and execution_json(receipt) == {"status": "applied", "checksum": checksum}
            and self.links[task] == intent["work"]
            and before["id"] == previous["run_id"] == assignment["run_id"] == run_id
            and previous["id"] == task
            and _same_pin(previous, assignment)
            and _same_pin(before, run)
            and assignment["status"] == "cancelled"
            and isinstance(intent["evidence"], list)
            and canonical_fingerprint(assignment["result"])
            == canonical_fingerprint(cancellation_result(intent))
        )
        # Typed equality fixes the list and its order, but plain YAML paths
        # such as 42 and 052 can still decode to the same integer.
        result_numbers = self.number_text[EntityKey("assignment", task)]
        for index in range(len(intent["evidence"])):
            _require(
                numbers.get(("evidence", str(index)))
                == result_numbers.get(("result", "artifacts", str(index)))
            )
        # An applied cancellation explicitly publishes the member status
        # and closes a Run with no remaining work.
        _require(
            [entry["status"] for entry in run["tasks"] if entry["id"] == task]
            == ["cancelled"]
        )
        if all(
            entry["id"] == task or entry["status"] in TERMINAL_ASSIGNMENT_STATUSES
            for entry in before["tasks"]
        ):
            _require(run["status"] == "cancelled")

    def _continuations(
        self,
    ) -> tuple[tuple[ContinuationRecord, ...], tuple[SessionSelection, ...]]:
        records: list[ContinuationRecord] = []
        resumed: dict[str, WorkLink] = {}
        selections: list[SessionSelection] = []
        for name, raw in sorted(self.files.items()):
            if not name.startswith("continuations/") or name.endswith(".lock.guard"):
                continue
            record = mapping(raw)
            if name.startswith("continuations/selections/"):
                selection = SessionSelection.prepare(record)
                _require(
                    name == f"continuations/selections/{selection.binding_id}.yaml"
                )
                selections.append(selection)
                continue
            ident = record["id"]
            _require(valid_identifier(ident) and name == f"continuations/{ident}.yaml")
            key = EntityKey("continuation", ident)
            frozen = ContinuationRecord.prepare(key, record)
            records.append(frozen)
            if frozen.schema_version == 1:
                continue
            link = record["work"]
            _require(link == self.links[link["assignment_id"]])
            if record["status"] == "resumed":
                resumed[ident] = WorkLink(**link)
            metadata = {
                k: record[k] for k in ("id", "status", "schema_version", "work")
            }
            self.edits.append(_edit(key, record, name, raw, metadata))
        # A selection can be published before the resumed marker. Only the
        # original owner may finish that operation before freezing the kit.
        for selection in selections:
            _require(selection.work == resumed[selection.continuation_id])
        return tuple(records), tuple(selections)
