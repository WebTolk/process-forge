# Human-in-the-loop (HITL) in ProcessForge

[Русская версия](../ru/concepts/human-in-the-loop.md)

The operator can direct the primary agent at any stage of a ProcessForge Work.
The operator can also make decisions that the process requires before work
proceeds, such as accepting the scope or approving a result. ProcessForge
records the evidence for those decisions and checks it at the declared gates.

## Direct the agent during Work

The operator and primary agent communicate through the agent's client. While
Work is in progress, the operator can answer a question, add a constraint or
redirect the next step. The agent applies the instruction within the current
capsule. A change to the pinned objective or permissions requires a governed
successor context. [Agent session model](agent-session-model.md) ·
[Work context](work-context.md)

The agent client controls when it delivers a new instruction. To interrupt an
already running operation, use the controls available in the client or execution
driver. The durable Work can be resumed from its recorded stage once the operator
and agent are ready.
[Durable execution](durable-execution.md)

## Decide at a required gate

The pinned process specifies the gates, their evidence and the allowed outcomes.
Some gates use test results or artifacts. When a gate calls for a human decision,
the agent asks the operator and records the actual decision.

1. Read `pf.work.state` for the exact Work. Identify the blocking gate, relevant
   artifact and allowed outcomes from its returned state.
2. Present the decision and the material the operator needs to review. When
   the operator approves, record the approval in the evidence form the process
   accepts. For a request to revise, keep working within scope or follow the
   applicable declared outcome.
3. Submit the outcome and evidence through `pf.work.transition` or
   `pf work-transition`. With a required gate unsatisfied, the transition
   returns incomplete requirements and keeps the current stage. When evidence
   is accepted, the pinned process determines the next stage.
   [State and evidence examples](declarative-process-execution.md)

For example, the built-in software development process uses `scope-accepted`
before investigation. After the operator accepts the proposed scope, include a
gate record alongside the stage's other required evidence. The path in this
example stands for an existing, authorized record of the operator's decision.
[Software Feature Development process](../../packs/official/software-development/processes/software-feature-development.yaml)

```json
{
  "kind": "gate",
  "gate_id": "scope-accepted",
  "status": "approved",
  "path": ".pf/artifacts/scope-approval.md"
}
```

The `approved` value is the caller's attestation. ProcessForge checks it against
the declared gate and verifies the referenced file when a path is supplied.
The operator's decision comes from the actual interaction or the project's
review record. The capsule and host policies still govern access and tool
execution. [Work context](work-context.md)

## Operator intervention in Garage and Forge

Garage uses the same Core state and transition checks through CLI or MCP
without a background service. In Forge, the Director can coordinate handoffs
and the Inspector can verify worker execution. The operator owns the decisions
assigned to them in the process. When a route returns `needs_operator`, address
the reported blocker and inspect the same Work before proceeding.
[Project coordination modes](project-coordination-modes.md)
