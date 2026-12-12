#!/usr/bin/env python3
"""Regression smoke for latest evidence selection and saved-file freshness.

The fixture is deliberately driven through the ordinary MCP Work surface.  It
uses only temporary PF projects, so the smoke remains runnable from an
extracted distribution without repository-private evidence.
"""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import patch

import processforge as core
import yaml
from process_execution_smoke_support import (
    PROCESS,
    assignment,
    call_mcp,
    fixture,
    run,
    state,
    transition,
)

from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.composition import bind_process_events, bind_work_summaries
from processforge_core.presentation.work_summaries import WorkSummaryRenderer
from processforge_core.process_execution import ProcessExecutionService


def require(condition: bool, payload: object) -> None:
    """Check require for the work evidence freshness scenario."""
    if not condition:
        raise AssertionError(payload)


def evidence(*items: dict[str, str]) -> list[dict[str, str]]:
    """Build the evidence payload for the fixture operation."""
    return list(items)


def artifact(identifier: str, status: str = "ready", **extra: str) -> dict[str, str]:
    """Build an artifact evidence record for the given ID and status."""
    return {"kind": "artifact", "artifact_id": identifier, "status": status, **extra}


def input_evidence(
    identifier: str, status: str = "ready", **extra: str
) -> dict[str, str]:
    """Build an input evidence record for the given ID and status."""
    return {"kind": "input", "input_id": identifier, "status": status, **extra}


def gate(identifier: str, status: str = "passed", **extra: str) -> dict[str, str]:
    """Build a gate evidence record for the given ID and status."""
    return {"kind": "gate", "gate_id": identifier, "status": status, **extra}


def build_evidence(*extra: dict[str, str]) -> list[dict[str, str]]:
    """Supply default build evidence alongside any additional records."""
    return evidence(artifact("change"), gate("build-ready"), *extra)


def test_latest_failure_and_alias_recovery() -> None:
    """Verify latest failure and alias recovery."""
    with fixture() as (workplace, project, started):
        first = transition(workplace, project, "brief", "prepare-ready")
        require(first.get("action") == "stage_transitioned", first)
        failed = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": build_evidence(
                    input_evidence("brief", "failed"), gate("prepare-ready", "failed")
                ),
            },
        )
        incomplete_codes = {
            item.get("code")
            for item in failed.get("incomplete", [])
            if isinstance(item, dict)
        }
        require(failed.get("action") == "incomplete", failed)
        require(
            {"required_input_missing", "gate_evidence_missing"}.issubset(
                incomplete_codes
            ),
            failed,
        )

        recovered = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": build_evidence(
                    input_evidence("brief"), gate("prepare-ready")
                ),
            },
        )
        require(
            recovered.get("action") == "stage_transitioned"
            and recovered.get("next_stage_id") == "verify",
            recovered,
        )

    with fixture() as (workplace, project, _started):
        require(
            transition(workplace, project, "brief", "prepare-ready").get("action")
            == "stage_transitioned",
            "prepare",
        )
        failed = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": build_evidence(input_evidence("brief", "failed")),
            },
        )
        require(failed.get("action") == "incomplete", failed)
        cross_kind = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": build_evidence(
                    artifact("brief"), input_evidence("unrelated", "failed")
                ),
            },
        )
        require(
            cross_kind.get("action") == "stage_transitioned"
            and cross_kind.get("next_stage_id") == "verify",
            cross_kind,
        )


def test_reentry_requires_current_outputs() -> None:
    """Verify reentry requires current outputs."""
    with fixture() as (workplace, project, _started):
        require(
            transition(workplace, project, "brief", "prepare-ready").get(
                "next_stage_id"
            )
            == "build",
            "prepare",
        )
        retry = transition(workplace, project, "change", "build-ready", outcome="retry")
        require(
            retry.get("action") == "stage_transitioned"
            and retry.get("next_stage_id") == "prepare",
            retry,
        )
        reentered = state(workplace, project)
        codes = {
            item.get("code")
            for item in reentered.get("incomplete", [])
            if isinstance(item, dict)
        }
        require("artifact_evidence_missing" in codes, reentered)


