# Runtime state contracts

[A1 in #235](https://github.com/WebTolk/process-forge/issues/235) fixes the
internal [Python ports](../../src/processforge_core/runtime/state_contracts.py)
and their [conformance tests](../../tests/runtime_state/test_contracts.py).
The [tick profile](../audits/runtime-tick-profile.md) explains why readers need
current state independently of history. A1 leaves existing storage, scheduling,
CLI, MCP and Runtime behavior in place. Garage remains usable without a server.

## One source, two counters

A repository instance is bound to one ordered stream. Its `Source` contains a
stable owner ID including scope, the physical database UUID in canonical
lowercase hyphenated form and a positive binding generation. Compare all three.
A database can host several owners. One owner changing its binding invalidates
only that source. An adapter verifies the native binding before translating
the UUID or assigning a stream generation. Keep the existing execution storage
generation (including legacy zero), session generation, lease issue and process
identity separate.

A `Key` is a kind and a nonempty tuple of opaque strings within that source.
Keep component boundaries, case and order. The owner defines the compact state
value and admits each transition before constructing a `Change`. The ports
convey no permission to operate on an object. Deadlines are UTC epoch seconds
supplied by the caller. Use a monotonic clock for measuring elapsed work.

- **Revision** belongs to a key. An absent key reads as `None` with expected
  revision zero. Translate an absent `ExpectedEntity.revision` in Work at its
  adapter boundary. An accepted new change increments only this key's revision
  and replaces its deadline, including clearing it with `None`.
- **Cursor** belongs to the source. Its position starts at zero and advances by
  one per admitted fact across all keys. Preserve A → B → A and two mandatory
  facts with equal values. Times, PIDs, file names and positions from another
  journal are unsuitable as cursors.

| Port | Required behavior |
| --- | --- |
| `StateReader` | `read` returns the latest state of one key. `snapshot` returns all current states in (kind, parts) order and their inclusive high-water cursor in one consistent read. `changes` returns the next facts strictly after it in ascending position order. |
| `DueReader` | `due(now, limit)` reads states with a present deadline at or before now, ordered by deadline, kind and parts. The caller still needs to claim work and recheck the observed revision and authority. |
| `StateWriter` | `apply` commits the current state, mandatory fact and addressed delivery intent together. Check source, then source-wide message ID, then expected key revision. |
| `Delivery` | `pending` lists unconfirmed facts for one target in position order. `acknowledge` accepts a receipt only for the bound source, message and target, returning true once and false on a repeat. Confirmation leaves state, revision and cursor intact. |

Changes, due reads and pending deliveries accept a positive page limit.
A nonpositive limit raises `ValueError`. A negative, future, foreign or lost
cursor raises `CursorExpired`. Reload just that source's snapshot and resume
from its cursor. Keep the last complete page boundary on interruption.

A foreign change or receipt raises `ForeignSource`. An identical retry returns
the original fact even after later writes or confirmation. Changing any request
field under the same message ID raises `MessageConflict`. A new ID against a
stale revision raises `StaleRevision(key, expected, actual)`. Reread the key
and reconsider the operation. An unknown message or wrong receipt target
raises `UnknownDelivery`. Rejections have no side effects and reserve no ID.

## State in a prepared Workplace registry

The internal [Workplace adapter](../../src/processforge_core/runtime/workplace_state.py)
supports Ledger presence, Director leases and scheduled rechecks.
The Host registry already holds Workplace history. Each operation uses one
connection and preserves the existing SQLite journal mode. The adapter
opens an existing file in read-only or read-write mode. The
[disposable fixture](../../tests/runtime_state/workplace.py) prepares test
bindings. During explicit offline maintenance,
[WorkplaceCutover](../../src/processforge_core/maintenance/workplace_cutover.py)
can register the missing namespaces and first binding for presence or leases.
[B4 preparation](#preparing-the-recheck-queue-for-the-first-time-c1) binds
an empty queue separately. Ordinary client integration remains a separate step in #235.

The caller supplies an admitted operation, a pinned database and a source.
A writer enters Workplace admission before opening a SQL transaction. The
adapter checks the selected target, physical identity, Host publication,
history readiness, required schema versions and owner generation. A different
owner can have a separate stream in the same file. Selecting a source does
not authorize a protected operation.

- Reads share a transaction. The current index points to the latest history
  row per key. A deadline index selects only scheduled keys. Ordered key
  components are hex-encoded UTF-8 separated by a character that sorts before
  every hex digit. Prefixes and embedded separators retain tuple order.
- A writer takes `BEGIN IMMEDIATE` before deciding. Each accepted change
  appends one `runtime_state` fact to the owner's stream in `history_records`.
  Its position is independent of the global history row ID. The current pointer,
  the revision index, the addressed pending entry and any owner projection
  commit with the fact.
  Keep external work outside this block. Let exceptions escape the context
  so that the operation rolls back.
- The revision index stores one reference per accepted change, keyed by stream,
  object key and revision. A current read checks its pointer against the last
  revision of that key. Ledger and Director can check a transition against
  the immediately preceding revision, even on a retry of an older message.
  This catches an incorrect inherited task or a renewal at the old deadline
  without replaying the stream. These checks cover one transition at a time.
- Acknowledgement checks the exact history row before removing the pending
  entry. The fact remains available by message ID for retries. Each change
  page checks its starting position and continuity. A missing position
  requires a fresh snapshot.

### Ledger presence and Director access

[PresenceRepository](../../src/processforge_core/agents/presence_repository.py)
uses the agent and session as its key. With no agent ID, lookup takes at most
two rows from the session index after filtering by project. Zero matches
return `None`. Two matches raise `AmbiguousPresence`. Admission authenticates
the observation before the call. A heartbeat inherits an omitted task. An
explicit change of task in the same second is a new fact. An equivalent
heartbeat for the same tick and deadline returns `None` without consuming a
new message ID. A retry of that request must still match the current revision.
Only a newer admitted generation can reopen a checked-out session.

[DirectorLeases](../../src/processforge_core/agents/director_leases.py)
binds a lease to the project, process, run, assignment and lease ID. The
holder includes the agent, session and pinned access ID. Renewal advances
the revision. A grant after a terminal transition also advances the issue
number. The caller checks the capsule and ACL and supplies the admitted
key and holder to `authorized`. The guard verifies the current issuance,
revision and clock after acquiring the transaction. Access ends at
`expires_at`, even when the last recorded status is still active. Use the
connection for a short local SQL operation inside that guard. The caller
must leave transaction control to the adapter. A recovered grant or a fresh
heartbeat cannot authorize an action by itself.

### Scheduled rechecks (B4)

[DueQueue](../../src/processforge_core/runtime/due_queue.py) uses a separate
schema in the Host registry and the `scheduler.due_queue` source. The scheduler
owns deadlines and reservations. Domain facts, history and delivery receipts
remain with their original owners. Reserving a key emits no delivery message.

- `enqueue` keeps the earliest request for a project, job kind and ordered
  key. A signal received during a reservation has its own pending deadline.
  `next_due` uses an index to return the earliest free deadline or reservation
  expiry across all projects, or `None` if empty. This is a global wake-up hint.
  The caller may lack a budget or authorization for the earliest project.
- `reserve` takes a positive lifetime in seconds, a batch limit of 1 to 1,000
  and per-project budgets for this call. Each round picks one due key per
  eligible project. After a restart, selection resumes after the last project
  served, even with a limit of one. Cost depends on the number of submitted
  projects and keys selected. Run the handler after the transaction ends.
- `acknowledge`, `retry` and `release` match the source, project, key, revision,
  issuance ID and expiry. The queue checks the clock after acquiring the write
  transaction. At expiry the previous response is already stale. Recovery
  covers changes already due and retains a future deadline. A signal received
  during a live reservation keeps its own deadline even if the handler later
  reports a failure.

[Queue tests](../../tests/runtime_state/test_due_queue.py) cover competing
writers, batch rollback and recovery without a notification. A reservation
grants no project permissions. The handler must verify authority and guard
against duplicate external effects. Schedule integration and retry policy
belong to separate steps.

## Active metadata in the project database (part of B3)

[SqlWorkRepository.active_work](../../src/processforge_core/work/repository.py)
returns the binding, catalog revision, active Runs and active assignments in
one read transaction. Each kind uses its own active statuses from
`process_execution`. The `work_entity_status` index limits selection to those
statuses. Results are ordered by `source_order` and ID. An active Run may be
empty. An active assignment may belong to a completed Run. The
`work_member_lookup` index supports checking references to an assignment
while retaining each ordinal. A member status may lag the assignment status.

[Work tests](../../tests/work/test_active_work.py) compare the result with
file readers on consistent data. A foreign database, an unready catalog or a
detected broken link raises an error. Completeness depends on verified catalog
coverage. The assignment file reader excludes terminal statuses and may return
an unknown status. The index skips it. A separate content comparison detects
external YAML changes even when size and modification time match.

Legacy metadata remains readable. A process name and `context_id` alone
cannot prove a version or checksum. Flat `stage` and `process_execution`
fields still fail with `mutation_capability_unsupported`.

## Exact Work and continuation links (B3)

The [pin codec](../../src/processforge_core/work/pinned_state.py) checks a
closed `pin` object for the Run and assignment. Both carry the process ID,
version and fingerprint plus the snapshot ID and checksum. The assignment
also carries the current stage, stage status and capsule checksum. A v2
continuation stores its own ID, version, status and exact `work` reference.

`SqlWorkRepository.pinned_work` takes Run, assignment, context and
continuation IDs. It returns their checked links, ordered memberships, the
stored statuses and revisions from one read transaction. Different continuation
IDs can refer to the same Work. A stored status and verified SQL links do not,
by themselves, establish readiness or authorize resumption. The method neither
selects a continuation nor resumes Work.

[Write tests](../../tests/work/test_pinned_state.py) cover the store binding,
expected revisions and atomic membership checks. Stage and status can change.
Replacing a pin, dropping it or breaking the last link aborts the transaction.
Until cutover, Work files remain authoritative. The file owner still checks
the original documents, unique membership, capsule bytes and current access.
SQL preserves repeated positions for inspection. The C1 rehearsal below
checks a separate restore. Cover every writer before switching ownership.

## Inspector observations (B5)

[observe_attempt](../../src/processforge_core/runtime/inspector_observations.py)
uses one exact execution record, current access and a dependency identity.
Evidence matches the attempt, generation, revision, launch token, process
identity including birth ID, and dependencies. Missing access or a different
key yields an unavailable observation. Exit, history position, reported
collection, verified capture and semantic acceptance are separate facts.
An earlier SQL refusal remains visible. Only current recovery evidence
can confirm a hold. If a new receipt invalidates the hold before capture
completes, collection can be pending again. Missing evidence stays unknown.

The caller supplies time in UTC seconds. `RetryFailure.record` counts actual
failed checks of the same version and reason, retaining the first and latest
times, latest evidence reference and next check time. A poll during the
delay leaves the count unchanged. A new version, changed dependencies,
an explicit action or reaching the deadline calls for a fresh check.
[Tests](../../tests/runtime_state/test_inspector_observations.py) exercise
these rules against execution records. Scheduling, persistence and admission
remain with their owners.

## Inspector tick series and delivery (B6)

[ProcessEventRecorder.admit_tick](../../src/processforge_core/agents/process_events.py)
accepts a completed tick, the bytes rendered by its report owner, an expected
revision (zero initially) and a [TickPolicy](../../src/processforge_core/runtime/tick_summary.py).
This internal operation requires the prepared project database and the separate
[inspector_ticks schema](../../src/processforge_core/runtime/tick_projection.py).
It installs nothing. The supervisor still uses its existing path until C2.

Every new event ID receives an admission with the original payload hash. In the
same transaction the journal advances the current series and queues any required
delivery. A new series records its first and last times, IDs, count, recovery
reasons and report reference. A repeat advances the last time and count.
Starting or collecting work, a changed result or binding and a return from B
to A are full observations. Supply the live Inspector identity and the exact
attempt versions from B5. With unknown evidence, retain full observations.

Full signals include the first observation, changes, explicit diagnostics and
the agreed heartbeat. When history is enabled, only these signals need full
event rows. With history off one current summary slot is reused. Each selected
route receives every pass unless all selected routes agreed to a maximum gap.
An exact subscription and a wildcard are both relevant. The smallest agreed
gap bounds the interval. A change to any selected route's agreement starts
a new series even if the minimum is unchanged. Set `next_pass_within_seconds`
only when the owner can bound the time to the next pass. Skip a delivery
only if that pass can still meet the deadline. A nominal scheduling period
alone does not guarantee this. Without the bound, deliver every pass.
No existing subscription opts in automatically.
The dispatch owner retains the original routes and independent local receipts.
A replay with the same body retries outstanding delivery without advancing the
series. A different body for the same ID conflicts. Local publication is
distinct from external acceptance.

After commit, use `current_tick` and `replacement_for` with the writer's trusted
path. A missing or outdated report can be restored from the one current copy
even after restart with history and hooks disabled. An unchanged file costs no
rewrite. The latest confirmation time lives in the summary. A replay returns
no new summary. Read the current view before repairing the file.

## Checked package catalog (B7)

[ProjectPackageCatalogReader.checked_index](../../src/processforge_core/resources/project_packages.py)
requires a fresh [CatalogAccess](../../src/processforge_core/resources/context_dependencies.py)
from the owner on every call. The owner checks access for the specified roots
and supplies current policy and resource revisions and a full context check.
Supply ordered `workplace_roots` triples (ID, resolved path, status) and
the resolved explicit `project_paths`. Both selections must agree with the
live declarations before reading any listed package. After a selection
change the owner must authorize the new selection.
The compact context response is insufficient. The regular snapshot builder
continues to call `index`, avoiding recursion.

Keep the decision and discovery within the package publication checks. An
unfinished switch, generation change, missing active pack, incomplete read,
denied policy, stale marker, expired snapshot or mismatched ID and digest
prevents reuse. A malformed root list or an ID mismatch for a package
provided by a process pack also fails the read. The reader rechecks the
snapshot bytes, expiry and stale marker before returning either result.
It compares the ordered resolved roots and actual
manifest bytes, including files replaced without a timestamp change. Pass at
most one previous result. Its `index()` returns an independent copy. A hit
avoids rebuilding the index while retaining membership, content and access
checks. Catalog entries cannot authorize a resource operation.

To exercise both paths in the source checkout, use the test environment below
with the repository root, `src`, `tools` and `tests` on `PYTHONPATH`.

```sh
python -m pytest -q -s -ra -p no:cacheprovider tests/runtime_profile/test_tick_summary.py tests/context_parity/test_catalog_dependencies.py
```

## Runtime metrics and reporting (B8)

[read_metrics](../../src/processforge_core/runtime/metric_queries.py) reads an
explicitly selected Workplace and its published Host registry. It checks the
project routes once. Registered sessions come from the registry count. Ledger
presence and Director leases use bounded current keys and the transition
needed to validate each key. At the deadline a presence is stale and an active
lease has expired. The legacy presence reader still includes equality in its
online window.

The caller supplies the current authorized source for each project and group.
Work counts validated, live Run rows in `blocked` and `in_progress` through
the status index. Execution counts the current set. A prior observation must
match the project, group, Runtime instance, database UUID, A1 generation and
storage generation. The limit defaults to 128 per owner. The next row can
prove incomplete coverage. A failed query affects its own group. An incomplete
route check prevents exact totals for the affected groups.

[report](../../src/processforge_core/runtime/metrics.py) takes explicit time and
performs no storage reads. For each project, age starts at its observation
and lag measures how far it predates collection. Missing, invalid, unavailable
and stale groups contribute nothing. A fresh partial observation contributes
a lower bound. In [v1](../../schemas/runtime-metrics.schema.json), incomplete
groups keep `counts` null and `observed` contains confirmed contributions.
The oldest included time governs the saved snapshot, even for zero counts.
The lifetime is 45 seconds by default or `max(5, 4.5 × interval_seconds)`.
Project coverage, service health and a shared scheduler error are independent.
A report cannot confirm event acceptance or delivery, or authorize shutdown.

Until C2, the running observer uses `collect` and the existing storage selectors.
A refused execution selection makes workers partial and leaves the remaining
routes eligible within the original budget. Guarded shutdown still performs
a fresh check. Exercise both paths in the test environment below.

```sh
python -m pytest -q -p no:cacheprovider tests/runtime_state/test_metric_queries.py tests/runtime_state/test_metric_reporting.py
```

## Ownership for B1–B8

The table maps modules under `src/processforge_core/` to their target
responsibilities. Each owner provides its own schema descriptor where needed.
[Decisions D01, D14 and D15](../architecture/README.md#records-and-documents)
place complete Work records and the artifact registry in the project database.
Workplace owns shared coordination and bounded summaries. Search remains
derived. Each owner uses its existing database.

| Slice and module | Identity and admission rule |
| --- | --- |
| B1 · `agents/presence.py`, `agents/presence_repository.py` | Ledger, Workplace + agent + exact session. Track source, generation, confirmed time and freshness deadline. Distinguish online, stale, checked out and unknown. Session-only lookup must be unambiguous. Coalesce only equivalent accepted signals within the same second. Keep an explicit change of task. Silence is no heartbeat. Reject late, replayed or refused signals that would reopen a closed generation. |
| B2 · `agents/director_leases.py` | Director, Workplace + scope + lease ID. Bind holder and issue version to grant, renew, release, revoke and expiry. Check expiry at the protected operation even if the sweep is late. Activity cannot extend rights. A stale check cannot overwrite renewal or a new issue. Core update leases have a separate purpose. |
| B3 · `work/schema.py`, `work/repository.py`, `work/pinned_state.py` | Work, project + Run + exact assignment. Preserve context ID, checksum, pinned process, stage, continuation ID and links. Keep active, waiting and terminal selections consistent with the pinned process. Index active Run and assignment lookups. Preserve pending publications and their replay order. |
| B4 · `runtime/due_queue.py` | Scheduler, owner + project + job + subject key. Track ready, delayed, claimed, changed during claim and completed. A claim carries revision and expiry. Coordinate shared queue responsibilities with [#188](https://github.com/WebTolk/process-forge/issues/188). |
| B5 · `runtime/inspector_observations.py` | Inspector, project + Run + assignment/task + attempt. Verify process ownership beyond PID. Track liveness, terminal result, outstanding collection, recovery and acceptance separately. Unknown activity prevents an unsafe restart. Collection may remain due after exit. |
| B6 · `runtime/tick_summary.py`, `runtime/tick_projection.py`, `agents/process_events.py` | Inspector summary by project + Run or tick scope. Project recorder owns admission by event ID and delivery by event + target. Separate observations, transitions, pending dispatch and local publication receipts. |
| B7 · `resources/project_packages.py`, `resources/context_dependencies.py` | Catalog by package ID, resolved resource by package + resource + instance. Bind the derived view to project, roots, pinned snapshot ID and checksum. Recheck membership, content, policy, revocations and binding. Uncertain freshness cannot establish authority. |
| B8 · `runtime/metric_queries.py`, `runtime/metrics.py` | Workplace summary by Runtime instance + project + metric group. Expose age, coverage, lag and failed projects. Separate server health, project availability, ingress and delivery. A partial count is a lower bound. Reauthorize actions at the owner. |

## Writers and replay to account for before a switch

This inventory describes repository entry points at the
[A0 baseline](https://github.com/WebTolk/process-forge/tree/a11bde5717b1ca0da5f2fddce036087ad934cba6).
CLI handlers below live in `tools/processforge.py`. Host and Runtime adapters
live in `tools/pf_runtime/`. Check external writers separately at migration.

| Area | Existing publication paths and limits |
| --- | --- |
| B1 | Check-in, heartbeat, checkout and `update_stale_agent_presence` use `write_agent_presence` and `write_current_session_refs`. Agent status, the scheduler, availability via `checked_in_agents`, Ledger diagnostics and `workplace_state_payload` can trigger stale marking. Hook ingress via `ledger_from_event` and a bound MCP heartbeat reach native handlers. The Host can also call `command_agent_heartbeat` for a matching open session during hook processing. `AgentWorkplaceRegistry.agent_heartbeat_recorded` checks duplicates. `remember_session`, registration and legacy import also populate `HostRegistry` routes. A route can outlive checkout. Direct heartbeat needs the closed-generation guard before adoption. |
| B2 | Grant (including handoff and batch assignment), release and revoke call `save_lease`. `mark_expired_agent_leases` writes stale directly after rereading. Runtime reaches the Director tick. Include `ContinuationRecordReader.writer_check` when switching authority. Today's lease file alone does not provide issue fencing. |
| B3 | CLI and MCP reach `ProcessExecutionService`. Start uses `WorkStartPublicationService` including replay. Transition evidence, `WorkTransitionCommitService` and `CompletionIntentReplayService` publish assignments and Runs. Include `CancellationReplayService`, `ContinuationPublicationService`, session selections and the legacy continuation path. Also cover run create/complete, task create/start/complete and driver selection during preparation. `SqlWorkRepository.apply` and the schema exist. Their presence does not establish active SQL ownership of Work. |
| B4–B5 | `RuntimeSchedule` tracks completion in memory per job and scope. CLI and MCP worker operations, status reconciliation and `supervisor_tick_result` can write observations or collection. Include `write_agent_run_state`, preparation retry, `SQLiteExecutionRepository` reservation, observation, stop and collection, migration import and recovery. Confirm which representation owns each attempt before use. |
| B6 | `supervisor_tick_result` writes the report and emits the tick. Worker preparation and recovery emit the prepared event. `ProcessEventRecorder` admits and dispatches, `RuntimeHookDispatcher` calls `publish_outbox` in the outbox publication branch, and the Host retries pending events. Raw ingress uses `RawHookJournal.accept/finish`. Deferred capture uses `HostRegistry.put_capture/acknowledge` and a separate raw receipt. |
| B7 | `PackageManifestWriter` publishes package records. `build_project_context_snapshot` resolves the catalog. Setup, repair, mode changes, refresh and session refresh can reach `write_project_context_snapshot_outputs` and `SessionMetadataWriter`. `project-context-mark-stale`, update apply and rollback can call `mark_project_context_stale` for affected snapshots. Honor a manual stale marker on cache hits even if package membership and contents are unchanged. `project_context_check_result` and prepared input authorization verify current dependencies at use, including collection. Keep the operation's pinned configuration separate from live access checks. |
| B8 | `RuntimeProcess.metrics_loop` calls `registered_projects` and `publish_metrics`. Core `collect` builds the snapshot. `RuntimeServiceStateStore.write` publishes service state. Monitor `collect_snapshot` and metrics `project` check freshness and instance identity. A successful job may yield partial coverage. Neither readiness nor a current heartbeat proves fresh project metrics or completed delivery. |

In B7 the order of publication matters when an operation fails.
`write_project_context_snapshot_outputs` writes the pinned generation,
the current YAML and the Markdown view of the project snapshot. It then
removes the stale marker if present. Next it publishes the derived Workplace
snapshot and writes the separate `Project Context Refresh Report`. The absence
of a marker does not establish that either of these last two writes completed.

### Work mutations outside the main transition

Follow aliases and recovery paths to the same writer. Include these B3
operations in the cutover even when the command appears to produce a report.

- `iteration-add` and `iteration-complete` call `save_task`. Adding an active
  iteration can also set the assignment to `debugging` or `in_progress`.
  This does not refresh the task status embedded in the Run.
- `orchestrator-plan apply` and its aliases, including
  `orchestrator-shell-plan-apply`, can create missing documents and save
  `run.runtime`, the assignment driver, access, dependencies and policies.
  `materialize_plan_overlap_policy` can separately save `non_overlap`.
- `run-summary` updates `final_artifacts` and the emitted-event list through
  `save_run_locked`.
- On the compatibility path, `supervisor_tick_result` can call
  `sync_failed_worker_lifecycle` to record a failed assignment and update its
  status in the Run. It leaves terminal assignments alone and skips this
  synchronization when either document contains `process_execution`.
- Collection via CLI, MCP or Inspector calls `command_task_complete` only
  for a compatibility pair without `process_execution`. Governed Work uses
  the result as evidence for a separate transition. Inspector can collect
  results and synchronize failures even when starting a worker is disabled.
- `handoff-start-target-run` calls `command_run_create` if the target Run file
  is missing. It records the binding in the handoff in either case.
- For drivers other than Codex Exec, preparation can save model and reasoning
  settings before checking capsule freshness. Plan application can also write
  before failing. Cover completion intent replay and evidence saved during
  incomplete transitions.
- Initialization and `project-init-repair` with `restore_deterministic_artifacts`
  can publish the `first-assignment.yaml` template. When repair preserves a
  differing file, it writes the proposed version with a `.candidate` suffix.

## Delivery and recovery requirements

Preserve `supervisor.tick.completed` and `worker.run.prepared` from the
[supervisor process](../../processes/core/process-supervisor.yaml). Optional
event history and raw logging cannot suppress admission, required verification,
receipts, rights changes, pending delivery or transitions. Keep first and last
observation, count, reason and result reference for a repeated observation.
Before compacting a heartbeat, confirm cadence and payload with every consumer,
including wildcard subscribers. Track rows, bytes, outbox growth and report
frequency separately. Keep full diagnostics available. A1 authorizes no deletion.

`ProcessEventJournal.append_for_dispatch` can persist admission and one
`pending_dispatch` record with fixed routes. Selection by subscription can
include a `command` hook. For example, an outbox route and a command can yield
one envelope with a local publication receipt keyed by event and target,
plus one `skipped` result in `.skipped.json`. The latter runs no command.
A normal return from the dispatcher completes the pending event as a whole,
even with a skip. A partial failure can cause a retry of the entire event.
Neither a skip nor a local receipt confirms that a recipient applied an effect.

On a duplicate event ID, ordinary journal admission returns without comparing
the stored payload hash. Dispatch can still retry the original pending event.
Migration checks that hash for conflicts. A1 requires a conflict check on every
reused message ID and a separate acknowledgement for each target.

With outbox enabled, even `webhook` and `webhook_future` routes produce local
envelopes. A `written` receipt binds the route and envelope contents. A retry
checks both. For legacy records without targets, the first retry binds the
selected routes. An empty selection at that point raises an error.

`chat-export --target wtaicc --outbox` writes its file directly without a
paired receipt and records the source event with `dispatch=False`. The
subsequent `hook.dispatched` event uses normal routing. The `hooks-dispatch`
command can also emit this event with skipped actions. Check the actual outcome
for each target.

Work also has transactional `work_events` and `work_outbox` steps. Verify actual
consumers, duplicate handling and confirmation paths before reusing or adding
a journal. Distinguish the retry scan position, raw ingress receipt and local
publication receipt.

A1 models one addressed intent per change. For fan-out, B6 must keep one domain
transition and persist the route set with distinct stable message IDs and
receipts per target. Do not call `apply` once per subscriber on the same key.
A single receipt cannot clear outstanding targets. A change cursor covers a
source's complete ordered stream. A target-filtered pending page may have gaps.
Never advance another target's progress or discard an earlier unconfirmed item
on the strength of the highest position seen.

Across project and Workplace databases use at-least-once delivery. In one
destination transaction deduplicate by source binding and message ID, record
the outcome and advance that consumer's safe position. Transfer a bounded
summary and a reference. Acknowledge only after commit. If the recipient
crashes before commit, redeliver. If confirmation is lost after commit, repeat
the receipt without repeating the effect. External effects need their own
idempotency mechanism. Separate SQLite databases in WAL mode do not provide
one atomic commit across both owners.

Wake on change or the nearest deadline. Combine repeated checks per key.
Reserve a small batch, leave the transaction before file, process or network
I/O, and reject stale results. A change during a claim leaves a further check
due. Recover expired claims and outstanding work by index on restart or lost
wake-up. Use bounded reconciliation, per-project budgets and fair rotation.
Back off an identical failed collection until the deadline, changed dependency
or explicit action. Never defer revocation while backing off.

## Cutover and verification

**The design is approved. Work has not switched owners.** B3 currently reads
selected metadata and checks links. C1 also copies full Run and assignment
values into an isolated database. Until cutover, PF reads the original YAML
and checks for external edits. The rehearsal grants no write access.

The [Work read and write inventory](work-cutover.md) identifies clients
to exclude at cutover and describes how to test the old version under lock.

Before cutover, test reads and writes through the CLI, MCP, Runtime and the
Garage library, including 1.4.0 clients, cancellation, continuation and
recovery. Verify that an older client cannot write a competing state.
Reconcile all assignment fields, including parameters, access constraints
and history, as well as links to the original capsules and artifact files.
After cutover, Runtime must query lists and current statuses from the database
without scanning files. Before acting on a selected Work, PF must still
verify its exact capsule and current permissions.

1. B owners test adapters independently. Preserve Garage and the current
   [ownership decisions](../architecture/README.md) D01, D02, D08, D09,
   D11, D14–D17 and D19. Establish file-client compatibility before cutover. The
   [schema migration proposal](../audits/sql-schema-migrations.md) is not
   an installed migration facility.
2. C1 checks access, identity, generations, schema readiness, external edits,
   old writers and restorable backups per owner. Fence mutations before import.
   For B3, fence every legacy write path, including recovery and compatibility
   commands. Redirect them to the new owner only at cutover.
   Preserve stable IDs, ordering, links, values, checksums, receipts and pending
   intents. Checkpoint and reconcile before switching. If migration stops
   before cutover, follow the original owner's recovery rules and use the last
   confirmed checkpoint, if one exists.
3. Commit one authority switch per owner. Refuse an obsolete writer or replay
   against a new binding. If interrupted after cutover, resume from the durable
   checkpoint on the recorded side of the switch. Rolling back after new
   writes requires explicit reconciliation. Only after cutover can compatible
   files serve as read-only projections. Never enable dual writers or switch
   ownership on an ordinary read.
4. C2 owns composition, host wiring, CLI/MCP and shared schema registration.
   C3 checks platform behavior, upgrade, recovery, load, delivery and concurrent
   writers on actual stores. Repeat the profile with isolated project failures,
   missed notifications, stale claims and subscriber retries.

## Rehearsing a project Work import (C1)

[ProjectWorkImport](../../src/processforge_core/maintenance/work_import.py)
checks a stopped project on separate copies. The original Work files remain
authoritative during rehearsal. The service has no CLI, MCP or automatic
startup path. An operator can inspect the restored catalog through the B3
readers. The rehearsal grants no permission to run or resume Work.

### Prepare three independent directories

1. The host excludes all writers, including recovery and compatibility commands,
   and verifies the project, access, source generation and backup provenance.
   Keep the original and a complete cold backup. On a separate project copy,
   explicitly apply the Work, selection, migration and full document schemas
   (`SCHEMAS`) with `SchemaManager.apply`. Preserve the project database UUID.
   Check the execution data and other tables against the pre-schema backup.
2. Close the prepared copy, make a complete cold copy of it and restore its
   `.pf/data/pf.sqlite3` as `work-rehearsal.sqlite3` in a dedicated directory.
   Leave the project manifest out of that directory. The three database files
   must initially match byte for byte. Links, overlapping roots, hot sources
   and an occupied Work catalog block the first import.
3. Keep the exclusion in force through each operation. A host callback supplies
   a fresh `WorkImportPermit` before reading the inputs and confirms it again
   before the final comparison. `plan()` binds the directories, host evidence,
   store identity, generation and file inventory. `apply(plan)` repeats the
   checks. The caller cannot grant access through a plan.

### Compare Work and recover

[The inventory](../../src/processforge_core/maintenance/work_inventory.py)
covers the manifests, database binding and bytes, Runs, assignments, capsules,
publication records, continuations, session selections and handoff packages.
It checks up to
10,000 files of at most 8 MiB each and 64 MiB total, excluding database bytes.
The host separately verifies the full backup, including resources, worker
prompts and artifacts. Resolve pending starts, transitions and cancellations
with the file owner before trying again.

A legacy project can have no `.start-publications` directory. When the
directory exists, both witnesses must be intact in the source and backup.
After recovery, keep `start-failure.json` with its original start. Its Run,
assignment and checksum must match the intent. Only `start-applied.json`
confirms publication.

[The catalog](../../src/processforge_core/maintenance/work_catalog.py)
preserves each membership position and its own status. A standalone
`first-assignment` retains its logical Run in history. Executable Work requires
one exact membership and the original capsule. A bound session is metadata.
The import does not resume a session or recheck current resource access.
The orchestration plan, its normalized copy and the configuration report
remain files. A worker capsule
captured later for a legacy Run (`legacy_run_new_context`) cannot establish
an original process pin. Such a catalog requires separate review before import.

Each Run and assignment has a [full record](../../src/processforge_core/work/import_records.py)
in `work_records@1`, keyed by project, kind and ID. It preserves the parsed
values, including unknown fields and array order. The source digest stays in
history. YAML formatting and comments remain in the files. The encoding
accepts JSON values with string keys, finite numbers and at most 64 nested
containers. Compact projections still have to fit CJ1. In particular,
each Run membership (`tasks[]`) includes its extension fields in that
projection. A fractional value or an encoded membership over 2 MiB stops
planning before any Work write. Nothing is silently dropped. A legacy
assignment without `process_execution` may declare `process` as an object
with an ID and a string version. The projection uses its ID and the full
record retains the object. This declaration establishes no execution pin.
Active lists use the compact indexes without decoding the full records.

The [continuation store](../../src/processforge_core/work/import_continuations.py)
in `work_continuation_records@1` preserves both document versions using
the same full record encoding. A v1 wait has no Work link or compact entity.
A v2 continuation also has a compact projection with its own ID, status and
exact Work link. The [session receipt](../../src/processforge_core/work/import_bindings.py)
in `work_bindings` must select a resumed v2 continuation with the same Work
link. Its session can differ from the assignment session. If the file owner
published the selection before the resumed marker, finish `retry_same_resume`
there before preparing new copies. The importer never infers a selection.

For each formal handoff in `handoffs/<id>`, the [catalog check](../../src/processforge_core/maintenance/work_handoffs.py)
reconciles `handoff.yaml`, `input-manifest.yaml`, `expected-output.yaml`
and `return-package.yaml`. A Run completion note alone does not count
as a handoff. The [return contract](../../src/processforge_core/work/handoff_contract.py)
checks the package status independently of the handoff status. A handoff
can be finalized without a return. If an interruption left a timestamp and
artifact list on the handoff while the package is still pending, repair
the pair with the file owner first. For a returned package, timestamps,
artifact order and repeated paths must agree. Identical repeated returns
cannot establish how many events occurred.

The [archive](../../src/processforge_core/work/import_handoffs.py) stores
the parsed handoff and return together in `work_handoff_records@1`.
A source Run can be a logical reference. An explicit target must exist and
match the target process. The import never invents Runs, evaluates agent
availability or grants leases. The host checks active writers and incomplete
leases separately before admission. Manifests stay in files. An artifact
path alone proves neither a content version nor current access.

Retain `receipt.handoff_proof(handoff_id)` on the host. On the restore,
`SqlWorkRepository.imported_handoff(proof)` checks the checkpoint, full
pair, projected fields and linked Run records in a single snapshot. It
returns `handoff` and `return_package` without reading source YAML.

**Artifact reference history.** During rehearsal,
[`work_artifact_refs@1`](../../src/processforge_core/work/import_artifacts.py)
binds each occurrence to the full Run, assignment or handoff body.
`plan.artifacts` counts occurrences. For example, two iterations that use
the same `work-log.md` produce two positions. Each list retains its order.
The `slot` identifies the location in the document, including the stage or
iteration index. A logical requirement can have just an ID. Matching copies
of the return list in the handoff package count once.
For a numeric file name in evidence, the importer reads the spelling at
that exact YAML position. For example, `42` and `052` remain different
paths even if the parser reads the same integer in both places. The full
document retains the parsed value.
A numeric zero can also mean no file was submitted. Only the writer's
record of handling the file distinguishes that case from a file named
`0`. Without it, an unverified digest cannot become a recorded version.

| `version` | What the source recorded |
| --- | --- |
| `reference` | A link or ID without a version |
| `declared` | A digest declared in the context specification |
| `evidence` | SHA-256 recorded when submitting evidence with a path |
| `handoff` | SHA-256 of the scope handoff at assignment creation |
| `pinned` | Input size and SHA-256 from the validated Work capsule |
| `unavailable` | Reason an optional source was unavailable at capture |

Capsule inputs follow assignment references as separate occurrences.
Digests never propagate to other uses of the same path. The registry does
not traverse output directories or open files through these references.
The material owner checks the content, pinned version and access rights
when serving a document.

Retain `receipt.artifact_proof(kind, owner_id)` on the host. Supported
kinds are `run`, `assignment` and `handoff`. On the restore,
`SqlWorkRepository.imported_artifacts(proof)` checks the owner, count
and digest of its positions under one snapshot. A known owner without
links returns an empty tuple. Unknown owners have no proof. A changed
reference blocks that group's read. Import retries compare every position
against the complete frozen input again.

The `work-catalog-rehearsal-v5` receipt covers all these records. A v1–v4
rehearsal requires a fresh prepared copy. This does not clear a prior host
reservation for the project or store UUID. Reconcile the previous attempt
with the host owner first. Preserve both sets of evidence. A conflicting
`start()` returns `work_attempt_conflict`.

The host can retain `receipt.proof(key)` for a Run, assignment or continuation
and `receipt.selection_proof(session_id)` for an explicit selection. On reopening
the copy, `SqlWorkRepository.imported_record(proof)` checks the store, generation,
checkpoint, full record and presence or absence of its compact projection.
`imported_selection(proof)` also checks the receipt, selected continuation and
Work links in the same read transaction. The host proof covers both parent
projections and the position and contents of the single pinned membership.
Other B3 reads can still report repeated positions. These point reads need
neither YAML tree. Recovery still requires a complete comparison.

[The repository](../../src/processforge_core/work/import_store.py) writes
the catalog, full records, history, selection indexes and checkpoint in one
transaction, including for an empty project. Before saving the checksum it
checks the read-only markers and the next sequence number. The plan counts
compact entities, memberships, continuations, explicit selections and handoffs
separately.
A catalog with compact entities has one applied import with the expected request
and receipt. A catalog with no compact entities has no such operation, even
when it contains v1 waits or handoffs.
The repository recomputes
selection rows and counters from the input and compares them with the stored
rows in batches. All checks run again on retry.
Ordinary Work writes stay blocked after reopening.
No events are sent. [Recovery tests](../../tests/work/test_catalog_import.py)
cover these cases.

- After an interruption or a lost response, obtain fresh host confirmation
  and retry the same plan. A matching checkpoint requires a full comparison.
  A fresh attempt requires a verified cold restore.
- Stop on conflicting evidence, changed input or a damaged checkpoint.
  Preserve the failed copy. Verify a separate restore with the original UUID.
  Never delete a journal to make a source appear cold.
- If both destination and local evidence are lost, an empty database cannot
  prove that no attempt occurred. Use the independent host record below.
  Before cutover, verify that rollback preserves
  subsequent writes and reconciles unfinished operations.

### Tracking a rehearsal outside the restore

[WorkImportAttempt](../../src/processforge_core/maintenance/work_attempt.py)
is an offline host entry point. Register `WORK_ATTEMPT_SCHEMA` explicitly
through `SchemaManager` on a prepared Workplace database in an independent
directory. Pin its identity and keep it through recovery. The host verifies
the cold copies, excludes all writers including old clients, and supplies a
fresh permit on request. Keep exclusive access across the entire operation.
The SQL record alone cannot stop a file writer.

1. Keep the approved `ProjectWorkImport.plan()` and a host-generated attempt
   ID (32 lowercase hexadecimal characters). Pass the host database, permit
   provider and ID to `WorkImportAttempt`. Call `start(plan)` only once.
   Read-only inspection must verify an unused restore before registration.
   An existing checkpoint cannot be claimed even for the same plan.
2. The host reserves the project, store UUID and attempt ID, generation,
   input hashes and counts. The project commits separately. After a full
   comparison the host records the verified result hash. No transaction
   spans the two databases. The record remains reserved after completion.
3. If interrupted, restore exclusive access and call `recover(plan)` with
   the original ID. This can confirm a matching result in the host database.
   It never populates the project. Missing evidence, a conflicting record or
   a return to an empty cold copy requires separate investigation. Preserve
   both stores. Never start a new attempt to resolve an uncertain outcome.

The [recovery tests](../../tests/work/test_work_attempt.py) cover competing
registrations and lost replies. The host must prevent loss or rollback of
its own record and verify continuity of exclusion. The standalone rehearsal
has no host record. Do not mix the two paths on the same restore. Neither
operation transfers authority or enables Runtime writes.

## Rehearsing a Workplace import (C1)

[WorkplaceImport](../../src/processforge_core/maintenance/workplace_import.py)
checks one frozen export of Ledger presence or Director leases in a separate,
prepared Host registry. This internal operation has no CLI, automatic discovery,
schema installation or route switch. Keep serving the original files. Work
and its capsules retain their current owners. The host must authorize the
exact inputs and destination, exclude old writers through commit, and verify
the binding and access of every file. An unknown writer blocks the operation.

1. Choose an input layout. Keep the source, backup and destination separate.
   Preserve fields outside the current projection. Do not split an inventory
   into several imports to the same stream.

   - The default takes two flat directories with identical names and bytes.
     Use JSON for presence and YAML for leases. A group of 1–1,000 v1 documents
     of up to 64 KiB each retains its original message IDs.
   - With `layout="workplace"`, provide the roots of a stopped Workplace and
     an exact cold copy. Obtain maintenance authorization and stop all writers
     before copying. The published Host registry must have ready history, a
     selector and an identity witness. All three registries require independent
     database, selector and witness files without WAL, SHM or rollback journals.
     The importer checks service state files and admission markers before reading
     them. Never copy a running database by file. Use the SQLite
     backup API for live databases. One owner can have up to 10,000 documents
     including duplicates and references, up to 64 KiB per document and
     64 MiB in total. The registry is checked separately in full.

2. Set `Source.database_uuid` to the destination registry UUID. Configure its
   stream generation and the observation time. The importer checks the original
   Workplace UUID separately. Call `plan()` and review the ordered names,
   SHA-256 digests, exact keys, normalized states and any selected history.
   A finished session marked online, incomplete evidence for an imported
   state or a second path to the same directory blocks import.
   `apply(plan)` repeats admission and comparison. A first revision identifies
   an imported state. Session generations and lease issues start at one in the
   new stream. No login, heartbeat or grant is inferred. Each lease entering
   the stream requires a full scope and capsule reference. The access digest
   grants no rights.
3. Keep the stream isolated from consumers. On interruption, repeat the same
   plan while the freeze holds. A transaction either rolls back or leaves a
   complete set of facts, indexes and pending deliveries. A retry checks them
   without resending. If any evidence differs, stop and investigate. Rehearse
   recovery by restoring the backup at the original location on the stopped
   test system and importing into a fresh registry.

### Offline authorization for the native layout

The trusted host authorizes the three roots before opening them and keeps
writers stopped across the transaction. On each plan and apply, including
retries, its verifier supplies a fresh
[WorkplacePermit](../../src/processforge_core/maintenance/workplace_access.py).
The permit binds the original Host store ID (32 hexadecimal digits), source
and backup roots, destination root and `Source`, observation time, maintenance
generation and private evidence. The host supplies these values independently
of the import. A bare `MigrationSafety` is sufficient only for flat laboratory
exports. An absent, revoked or incomplete permit stops a native import.

1. Supply every approved project ID and absolute root. The complete set must
   match the published Host routes before the importer reads a project. Each
   project must declare its ID and bind locally to the original Workplace
   manifest by absolute path. An unreadable project blocks this full offline
   operation. Normal Runtime isolation is unchanged. With 1.4.0, onboarding
   alone can leave a project absent from Host. Check registration before
   freezing the source. In an isolated fixture, `runtime-host status` with
   the explicit project and Workplace publishes the route. It changes Host
   state, so do not run it against the frozen input or its backup.
2. Ledger checks the binding of every record, including historical copies.
   An explicit project root must agree. The current reference in each project
   and its archived Workplace counterpart must be byte-identical or both
   absent. The importer never follows a path supplied by a session.

   For sessions without a project, supply `WorkplacePermit.workplace_sessions`
   as a `frozenset` of exact `(agent_id, session_id)` pairs independently
   authorized by the host. It defaults to empty. Never derive it from presence
   files. The project list must still match all published routes. With no
   routes, only confirmed Workplace sessions are eligible. For Director this
   set must be empty.

   A v1.4.0 CLI check-in without project or work scope writes six explicit
   empty strings in `project_id`, `project_root`, `project_root_ref`,
   `process_id`, `run_id` and `task_id`. Every copy must have these fields.
   Its `started_at` must match the latest such `agent.checked_in` for the
   pair. A subsequent project check-in invalidates that confirmation.
   After `agent.checked_out`, an open snapshot requires a new check-in.
   When pairs are authorized, each plan preparation, including revalidation
   during apply, reads the Ledger once in recorded order. A history entry
   alone never creates presence.

   An extra or revoked grant, incomplete scope or conflicting history stops
   the entire import. Preserve both input sets and check the login and logout
   history, session copies and host authorization. Do not skip a record or
   assign a project to it.
3. For Director supply one `LeasePermit` per state with the full lease key,
   exact agent and session, and independently confirmed capsule checksum.
   The importer checks the pinned Run, assignment, immutable Work capsule,
   start publication, declared readiness and complete file permissions.
   Active leases require an in-progress Run, membership and assignment.
   Work also checks that the granted permissions support the pinned execution
   mode. Read-only access suffices for a read-only task. An active task that
   requires code changes must have permission to write product files.
   An unverified active lease always stops the batch, even past its deadline.
   The importer checks each holder, session, capsule path and file permission
   separately. Within one admission, leases with the same project, process,
   Run, assignment and independently confirmed capsule checksum share one
   check of the Work documents. Any active member requires active readiness.
   The check grants no right to run Work and reads no live provider lists.

The plan incorporates a digest of the evidence and checked project documents.
Changed evidence invalidates the plan even at the same generation. Use a new
plan only after reconciling changes. A previously populated stream still
requires exact replay. The importer neither issues maintenance permissions
nor stops unrelated legacy processes. Keep all normal clients offline for cutover.

### Historical Workplace inputs

For Ledger, check every variant in `runtime/agent-presence` and every reference
in `runtime/current-sessions`. The key combines the agent and the exact session
ID. The canonical record takes precedence. Without it, historical variants
must agree. A newer observation in a shadow copy, a potential reopening of a
closed session or a conflicting current reference blocks the import. For Director,
check `runtime/agent-leases` under the v1 writer lock. The name must match the
lease ID.

The private inventory records relative names and digests for every copy.
SQL receives a single initial revision per state key. Its message ID incorporates
the approved inventory digest. Normal lookups use the key independently of
historical names. Ledger history, receipts and cached routes stay in the
source registry. A cached route never creates a session. Restore a cold copy
at the original root with the original UUID. The rehearsal destination has
its own UUID and cannot replace the production binding.

### Keeping closed Director documents as history

Both internal operations accept an explicit `archive_ids` set for native
Director input. The default is empty. A v1 handoff may lack a task or capsule,
and a batch lease may lack a session. Preserve an already closed document
without filling these gaps. Missing evidence for any unselected document
still stops the whole import. Flat exports and Ledger reject archive selection.

1. Select only v1 `released`, `revoked` or `stale` documents. Check the original
   ID, filename, fields and timestamps. The recorded closure must fall between
   issuance and observation. A `stale` observation must also cover the deadline,
   including when v1 recorded a negative lifetime. Elapsed time alone never
   changes an active record into history.
2. Obtain independent host confirmation of every selected ID, status and
   SHA-256 digest of the original bytes. Supply exactly those
   [ClosedLease](../../src/processforge_core/maintenance/lease_archive.py)
   entries in `WorkplacePermit.closed_leases`. Never derive approval from the
   candidate plan. Omit these IDs from `leases`. Repeat authorization on every
   call, including after commit. A missing, changed or extra approval blocks
   the entire operation.
3. Review `ImportPlan.lease_history` alongside the ordinary manifest. The same
   SQL transaction stores the original UTF-8 documents in source order under
   `director_lease_archive` and their count and checkpoint under
   `director_lease_receipt`. These private history records grant no rights
   and create no current state, deadline or delivery. An archive-only import
   leaves the stream at position zero. Check both the receipt and every
   document on replay. Keep the original cold backup for recovery.

[Archive tests](../../tests/runtime_state/test_lease_archive.py) cover both
destinations, withdrawn confirmation, interrupted writes and damaged history.

[The tests](../../tests/runtime_state/test_workplace_import.py) exercise the
repositories and the refusal paths. Scheduling and service integration
remain separate steps of [#235](https://github.com/WebTolk/process-forge/issues/235).

Set `PF_TEST_WORKPLACE_SCALE=1` in the environment when running
`test_native_inventory_scale` to check a complete import of 5,000 sessions.
The regular run checks the same scenario with 32 sessions.

## Switching a Workplace owner in place (C1)

[WorkplaceCutover](../../src/processforge_core/maintenance/workplace_cutover.py)
is an internal, offline Core operation for Ledger presence and Director leases.
Keep both owners out of service throughout. C2 still has to connect the normal
readers and writers. There is no cutover command. Do not run this on a working
installation or restart an old client after either switch.

1. Authorize the original Workplace and a separate cold copy. Stop all clients,
   including hooks, Runtime and any process with an open file. Prevent restarts
   through commit and verification. Workplace admission alone cannot stop 1.4.0.
   A 1.4.0 `runtime-host status` can change Host data. Publish routes before
   copying. Never use that command as a probe during maintenance.
2. Complete one owner at a time. Take a complete cold copy **before each
   owner**. If a switch is interrupted, finish or reconcile it first. Starting
   another switch would invalidate the first owner's recovery point. Keep the
   first copy. For the second owner take a new copy including the first commit,
   its saved directory, plan digest and closed path. Core checks that evidence
   and the first owner's generation and position against its receipt before
   allowing another publication. The host verifies the complete backup and
   preserves permissions. Core compares the selected inventory, registry,
   selector and witness. Keep the existing UUID, ready
   history and SQLite DELETE mode. The same document limits and independent
   approvals as for the native rehearsal apply. In `WorkplacePermit` both
   `documents` and `workplace` name the original root. Use the original UUID in
   `Source`. The two owners have separate generations and positions.
3. Review `plan()` and retain its checkpoint and the host's attempt record.
   An existing empty directory gives position zero. A missing directory blocks
   the switch. `apply(plan)` repeats the checks under admission. Director takes
   and releases its old registry lock in the original directory before moving it.
   Core publishes the plan digest in `runtime/.agent-presence.cutover`, saves
   the directory as `runtime/.agent-presence.v1` and closes the old directory
   name with an empty regular file. Director uses the equivalent names for
   `agent-leases`. Preserve the archive, lock guard, evidence and both current
   session references. A recreated directory is a conflict.
4. Only then can one SQL transaction register missing namespaces, bind the owner
   and commit initial facts, current states, due times, pending deliveries, the
   Ledger session index, selected Director history and a `workplace_cutover`
   history receipt. Existing schema versions stay unchanged. A lost response
   permits a read-only replay of this exact result with the original copy
   and renewed approval. Reconcile later writes or acknowledgements separately
   before considering rollback.

A legacy status read can appear empty. `ContinuationRecordReader` still checks
lease YAML. Neither is evidence that the new store is ready.

### Interrupted offline switch

After a rename or a clean SQL rollback, keep writers stopped. Recheck the
archive, physical protection, original backup, plan digest and authority.
An interrupted rename can leave the old name absent before commit. Only the
same plan may complete it. Never recreate missing protection on a committed
owner. Check the [recovery tests](../../tests/runtime_state/test_workplace_cutover.py).

Any `-journal`, `-wal` or `-shm` file blocks both calls before SQLite opens.
An abrupt exit can leave a [hot rollback journal](https://www.sqlite.org/lockingv3.html#dealing_with_hot_journals).
Recovery requires separate, explicitly authorized maintenance.

1. Reestablish external exclusion and hold Workplace admission. Prove from the
   host attempt record that the exact interrupted pair belongs to this plan.
   Verify the original root, selector, witness, UUID, generation, approval,
   checkpoint, sealed path and cold backup. Stop for uncertain ownership, live
   processes, redirects, file aliases, WAL or SHM. A filename or header alone
   cannot establish ownership.
2. Preserve the interrupted Host including database and journal. Verify byte
   identity and physical independence of the retained and trial copies. Let
   SQLite recover the **trial pair** with unchanged names, opening it read-write
   without application writes. Require `PRAGMA integrity_check` to return `ok`,
   DELETE mode, ready history, the original UUID, no commit for this owner
   and exact pre-switch database and control bytes. Preserve any previous
   owner's commit. Stop on any discrepancy.
3. Only for the proven initial state and unchanged original pair, let SQLite
   perform the same recovery at the original path and repeat all checks.
   If an inactive journal remains, isolate the entire interrupted set and
   restore only a verified clean recovered set with all permissions and other
   files preserved. Never delete an unknown journal or copy an older database
   over later state. Start a fresh process, require clean paths and repeat
   `plan()` and `apply(plan)` against the pinned checkpoint.

## Preparing the recheck queue for the first time (C1)

Version 1.4.0 has no persistent queue to import. [RuntimeSchedule](../../src/processforge_core/runtime/schedule.py)
keeps the monotonic time of each completed attempt in memory. A new instance
checks Ledger once for the Workplace and evaluates Director, Inspector and
projection for each admitted project. The job reports in the service snapshot
lack the exact key, reservation and pending signal. Leave those reports, pending
captures and execution history with their owners.

Use [QueuePreparation](../../src/processforge_core/maintenance/queue_preparation.py)
only on an isolated, stopped Workplace. It prepares storage in the existing Host
registry. It does not start a scheduler, grant execution rights or switch clients.

1. Exclude all writers, including 1.4.0, through the end of the operation.
   Complete any interrupted Ledger or Director switch first. Take a new, full
   cold backup and retain its permissions. Record this attempt and the approved
   inputs independently of the registry. The host must attest to the backup and
   the freeze. The Core checks the selector, witness, database, published routes,
   ready history and evidence of previous switches.
2. Supply a verifier that independently returns a fresh `QueuePermit` for every
   call. It binds the original Workplace, separate backup, approved
   `scheduler.due_queue` source (Host UUID and generation) and maintenance
   approval. Save the result of `plan()`. It checks the input without changing SQL.
   A pre-existing queue, partial binding or incompatible schema requires separate
   investigation.
3. Run `apply(plan)`. One transaction in DELETE mode installs the missing
   namespaces, binds the empty queue at position zero and records a
   `workplace_cutover` receipt for this source. If the response is lost, keep
   clients stopped and repeat with the original approval generation, backup and
   plan. The same receipt, schemas, binding and unused queue must still agree.
   A surviving turn cursor proves prior use even after the last key is gone.
   Never reset the queue to repair a failed check.

If a journal remains, preserve the complete database and journal pair. Follow
[the separate recovery procedure](#interrupted-offline-switch) for the interrupted
transaction. B4 has no legacy directory to retire. Preserve any previous
owner's protection. Loss of all local evidence requires the host's attempt record.

After the first enqueue, use the existing binding for a normal restart. For
disaster recovery, reconcile later writes and outstanding workers before restoring
a verified, consistent Workplace at the original path. Preserve the UUID,
generation, reservation, next signal and project turn together. An expired
reservation permits another check. Confirm the exact attempt and current
authority with the owner before any side effect. See the [recovery tests](../../tests/runtime_state/test_queue_preparation.py).

C2 still has to connect the clients, reconcile eligible work with its owners
on startup and schedule bounded follow-up checks. Ledger and Director retain
their deadlines. Inspector must recheck the selected attempt and its evidence.
General job execution remains separate in [#188](https://github.com/WebTolk/process-forge/issues/188).

## Running the contract suite

Start at the root of a clean checkout in a fresh shell. Activate an isolated
Python 3.11+ test environment. Install the project dependencies and pytest in
that environment with `python -m pip install -r requirements.txt pytest==9.1.1`.
Keep pytest out of the runtime requirements.

In Windows PowerShell, set the import path for this shell.

```powershell
$env:PYTHONPATH = 'src;tools'
```

On Linux use a native filesystem for pytest fixtures. On WSL, a Windows
mount can round the file timestamps used by the Inspector tests.

```sh
export PYTHONPATH=src:tools
export TMPDIR=/tmp
```

Choose the first command for A1, the Workplace adapter, Ledger presence (B1),
Director leases (B2), Work links (B3), the queue (B4) and observations (B5). Choose the
second command to include the Host, scheduler and Inspector tests.

```sh
python -m pytest -q -s -ra -p no:cacheprovider tests/runtime_state tests/work/test_active_work.py tests/work/test_pinned_state.py tests/work/test_catalog_import.py
python -m pytest -q -s -ra -p no:cacheprovider tests/runtime_state tests/work/test_active_work.py tests/work/test_pinned_state.py tests/work/test_catalog_import.py tests/runtime/test_host_work_state.py tests/runtime/test_schedule.py tests/runtime/test_inspector_runs.py
```

The fixture in `tests/runtime_state/conftest.py` runs the common A1 examples
against the in-memory reference and a disposable SQL registry bound to the same
test identity. The reference keeps all facts and allows scans. The separate
[Workplace tests](../../tests/runtime_state/test_workplace_state.py) exercise
rollback after a writer exits before commit, indexed lookups, stale bindings,
missing positions, concurrent writers and a reader during an uncommitted write.
Retention, sender fairness, production cutover and performance at 400,000
historical attempts need separate evidence.
