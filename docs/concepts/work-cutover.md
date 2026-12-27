# Moving Work from YAML to SQL

C1 design for [#235](https://github.com/WebTolk/process-forge/issues/235).
This compares [1.4.0](https://github.com/WebTolk/process-forge/tree/eaa84da91316a922798672944b4c90e43b59db4a)
with [dev on December 26](https://github.com/WebTolk/process-forge/tree/c7e41ab4518c6122fefae5bddc22a116aaa3576b).
YAML owns Work in both revisions. Execution already has a separate
[store](execution-storage.md). The following inventory and conditions describe
a future cutover. There is no Work cutover command yet.

## What can change Work

Paths in the table are relative to [Core](../../src/processforge_core/).
Command handlers live in the [facade](../../tools/processforge.py).
A Garage client can invoke Core without a server. In Forge, include connected
clients and code already loaded by Host. Stopping one entry point leaves
the others available.

| Entry point | Reads and effects | Cutover implications |
| --- | --- | --- |
| CLI and MCP Work state and selection, resource search, Inspector | [Record reads](../../src/processforge_core/work/records.py), Run and assignment selection, capsule validation. Compatibility list commands read files. | Move queries and status reads to the database. Verify current access and the pinned version when opening a document. Old YAML exports may be stale. |
| `work-start`, `pf.work.start` or library | [ProcessExecutionService](../../src/processforge_core/process_execution.py) and [start publication](../../src/processforge_core/work/start_publication.py) bind a Run, assignment, capsule and events. Retry can finish an interrupted start. | In dev check both copies of the start index, pending publications and reservations for both IDs. Account for intents outside the new index when first upgrading from 1.4.0. Include index repair. |
| `work-transition`, `pf.work.transition` and completion | [WorkTransitionCommitService](../../src/processforge_core/work/transition_commit.py) updates stage history and prepares a completion intent. Replay restores related records and the result. | Reconcile intermediate and terminal transitions, evidence, outcome, task index and delivery. Recovery also changes state. |
| Cancellation and continuations | [Cancellation](../../src/processforge_core/work/cancellation_replay.py) covers assignment, Run, events and receipt. [Continuation publication](../../src/processforge_core/work/continuation_publication.py) updates the record and may publish a session selection. | Include the legacy call to `command_continuation_create` without assignment or context. It writes a file directly. Resuming a legacy wait does not start Work. |
| Compatibility Run and task commands | `run-create`, `run-complete`, `task-create`, `task-start` and `task-complete` write a Run or assignment. `run-summary` calls `save_run_locked`. | Check both ends of each link and preserve order. A lock on one document cannot ensure consistency across documents. Include creation when the file is absent. |
| `iteration-add`, `iteration-complete` | Both save the assignment and emit events. In 1.4.0 they load it directly. In dev they enter `_task_change`. Adding an active iteration can set the assignment to `debugging` or `in_progress` without updating the Run task list. | Compare the assignment status with each Run entry separately. Reconcile iterations, events and artifact references. |
| Project handoffs | In both versions `command_handoff_create` records the source. `command_handoff_start_target_run` creates the target Run only if absent, then writes the link through `save_handoff` even for an existing Run. | Include acceptance, return, finalization and Director updates. Moving only `run-create` leaves an independent writer. |
| Diagnostics | In dev `run-doctor` and `task-doctor` enter `_work_document_write` and emit diagnostic events. | Account for event writes even when the Work record stays unchanged. |
| Orchestration and context | Applying a plan can create a Run and assignments. The overlap policy can update existing assignments. Plans, normalized descriptions, worker prompts and capsules have separate publication paths. | Recheck bindings before publication. Keep document contents separate from the registry. A retry must preserve an existing pinned capsule. |
| Worker preparation and recovery | `prepare_worker_run` can save model and reasoning effort on assignments for drivers other than Codex. `sync_failed_worker_lifecycle` can update a legacy task and Run without `process_execution`. | Include preparation retries and failure handling through Host. Distinguish an execution attempt from acceptance of a Work result. |
| External editors, old scripts, restoring a copy | These can replace files outside Core. | Before cutover compare names and contents. Afterwards exclude writes to the old set and automatic import of exports. |

## Client compatibility

We exercised the following scenario on Windows and Linux (WSL2) with separate
Garage projects. The [project fixture](../../tools/process_execution_smoke_support.py)
uses SQL execution storage. We started Work through MCP and used its exact
IDs when reading it again.

1. With each client create a separate Run and open assignment using
   `run-create --apply` and `task-create --apply`. Record both YAML digests.
2. Hold the dev `start_lock(project / ".pf")` in a separate process.
   Through the CLI create another Run with a fresh ID and call `task-start`
   for the existing assignment. Check exit codes, creation of the new file,
   digests and status in the assignment and Run task list.
3. Release the lock, retry refused commands, check `task-list` with both
   clients and read the original Work through `pf.work.state`.

| Client while locked | New Run | Starting a task |
| --- | --- | --- |
| 1.4.0 | Exit 0, new YAML created | Exit 0, both documents changed, status `in_progress` |
| dev | Exit 1, `work_start_busy`, no file | Exit 1, `work_start_busy`, both digests unchanged, status `open` |

After release both dev commands succeeded. Both clients read the updated
task lists.

In dev the [compatibility writer](../../src/processforge_core/work/start_access.py)
takes the start lock and checks for reserved IDs. In 1.4.0 these commands
use the earlier path. A marker checked only by a new client cannot prevent
an old client from writing. The other rows are based on source inspection.
End-to-end tests with a connected Forge client and an installed upgrade
remain part of C2 and C3.

## What to reconcile during import

The [rehearsal](runtime-state-contracts.md#rehearsing-a-project-work-import-c1)
validates a file set. [WorkCatalog](../../src/processforge_core/maintenance/work_catalog.py)
imports full Runs, assignments, continuations and explicit session selections.
It preserves the ordered relationships and records source paths and digests
for compact entities in history. A v1 continuation has no Work projection.
A selection must match a resumed v2 continuation. The host can use a saved
v5 proof to read the corresponding record without either YAML tree. These
reads grant no authority to resume Work. Capsules remain files.
The rehearsal also checks handoffs and returns. Retain the host's
`receipt.handoff_proof(handoff_id)` to read a pair. Use
`receipt.artifact_proof(kind, owner_id)` to verify historical links and
recorded input versions for a Run, assignment or handoff. Check live leases,
availability of the expected bytes and current access separately.

For the [target model](../architecture/README.md#records-and-documents),
compare full Run and assignment records by ID, order, objectives, parameters,
access scope, dependencies, iterations, stages, history, results,
continuations and session selections. Verify definition and capsule
references, the artifact registry and pinned file versions. Reconcile
pending operations, event IDs and receipts with their owners. Block cutover
on unexplained differences, including fields the importer cannot preserve.

Keep handoff IDs, source and target Run IDs, status and artifact links in
the project database. Keep the documents themselves in files. If a failure
separates target creation from link publication, verify the existing Run
and the intended link before recovery. Never infer a match from a file name
or start a duplicate Run to repair the link.

Check three cases separately.

- The installer's `first-assignment` can reference a logical Run without
  a Run file. Preserve that relationship without inventing membership.
  Investigate other broken links.
- With `legacy_run_new_context`, [context creation](../../src/processforge_core/work/context.py)
  pins a definition when issuing a new capsule. This cannot prove the
  original process version at Run start. Preserve provenance and grant
  no access on the basis of an inferred version.
- Closed history stays historical. Never derive active tasks, leases or
  permission to repeat execution from it.

## Cutover and recovery conditions

1. **Close writes.** Stop admitting mutations, drain known operations and
   exclude earlier processes, background services and direct directory
   writes. Check all client versions and directory permissions. Block the
   transition while an old client retains write access or activity is
   unknown. Before reopening writes, test an actual legacy write against
   an isolated copy with the proposed restrictions.
2. **Record the attempt.** Outside the database being restored, the host
   must retain attempt ID, project, source and destination stores, generation,
   input digests and operation state. Verify cold backups for each owner.
   Under exclusion, complete allowed recovery on the source side and record
   any changed inputs again before import. An uncertain outcome blocks
   starting another attempt.
3. **Reconcile and switch.** After import, repeat reconciliation and verify
   the source stayed frozen. Record the new generation, sole write path
   and attempt result with the owner. Before reopening access the host
   compares this record with its independent confirmation. Keep writes
   closed on mismatch. Exclude old clients from the working area. A separate
   read-only YAML export may serve compatibility needs.
4. **Resolve failures.** Before commit, recover on the source side only
   after confirming no switch occurred. For a lost response look up the
   result by the same attempt ID. After commit continue on the selected
   side. A lost B4 queue notification calls for rechecking the action with
   its owner. It proves neither import failure nor the need for another run.
5. **Preserve new writes during rollback.** Close writes again, reconcile
   changes since the checkpoint, resolve unfinished operations and transfer
   new facts with their original IDs and receipts. Check the result before
   changing generation. Keep access closed until lossless transfer is
   demonstrated. Simply restoring old YAML would discard new data.
   After committing the reverse switch, reject the old binding. Before
   reopening writes, the host must independently verify the selected owner,
   new generation and attempt result against its own records. Confirm that
   all later acknowledged changes and unfinished operations are accounted
   for. Keep writes closed on any mismatch.

[Cutover acceptance](runtime-state-contracts.md#cutover-and-verification)
requires failure and concurrent writer tests. Routine status reads after
cutover must avoid walking history.