def test_saved_file_changed_and_resubmitted() -> None:
    """Verify saved file changed and resubmitted."""
    with fixture() as (workplace, project, _started):
        saved = project / "brief.md"
        saved.write_text("brief-v1", encoding="utf-8")
        first = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": evidence(
                    artifact("brief", path="brief.md"), gate("prepare-ready")
                ),
            },
        )
        require(first.get("next_stage_id") == "build", first)
        saved.write_text("brief-v2", encoding="utf-8")
        stale = state(workplace, project)
        required_input = next(
            item
            for item in stale.get("required_inputs", [])
            if item.get("id") == "brief"
        )
        require(required_input.get("satisfied") is False, stale)
        require(
            required_input.get("diagnostic", {}).get("code") == "evidence_file_changed",
            stale,
        )
        blocked = transition(workplace, project, "change", "build-ready")
        require(blocked.get("action") == "incomplete", blocked)

        repaired = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": build_evidence(input_evidence("brief", path="brief.md")),
            },
        )
        require(
            repaired.get("action") == "stage_transitioned"
            and repaired.get("next_stage_id") == "verify",
            repaired,
        )

    with fixture() as (workplace, project, _started):
        saved = project / "brief.md"
        saved.write_text("brief", encoding="utf-8")
        first = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": evidence(
                    artifact("brief", path="brief.md"), gate("prepare-ready")
                ),
            },
        )
        require(first.get("next_stage_id") == "build", first)
        saved.unlink()
        stale = state(workplace, project)
        required_input = next(
            item
            for item in stale.get("required_inputs", [])
            if item.get("id") == "brief"
        )
        require(
            required_input.get("diagnostic", {}).get("code") == "evidence_file_missing",
            stale,
        )
        blocked = transition(workplace, project, "change", "build-ready")
        require(blocked.get("action") == "incomplete", blocked)


def test_only_dependencies_are_freshness_checked() -> None:
    """Verify only dependencies are freshness checked."""
    with fixture() as (workplace, project, _started):
        brief = project / "brief.md"
        obsolete = project / "obsolete.md"
        brief.write_text("brief", encoding="utf-8")
        obsolete.write_text("obsolete", encoding="utf-8")
        first = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": evidence(
                    artifact("brief", path="brief.md"),
                    artifact("obsolete", path="obsolete.md"),
                    gate("prepare-ready"),
                ),
            },
        )
        require(first.get("next_stage_id") == "build", first)
        obsolete.unlink()
        current = state(workplace, project)
        required_input = next(
            item
            for item in current.get("required_inputs", [])
            if item.get("id") == "brief"
        )
        require(required_input.get("satisfied") is True, current)
        advanced = transition(workplace, project, "change", "build-ready")
        require(advanced.get("action") == "stage_transitioned", advanced)


def test_saved_gate_and_completion_freshness() -> None:
    """Verify saved gate and completion freshness."""
    with (
        patch.dict(PROCESS, {"run_completion": {"gates": ["prepare-ready"]}}),
        fixture() as (workplace, project, started),
    ):
        gate_file = project / "prepare-gate.txt"
        gate_file.write_text("gate-v1", encoding="utf-8")
        first = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": evidence(
                    artifact("brief"), gate("prepare-ready", path="prepare-gate.txt")
                ),
            },
        )
        require(first.get("next_stage_id") == "build", first)
        require(
            transition(workplace, project, "change", "build-ready").get("next_stage_id")
            == "verify",
            "build",
        )
        gate_file.unlink()
        readiness = bind_work_summaries(
            bind_process_events(
                ProcessExecutionService(project, workplace, core),
                ProcessEventRecorder(),
            ),
            WorkSummaryRenderer(),
        ).can_complete(run_id=started["run_id"])
        completion = next(
            item
            for item in readiness.get("blockers", [])
            if item.get("code") == "run_completion_gate_missing"
        )
        require(
            completion.get("diagnostic", {}).get("code") == "evidence_file_missing",
            readiness,
        )
        stopped = transition(workplace, project, "report", "verify-ready")
        require(stopped.get("action") == "incomplete", stopped)


