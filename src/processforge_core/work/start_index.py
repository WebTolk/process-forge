"""Reconcile pending Work starts against their authoritative records."""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .paths import WorkPaths
from .start_intent import (
    StartIntentError,
    applied,
    applied_path,
    intent_path,
    present,
    read_record,
    validate,
)
from .start_witness import DIRECTORY, Copies, Witness

_PENDING = "work_start_publication_pending"


def _require_free(flow: Path, entry: Witness) -> None:
    """A missing unconfirmed intent is safe only before any publication."""
    folder = flow / "runs" / entry.run_id
    try:
        if present(folder, directory=True) and any(folder.iterdir()):
            raise StartIntentError("work_start_concurrent_change")
    except OSError as error:
        raise StartIntentError() from error
    if present(flow / "assignments" / f"{entry.assignment_id}.yaml") or present(
        flow / "contexts/assignment-capsules" / f"{entry.assignment_id}.capsule.yaml"
    ):
        raise StartIntentError("work_start_concurrent_change")


def _pending(
    path: Path, project_id: str, witness: Witness | None
) -> dict[str, Any] | None:
    if not present(intent_path(path)):
        if (witness and witness.phase == "pending") or present(applied_path(path)):
            raise StartIntentError("work_start_intent_missing")
        if witness:
            _require_free(path.parents[2], witness)
        return None
    intent = read_record(intent_path(path))
    validate(intent, path, project_id)
    if witness and witness != Witness.from_intent(intent, witness.phase):
        raise StartIntentError()
    return None if applied(intent, path) else intent


def selected_pending(path: Path, project_id: str) -> dict[str, Any] | None:
    """Validate a single Run even when its intent has disappeared."""
    copies = Copies.read(path.parents[2], project_id)
    present(path.parent, directory=True)
    entry = next((w for w in copies.entries if w.run_id == path.parent.name), None)
    return _pending(path, project_id, entry)


def _history(runs: Path) -> set[str]:
    """Enumerate primary locations only during adoption or explicit audit."""
    if not present(runs, directory=True):
        return set()
    result = set()
    try:
        for folder in runs.iterdir():
            if folder.name == DIRECTORY:
                continue
            try:
                info = folder.lstat()
            except FileNotFoundError:
                # A transient lock or staging file can vanish during observation.
                continue
            if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0)):
                raise StartIntentError()
            if stat.S_ISDIR(info.st_mode):
                result.add(folder.name)
    except OSError as error:
        raise StartIntentError() from error
    return result


@dataclass(frozen=True)
class Publications:
    """Validated pending records observed under the shared start key."""

    copies: Copies
    pending: tuple[dict[str, Any], ...]
    inspected: int

    @property
    def entries(self) -> tuple[Witness, ...]:
        """Retain exactly those primary records which still lack a receipt."""
        return tuple(Witness.from_intent(item) for item in self.pending)

    @property
    def reserved(self) -> tuple[Witness, ...]:
        """Protect both IDs even if a crash preceded the first intent write."""
        # A fresh start or explicit audit may replace an empty reservation
        # after _require_free. Other writers cannot retire it implicitly.
        preparing = (w for w in self.copies.entries if w.phase == "preparing")
        return (*self.entries, *preparing)

    def select(self, objective: str) -> dict[str, Any] | None:
        """Resolve ambiguity before comparing the caller's other parameters."""
        matches = [item for item in self.pending if item["objective"] == objective]
        if len(matches) > 1:
            raise StartIntentError("work_start_ambiguous")
        if matches:
            return matches[0]
        if self.pending:
            raise StartIntentError(_PENDING)
        return None

    def check_free(self, run_id: str, assignment_id: str) -> None:
        """Reject a conflicting writer even before the first YAML exists."""
        if any(
            entry.run_id == run_id or entry.assignment_id == assignment_id
            for entry in self.reserved
        ):
            raise StartIntentError(_PENDING)

    def check_plan_output(self, output: Path) -> None:
        """Check the selected destination independently of the plan's Run ID."""
        target = output.resolve()
        directory = self.copies.directory.resolve()
        if target.is_relative_to(directory):
            raise StartIntentError("work_start_index_invalid")
        flow = directory.parents[1]
        for entry in self.reserved:
            if (
                target.is_relative_to(flow / "runs" / entry.run_id)
                or target == flow / "assignments" / f"{entry.assignment_id}.yaml"
                or target
                == flow
                / "contexts/assignment-capsules"
                / f"{entry.assignment_id}.capsule.yaml"
            ):
                raise StartIntentError(_PENDING)

    def check_assignment(
        self, assignment: dict[str, Any], task_id: str, *, run_id: str = ""
    ) -> str:
        """Check the actual loaded identity as well as the requested key."""
        owner = WorkPaths.run_key(str(assignment.get("run_id") or "run"))
        self.check_free(owner, task_id)
        if assignment.get("id") != task_id or (run_id and owner != run_id):
            raise StartIntentError("work_start_concurrent_change")
        return owner

    def check_request(self, intent: dict[str, Any], *, new: bool) -> None:
        """Allow only an exact retry or a genuinely unoccupied new pair."""
        selected = self.select(intent["objective"])
        entry = Witness.from_intent(intent)
        flow = self.copies.directory.parents[1]
        if selected is not None:
            if selected != intent:
                raise StartIntentError("work_start_concurrent_change")
            return
        path = flow / "runs" / entry.run_id / "run.yaml"
        if present(path.parent, directory=True) and present(intent_path(path)):
            other = _pending(path, self.copies.project_id, None)
            if other is None and read_record(intent_path(path)) == intent:
                raise StartIntentError("work_start_already_applied")
            raise StartIntentError("work_start_concurrent_change")
        if not new:
            raise StartIntentError("work_start_intent_missing")
        _require_free(flow, entry)

    def reserve(self, intent: dict[str, Any]) -> Copies:
        """Keep two witnesses before writing the first authoritative file."""
        if self.pending:
            return self.copies.replace(self.entries)
        return self.copies.replace((Witness.from_intent(intent, "preparing"),))

    def audit(self, *, apply: bool) -> dict[str, Any]:
        """Describe or apply an already fully validated comparison."""
        entries = self.entries
        changed = not self.copies.matches(entries)
        if changed and apply:
            self.copies.replace(entries)
        return {
            "schema_version": 1,
            "kind": "pf.work.start-publications",
            "action": "applied" if changed and apply else "checked",
            "status": "ready" if apply or not changed else "apply_required",
            "format": "indexed" if apply or self.copies.head else "legacy",
            "inspected": self.inspected,
            "pending": len(entries),
            "changed": changed and apply,
        }


def publications(flow: Path, project_id: str, *, audit: bool = False) -> Publications:
    """Read both witnesses and only unresolved pairs in ordinary indexed use."""
    copies = Copies.read(flow, project_id, audit=audit)
    witnesses = {entry.run_id: entry for entry in copies.entries}
    runs = flow / "runs"
    names = set(witnesses)
    if audit or not copies.head:
        names.update(_history(runs))
    records = []
    assignment_ids = set()
    for name in sorted(names):
        folder = runs / name
        present(folder, directory=True)
        intent = _pending(folder / "run.yaml", project_id, witnesses.get(name))
        if intent is not None:
            assignment_id = intent["assignment"]["id"]
            if assignment_id in assignment_ids:
                raise StartIntentError("work_start_index_invalid")
            assignment_ids.add(assignment_id)
            records.append(intent)
    return Publications(copies, tuple(records), len(names))
