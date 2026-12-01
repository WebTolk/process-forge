# Durable execution in ProcessForge

[Русская версия](../ru/concepts/durable-execution.md)

ProcessForge provides durable execution for governed Work by saving its current
stage, evidence and pinned context in project storage. After a client disconnects
or Runtime restarts, an agent can select the same Work and continue from its last
committed stage once the required context and interface are available.

## What ProcessForge saves

- Run and Assignment YAML identify the saved Work. The Assignment records the
  current stage and transition history, including outcomes and accepted
  evidence. The context capsule pins the process version, project snapshot and
  allowed scope. [Work context](work-context.md)
- Work creation, stage transitions and final completion save a checksummed intent
  before publishing their records. Recovery verifies the expected identity and
  state before completing pending writes. A conflicting change blocks replay.
  [Declarative process execution](declarative-process-execution.md)
- Worker records identify a particular attempt and its prepared inputs, status,
  outputs and collection receipt. Project SQLite owns worker execution state
  once execution storage is ready. Receipts and artifacts retain their file
  representation. [Execution storage](execution-storage.md)

## Resume the same Work

1. Read `pf.context` and inspect `pf.continuation.status`. Select the existing
   Work by its exact Run, Assignment and context IDs.
2. Use the existing continuation or create an exact reference with
   `pf.continuation.create` with `apply: true`, then call `pf.continuation.resume`.
   PF revalidates the original capsule, stage and current access. An active
   worker or lease can block continuation.
3. Read `pf.work.state` and continue from the returned stage. Pass the returned
   selectors explicitly when no stable session is bound. After an interrupted
   command with an uncertain result, inspect the saved state before requesting
   another change.

The [continuation guide](work-continuation.md) shows the equivalent CLI commands
and how to handle a continuation that is waiting for files or a handoff.

## Recover a worker result

Preparation pins the inputs and output baseline for one attempt. Collection
checks that the outputs belong to that attempt and writes a receipt for their
verified bytes. Repeating collection with a valid matching receipt returns the
prior result. A new execution attempt requires a new prepare. The Inspector can
report `recovery_required` when a capture still needs attention.
[Prepared worker input and collection](prepared-input.md)

Garage can use Work and continuation without a running PF service. Forge adds
the Runtime and Inspector for coordinated execution and worker observation.
The same Work records remain the source of stage state. Agent memory belongs
to the agent host, and retrying an external action depends on that tool's own
recovery and idempotency contract. [Runtime model](runtime-model.md)

See [human-in-the-loop](human-in-the-loop.md) for recording an operator decision
and continuing Work after a gate.
