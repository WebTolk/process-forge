"""Explicit legacy Work start inspection and import. Never used on the ready path."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

from ..maintenance.storage_migration import _safe
from .context_documents import ContextContractInputs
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
                inputs = ContextContractInputs()
                if inputs.assignment_write_scope(
                    current
                ) != inputs.assignment_write_scope(assignment):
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
