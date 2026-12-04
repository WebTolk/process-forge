"""Explicit legacy Work start inspection and import. Never used on the ready path."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

import yaml

from ..maintenance.storage_migration import _safe
from .creation_scope import verified_handoff
from .reservation_paths import declared_paths
from .scope_conflicts import ScopeConflictService
from .start_intent import StartIntentError, applied, read_record, validate


def legacy_publications(
    flow: Path, project_id: str
) -> Iterator[tuple[dict[str, Any], bool, bool]]:
    runs = _safe(flow / "runs")
    if not runs.exists():
        return
    for directory in sorted(runs.iterdir()):
        if directory.name == ".work-start-storage":
            continue
        if directory.is_symlink():
            raise StartIntentError()
        if not directory.is_dir():
            continue
        _safe(directory)
        path = directory / "start-intent.json"
        if not path.exists():
            if path.is_symlink() or (directory / "start-applied.json").exists():
                raise StartIntentError()
            continue
        _safe(path)
        run_path = _safe(path.with_name("run.yaml"))
        _safe(path.with_name("start-applied.json"))
        intent = read_record(path)
        validate(intent, run_path, project_id)
        finished = applied(intent, run_path)
        released = False
        if finished:
            assignment = intent["assignment"]
            target = _safe(flow / "assignments" / (assignment["id"] + ".yaml"))
            if (
                target.is_symlink()
                or not target.is_file()
                or run_path.is_symlink()
                or not run_path.is_file()
            ):
                raise StartIntentError()
            try:
                current = yaml.safe_load(target.read_bytes())
                current_run = yaml.safe_load(run_path.read_bytes())
                capsule_path = _safe(
                    flow
                    / "contexts/assignment-capsules"
                    / (assignment["id"] + ".capsule.yaml")
                )
                with capsule_path.open("rb") as capsule:
                    expected = intent["capsule_text"].encode()
                    if capsule.read(len(expected) + 1) != expected:
                        raise StartIntentError()
                if (
                    current_run["id"] != intent["run"]["id"]
                    or current_run["process_execution"]["assignment_capsule_checksum"]
                    != assignment["process_execution"]["assignment_capsule_checksum"]
                ):
                    raise StartIntentError()
                if declared_paths(flow.parent, current) != declared_paths(
                    flow.parent, assignment
                ):
                    raise StartIntentError("work_start_concurrent_change")
                if (
                    current["id"],
                    current["run_id"],
                    current["process_execution"]["assignment_capsule_checksum"],
                ) != (
                    assignment["id"],
                    intent["run"]["id"],
                    assignment["process_execution"]["assignment_capsule_checksum"],
                ):
                    raise StartIntentError()
                if current["status"] in {"done", "completed", "cancelled", "failed"}:
                    released = not (
                        path.parent / "completion-intent.yaml"
                    ).exists() and all(
                        pending.with_suffix(".applied.json").is_file()
                        for pending in path.parent.glob("cancellation-*.yaml")
                    )
            except (OSError, KeyError, TypeError, yaml.YAMLError) as error:
                raise StartIntentError() from error
        yield intent, finished, released


def imported_owners(
    project: Path,
    flow: Path,
    project_id: str,
    *,
    retire_standalone: Callable[[dict[str, Any]], None],
) -> Iterator[tuple[dict[str, Any], bool, bool]]:
    """Resolve signed transfers before admitting any legacy owner, regardless of run names."""
    entries = {}
    for item in legacy_publications(flow, project_id):
        key = item[0]["assignment"]["id"]
        if key in entries:
            raise StartIntentError("work_start_concurrent_change")
        entries[key] = item
    transfers: dict[str, set[str]] = {}
    matcher = ScopeConflictService(project, project_reservations=True)
    for successor, (intent, _, _) in entries.items():
        assignment = intent["assignment"]
        coordination = assignment.get("coordination_requirements") or {}
        if not coordination.get("scope_handoff"):
            continue
        predecessor = verified_handoff(
            project,
            assignment,
            project_id,
            lambda key: flow / "contexts/assignment-capsules" / (key + ".capsule.yaml"),
        )
        if not predecessor:
            raise StartIntentError("predecessor_changed")
        selector = coordination["scope_predecessor"]
        if predecessor in entries:
            prior, applied, _ = entries[predecessor]
            prior_assignment = prior["assignment"]
            if not applied or prior["run"]["id"] != selector["run_id"]:
                raise StartIntentError("predecessor_changed")
        else:
            path = _safe(flow / "assignments" / (predecessor + ".yaml"))
            try:
                prior_assignment = yaml.safe_load(path.read_bytes())
            except (OSError, yaml.YAMLError) as error:
                raise StartIntentError("predecessor_changed") from error
            if (
                not isinstance(prior_assignment, dict)
                or prior_assignment.get("id") != predecessor
                or prior_assignment.get("run_id") != selector["run_id"]
            ):
                raise StartIntentError("predecessor_changed")
            pin = prior_assignment.get("process_execution", {})
            if (
                not isinstance(pin, dict)
                or pin.get("assignment_capsule_checksum", selector["capsule_checksum"])
                != selector["capsule_checksum"]
            ):
                raise StartIntentError("predecessor_changed")
        if matcher.conflicts(
            successor,
            declared_paths(project, assignment),
            predecessor,
            declared_paths(project, prior_assignment),
        ):
            transfers.setdefault(predecessor, set()).add(successor)
            if predecessor not in entries:
                retire_standalone(prior_assignment)
    try:
        TopologicalSorter(transfers).prepare()
    except CycleError as error:
        raise StartIntentError("predecessor_changed") from error
    for key, (intent, applied, released) in entries.items():
        yield intent, applied, released or key in transfers
