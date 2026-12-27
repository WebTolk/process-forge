# Design principles for ProcessForge

[Русская версия](../ru/architecture/design-principles.md)

A worker exits successfully. Its report is collected. Approval is still
pending. Marking the Run complete would bypass that decision.

## Name the decision and its owner

Apply Domain-Driven Design (DDD) one decision at a time. Model the engine’s
rules in [domain-neutral Core](../concepts/domain-neutral-core.md) (D01).
Keep business rules such as purchase limits in processes, packs and specializations.

Draw a boundary where meaning or responsibility changes. Within each bounded
context, use the same terms in code, tests and reports.

- The process definition pinned to a Run determines allowed transitions (D02).
  For managed Work, [`ProcessExecutionService`](../../src/processforge_core/process_execution.py)
  checks the outcome and evidence. [`RunCompletionPolicy`](../../src/processforge_core/completion/policy.py)
  identifies gates and assignments that block completion.
- Execution tracks current activity, history and result collection separately (D11).
  Inspector reports observations for a specific attempt.
- Ledger records session presence. Director issues and revokes leases and
  checks the holder, scope and expiry. Presence alone grants no authority.
- Search results and report summaries can lag. The operation’s owner
  rechecks state and permissions before writing.

Identify what must change together. Recover stage history, assignment status
and the matching Run entry consistently after a crash. A retry must not
apply the transition twice.

SQL stores execution state and history. Work keeps its own
[storage boundary (D14, D15)](README.md). Only a verified, recorded
cutover transfers sole authority for Work from YAML to the project database.

## Choose the simplest design

Check the [Core ownership map](../concepts/python-core-structure.md) for
reusable behavior. Prefer a function when it suffices (KISS). Defer
speculative abstractions (YAGNI). Give each rule one owner (DRY).
Keep collection and acceptance checks separate even if their code looks alike.

In object-oriented programming (OOP), encapsulate rules with their owners and
compose objects with explicit dependencies. Apply SOLID in practice.

- Give a component one cohesive responsibility.
- Allow extension where behavior actually varies.
- Preserve the contract, including refusals, when replacing an implementation.
- Expose only the operations each client needs.
- Isolate rules from infrastructure through narrow ports.

Move one rule at a time from the legacy facade to its Core owner (D07).
Update affected callers together. CLI and MCP call Core (D08). Keep rules
out of callbacks into the facade. Preserve public contracts, locks and recovery.

## When to use a value object

Choose a value object when components determine equality and the concept
has rules but no independent identity. Check local invariants at creation.
Keep the object and its nested data immutable. Leave simple values unwrapped.

[`ExecutionKey`](../../src/processforge_core/executions/model.py) compares
`project_id`, `run_id`, `task_id` (the assignment ID) and `attempt`.
Two calls to `ExecutionKey("project", "run", "052", 1)` produce equal keys.

`attempt` must be a positive integer. Passing `0` raises `ValueError`.
Changing `1` to `2` produces a different key. Preserve opaque IDs exactly.
`"052"` and `"52"` are distinct.

An attempt is an entity with a history. Its key alone cannot prove it
exists or authorize an operation.

## Review the change

Who decides whether the Run can finish? What justifies each new abstraction?
Which tests cover missing approval and a retry after a crash?

For value objects, test equality, inequality and rejection of invalid input.
For persisted values, check that a round trip preserves type and spelling.
Share evidence through the existing review process.
