"""Qualify the opt-in review with the published process and assignment scope."""

from __future__ import annotations

import json
from pathlib import Path

import processforge as core
import pytest
from process_execution_smoke_support import assignment, stage_evidence
from smoke_sql_project import initialize_sql_project
from specialization_smoke_helpers import read_yaml, write_specialization, write_yaml

from processforge_core.process_execution import (
    ProcessExecutionService,
    project_process_selection,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/architecture-review"


@pytest.mark.parametrize("outcome", ["approve", "request-changes"])
def test_architecture_review(tmp_path: Path, outcome: str) -> None:
    """Require the proposal, brief and explicit decision in a new planning Work."""
    workplace, project = tmp_path / "wp", tmp_path / "project"
    wp = ["--workplace", str(workplace)]
    initialized = core.main(["workplace-init", *wp, "--apply"])
    assert initialized == 0
    initialize_sql_project(project, workplace)
    definition = project / "processes/custom/architecture-review.yaml"
    definition.parent.mkdir(parents=True, exist_ok=True)
    definition.write_bytes((EXAMPLE / "architecture-review.yaml").read_bytes())
    manifest = project / ".pf/process-forge.yaml"
    data = read_yaml(manifest)
    # An explicit default activates the batch process's resource requirements.
    spec_id = "fixture-batch"
    write_specialization(workplace, spec_id)
    profile = workplace / "specializations" / f"{spec_id}.yaml"
    spec = read_yaml(profile)
    spec["provides_capabilities"] = [
        "process_coordination",
        "repository_read",
        "reporting",
        "artifact_review",
    ]
    write_yaml(profile, spec)
    data["specializations"] = [spec_id]
    previous = project_process_selection(data)
    assert previous["allowed"] == ["task-batch-execution"]
    assert previous["default"] == "task-batch-execution"
    data["processes"] = {
        "allowed": [*previous["allowed"], "architecture-review"],
        "default": previous["default"],
    }
    write_yaml(manifest, data)
    refreshed = core.main(
        [
            "project-context-refresh",
            "--project-root",
            str(project),
            *wp,
            "--reason",
            "Enable architecture review",
            "--apply",
        ]
    )
    assert refreshed == 0
    service = core.process_execution_service(project, str(workplace))
    assert isinstance(service, ProcessExecutionService)
    scope = json.loads((EXAMPLE / "scope.json").read_bytes())

    def start(process_id: str = "architecture-review"):
        return service.start(
            process_id=process_id,
            objective="Review the preview design",
            scope_intent=scope,
        )

    choice = start("")
    assert choice["action"] == "process_choice_required"
    assert choice["default_process"] == previous["default"]
    assert [item["id"] for item in choice["candidates"]] == data["processes"]["allowed"]
    missing = start()
    assert missing["action"] == "blocked"
    assert "required_source_missing" in {b["code"] for b in missing["blockers"]}
    proposal = project / "architecture-proposal.md"
    proposal.write_text("Render a preview from a copy.", encoding="utf-8")
    work = start()
    assert work["action"] == "created_new"
    selection = {
        "run_id": work["run_id"],
        "assignment_id": work["assignment_id"],
        "context_id": work["context"]["id"],
    }
    task = assignment(project, work)
    assert task["execution_mode"]["kind"] == "planning_only"
    pin = task["process_execution"]
    assert pin["process_version"] == "1.0.0"
    capsule = read_yaml(project / pin["assignment_capsule"])
    assert set(capsule["scope"]["allowed_actions"]) == {"read", "write_artifact"}
    folder = ".pf/artifacts/architecture-review"
    assert capsule["scope"]["allowed_files"] == [folder + "/**"]
    paths = {i["id"]: i["path"] for i in scope["assignment"]["required_outputs"]}
    assert paths == {
        "review-brief": folder + "/review-brief.md",
        "review-verdict": folder + "/verdict.md",
    }

    def evidence(artifact: str, gate: str, text: str) -> list[dict[str, str]]:
        target = project / paths[artifact]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return [dict(e, path=paths[artifact]) for e in stage_evidence(artifact, gate)]

    assert work["work_state"]["stage"]["id"] == "frame-review"
    brief = evidence("review-brief", "criteria-confirmed", "Check copy isolation.")
    result = service.transition(
        **selection, outcome="completed", evidence=brief, notes="Check isolation."
    )
    assert result["action"] == "stage_transitioned"
    assert result["stage"]["id"] == "decide-review"
    assert result["required_inputs"][0]["satisfied"]
    refused = service.transition(**selection, outcome="completed")
    assert refused["reason"] == "outcome_not_allowed"
    finding = (
        "The preview uses a separate copy."
        if outcome == "approve"
        else "Specify how to isolate nested references."
    )
    proof = evidence("review-verdict", "review-verified", f"{outcome}. {finding}")
    result = service.transition(
        **selection, outcome=outcome, evidence=proof, notes=outcome
    )
    assert result["action"] == "run_completed"
    assert assignment(project, work)["stage_history"][-1]["outcome"] == outcome