def test_missing_digest_and_unsafe_path_are_explicit_and_read_only() -> None:
    """Verify missing digest and unsafe path are explicit and read only."""
    with fixture() as (workplace, project, started):
        require(
            transition(workplace, project, "brief", "prepare-ready").get(
                "next_stage_id"
            )
            == "build",
            "prepare",
        )
        assignment_path = (
            project / ".pf" / "assignments" / f"{started['assignment_id']}.yaml"
        )
        (project / "brief.md").write_text("brief", encoding="utf-8")
        data = assignment(project, started)
        data["stage_history"][0]["evidence"].append(
            {
                "kind": "artifact",
                "artifact_id": "brief",
                "status": "ready",
                "path": "brief.md",
            }
        )
        assignment_path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        before = assignment_path.read_bytes()
        missing_digest = state(workplace, project)
        after = assignment_path.read_bytes()
        required_input = next(
            item
            for item in missing_digest.get("required_inputs", [])
            if item.get("id") == "brief"
        )
        require(
            required_input.get("diagnostic", {}).get("code")
            == "evidence_digest_missing",
            missing_digest,
        )
        require(before == after, "state mutated stored evidence")

        data["stage_history"][0]["evidence"][-1] = {
            "kind": "artifact",
            "artifact_id": "brief",
            "status": "ready",
            "path": "../outside.md",
            "sha256": "sha256:0",
        }
        assignment_path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        unsafe = state(workplace, project)
        required_input = next(
            item
            for item in unsafe.get("required_inputs", [])
            if item.get("id") == "brief"
        )
        require(
            required_input.get("diagnostic", {}).get("code") == "evidence_file_unsafe",
            unsafe,
        )


def test_normal_completion() -> None:
    """Verify normal completion."""
    with fixture() as (workplace, project, _started):
        require(
            transition(workplace, project, "brief", "prepare-ready").get(
                "next_stage_id"
            )
            == "build",
            "prepare",
        )
        require(
            transition(workplace, project, "change", "build-ready").get("next_stage_id")
            == "verify",
            "build",
        )
        finished = transition(workplace, project, "report", "verify-ready")
        require(finished.get("action") == "run_completed", finished)
        require(
            run(project, _started).get("status") == "completed", run(project, _started)
        )


def test_distinct_required_evidence_ids() -> None:
    """Verify distinct required evidence IDs."""
    stages = deepcopy(PROCESS["stages"])
    assert isinstance(stages, list) and isinstance(stages[0], dict)
    stages[0]["required_evidence"] = ["check-a", "check-b"]
    with (
        patch.dict(PROCESS, {"stages": stages}),
        fixture() as (workplace, project, _started),
    ):
        result = call_mcp(
            workplace,
            "pf.work.transition",
            {
                "project_root": str(project),
                "outcome": "completed",
                "evidence": evidence(
                    artifact("brief"),
                    gate("prepare-ready"),
                    {"kind": "evidence", "evidence_id": "check-a", "status": "passed"},
                    {"kind": "evidence", "evidence_id": "check-b", "status": "passed"},
                ),
            },
        )
        require(result.get("next_stage_id") == "build", result)


def main() -> int:
    """Verify latest evidence selection and saved-file freshness."""
    test_latest_failure_and_alias_recovery()
    test_reentry_requires_current_outputs()
    test_saved_file_changed_and_resubmitted()
    test_only_dependencies_are_freshness_checked()
    test_saved_gate_and_completion_freshness()
    test_missing_digest_and_unsafe_path_are_explicit_and_read_only()
    test_normal_completion()
    test_distinct_required_evidence_ids()
    print("PASS: Work evidence identity and file freshness")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
