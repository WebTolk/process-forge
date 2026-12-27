# Handoff Contracts

A handoff package lives under `.pf/handoffs/<handoff-id>/`.

The package contains `handoff.yaml`, `handoff.md`, `input-manifest.yaml`,
`expected-output.yaml`, and `return-package.yaml`. The current handoff status
is stored in `handoff.yaml`. The `handoff-status` command can also report
`ready` when a suitable agent is available without saving that status.

`handoff-return` checks each supplied artifact path and records the list
and return time in both the handoff and the return package. The list can
be empty. The package starts as `pending` and becomes `returned` on return.
`handoff-finalize` can finalize an accepted or in-progress handoff without
a return. In that case the package stays pending. To confirm a return,
check both records, including the timestamp and ordered artifact paths.

Handoff state is coordinated by Agent Director, not by the Process Execution
Inspector. The inspector can report whether an assigned worker task produced
runtime proof and required outputs; it does not accept, return, finalize, or
route handoffs. See
[Director, Ledger, Inspector, And Worker Boundary](director-ledger-inspector-boundary.md).
