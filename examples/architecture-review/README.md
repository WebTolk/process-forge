# Architecture review 1.0.0

[Русский](README.ru.md)

Use this two-stage process to decide whether an architecture proposal meets
agreed criteria. The reviewer can read the proposal and write review artifacts.
The `planning_only` assignment grants no product edits.

## Start a new review

1. Write the question, constraints and proposed design in `architecture-proposal.md`
   at the project root. Keep this input unchanged for the duration of the review.
2. Copy [the definition](architecture-review.yaml) to
   `processes/custom/architecture-review.yaml` in the project. Add
   `architecture-review` to `processes.allowed` in `.pf/process-forge.yaml`,
   preserving the existing processes and default. If only `process` is set,
   keep that ID in the list and use it as the default. If neither setting
   exists, make the implicit selection explicit when adding the review.

   ```yaml
   processes:
     allowed: [task-batch-execution, architecture-review]
     default: task-batch-execution
   ```

   An explicit `task-batch-execution` default requires an active resource
   profile that provides `process_coordination`, `repository_read`, `reporting`
   and `artifact_review`. Check this before changing an implicit default.
   With multiple allowed processes, starting a new Work without a process ID
   returns `process_choice_required`. The default is a recommendation.
3. Check [the scope](scope.json). The example uses an English verdict and a
   fresh `.pf/artifacts/architecture-review/` directory. For another review,
   choose a distinct objective and replace that directory throughout a copy of
   the scope. Use the copy in the command. Leave earlier evidence intact.

Run from the PF distribution root. Replace the placeholders with actual paths.
Start Work only after the context refresh succeeds. If the profile lacks a
required capability, restore the previous settings and refresh the context
before continuing.

```text
python bin/pf.py project-context-refresh --project-root "<project>" --workplace "<workplace>" --reason "Enable architecture review" --apply
python bin/pf.py work-start --project-root "<project>" --workplace "<workplace>" --process-id architecture-review --scope-file examples/architecture-review/scope.json --objective "Review the proposed design" --json
```

Call `pf.work.state` with `project_root` set to the project path and the
returned `run_id`, `assignment_id` and `context.id` (as `context_id`).
Check the pinned version, capsule, readiness,
permissions and current stage. Compare the proposal with the required source
checksum before reviewing. If the proposal changes, start a new review with
a fresh scope. State alone cannot confirm that the file still matches.

## Record the decision

**1. Frame the review.** In `frame-review`, record the question and applicable
criteria in `review-brief.md`. Confirm them before submitting the following
evidence with outcome `completed`.

```json
[
  {"kind": "artifact", "status": "ready", "artifact_id": "review-brief", "path": ".pf/artifacts/architecture-review/review-brief.md"},
  {"kind": "gate", "gate_id": "criteria-confirmed", "status": "passed", "path": ".pf/artifacts/architecture-review/review-brief.md"}
]
```

**2. Decide.** Once PF returns `decide-review`, check the brief and write
`verdict.md`. Address each criterion, list findings and justify one verdict.
Choose `approve` when all criteria hold and no blocker remains. Choose
`request-changes` when the proposal needs revision. Confirm that the verdict
matches the outcome before submitting this evidence.

```json
[
  {"kind": "artifact", "status": "ready", "artifact_id": "review-verdict", "path": ".pf/artifacts/architecture-review/verdict.md"},
  {"kind": "gate", "gate_id": "review-verified", "status": "passed", "path": ".pf/artifacts/architecture-review/verdict.md"}
]
```

Save each array as a separate JSON file under the review directory.
Adjust the paths if you changed the scope. Pass that file, the stage outcome
and an actual handoff note to the same command.

```text
python bin/pf.py work-transition --project-root "<project>" --workplace "<workplace>" --run "<run_id>" --assignment "<assignment_id>" --context-id "<context.id>" --outcome "<outcome>" --evidence-file "<evidence.json>" --notes "<handoff>" --json
```

Both decisions close the review with `run_completed`. Check
`stage_history[-1].outcome` in the selected Assignment and compare it with
the verdict file. The state response omits the stage history.
PF accepts evidence entries without paths. Include paths so PF can check
the file and record its digest. The reviewer judges the reasoning.
See [evidence and retries](../../docs/concepts/declarative-process-execution.md).
