# Runtime Model

![Run lifecycle](../assets/processforge-run-lifecycle.svg)

ProcessForge uses short-lived CLI commands by default. A command reads project
and workplace files, writes the requested artifact or runtime record, and
exits. The optional Runtime host and MCP facade are adapters around the shared
Python Core; `tools/processforge.py` remains the legacy CLI-adapter boundary.

## Choose the interface for your work

Use [Garage](garage-core.md) for context and governed Work through the existing
CLI or connected MCP. File-only work remains usable without a running service.
Enable the optional **pf-app-server** when workplace scheduling, worker
supervision and live operational views are needed. It is the long-lived PF
Runtime process reached through existing runtime/server commands.

The application host owns the stdio MCP connection. In Garage a backend
request starts a fresh Core child. With `coordination.director_enabled` in
the workplace, the bridge uses the running Runtime. After a compatible update,
the next request can use the replacement child or the restarted Runtime over
the same connection. [MCP routing and updates](mcp-updates.md)

## Durable project files

The file layout is the runtime contract:

- `.pf/process-forge.yaml` stores the project manifest.
- `.pf/contexts/` stores refreshed context snapshots.
- `.pf/runs/` stores run records.
- `.pf/assignments/` stores task and iteration records.
- `.pf/artifacts/`, `.pf/reviews/`, and `.pf/handoffs/` store evidence and
  delivery material.
- `.pf/runtime/events/events.sqlite3` stores optional event envelopes and required admission/verification state.
- `.pf/runtime/agent-events/hooks.sqlite3` stores project hook receipts, pending input and optional raw history.
- `.pf/data/pf.sqlite3` is the default bound store for worker attempts and current execution state.
- `.pf/runtime/agent-runs/` holds worker receipts, output and compatibility projections. [Execution storage](execution-storage.md)
- `.pf/runtime/supervisor/` stores optional supervisor loop state.

## Project raw ingress

The configured project database stores executions, normalized events, hook receipts,
quarantine and pending recovery input. The effective project logging policy controls
the separate private raw archive. Agent Ledger and Runtime service records belong to
the workplace.

Ingress performs indexed admission and current effects. It does not rebuild
command history or stage projections. History export/rebuild is explicit;
periodic stage projections refresh after file inputs or latest verification
facts change. Unchanged ticks inspect metadata without reparsing assignments
or hashing outputs. Work gates still verify current authoritative inputs.
See [SQLite journals and migration](hook-journal-sqlite.md) and
[logging configuration](../authoring/workplace-configuration.md#project-history-and-raw-hooks).

The release archive includes `src/processforge_core`, `tools/processforge.py`
and `tools/pf_runtime/*` source, but never workplace raw journals, chat
transcripts, quarantine data, event indexes or replay checkpoints.

The core CLI runtime does not require a daemon. Optional Runtime Host helpers
can run as short-lived file-first ticks, and the optional PF Runtime service can
run as a long-lived workplace process when explicitly started or installed for
Windows autostart.

Runtime drivers and the process supervisor are optional runtime helpers. See
[Runtime drivers](runtime-drivers.md) and
[Process supervisor](process-supervisor.md).

## Workplace Host registry

`runtime/pf-runtime-host/registry.sqlite3` holds the workplace's project routes,
session registrations and pending conversation deliveries. Admission, metrics and
the monitor read routes and a transactional count. The explicit `runtime-host status`
command can enumerate the full registration history. Agent Ledger supplies live
session identity and each project database supplies its execution state.

Fresh workplace initialization creates the registry before independent Ledger use.
For an existing workplace, the first admitted Host write imports the legacy `state.json` and the selected
pending-capture file. During a coordinated Core update, `runtime-host init
--workplace <workplace>` can perform this step before the first worker. Stop users of the old Host binary during the update. Original bytes are retained beside the
registry with a SHA-256 in each backup name. After verification, `state.json`
contains a small, fixed SQLite selector. Its identity witness and database belong
to the same workplace. Retry the same command after an interruption. If a source
changed or an established registry is missing, restore the matching workplace files
from backup before resuming activity.

## Distribution Root Versus Linked Project

From the distribution root, run:

```bash
python bin/pf.py release-test --root .
```

Inside a linked project, run:

```bash
python .pf/runtime/bin/pf.py doctor-project --project-root .
```

## Runtime Requirements

Use the canonical [requirements](../requirements.md) for Python, dependencies,
SQLite/local storage and optional app-server capacity planning. A writable
workplace/project and a UTF-8 capable filesystem are needed for mutations;
read-only operations retain their declared access boundaries.

Default Runtime usage does not require PowerShell, Git, a daemon, or a
background process. Git is only needed when the user wants version-control
integration or when development/release checks are being run. Optional PF
Runtime service startup is documented in
[Runtime autostart and MCP client setup](../getting-started/runtime-autostart.md).

## Runtime, Ledger, and MCP interfaces

PF Runtime is a workplace-scoped local lifecycle host, scheduler, and IPC
transport. It is not a second PF Core. Agent Ledger owns agent/session
presence and the canonical session-to-project binding; Runtime's project and
session maps are rebuildable caches only.

Each native MCP action has its own result containing the exit status,
operation data and command diagnostics. The driver catalogue and worker status
pass their data directly to MCP. The CLI writes its presentation to the
invocation's output stream. Director, Inspector and Ledger calls use the same
explicit output dependency and keep the Runtime process streams stable.

## Implementation reference: health and recovery

The following details explain diagnostics and recovery for maintainers; they
are not extra steps in the ordinary Work lifecycle.

Core `RuntimeSchedule` supplies the actual job periods: Ledger and Inspector
5 seconds, Director 10 seconds, projections 30 seconds. Host polling only checks
what is due. Each project has its own cadence, measured from attempt completion,
including failures; slow passes do not cause catch-up loops. Job faults remain
visible until that job is retried. Manual ticks keep their existing behavior.

Core `RunTaskInputReader.active_tasks` owns active-assignment discovery. It
validates current YAML bytes, retains small terminal headers, and loads full
active documents with a second status check. The bounded YAML cache shares
equivalent loader policies; its limits and caller mutation isolation are unchanged.
Ordinary agents use the public Work operations without managing these caches.

The `scheduler_alive` flag reports whether the scheduler thread is running.
A stopped scheduler, a Ledger failure or an untrusted routing registry
sets `health=degraded` even if IPC is still `ready`. Failures with no verified
local cause also require attention at the service level.

When one registered project is inaccessible, `runtime status` and
`runtime doctor` report a warning for that project. In JSON, each entry in
`project_warnings` identifies the project (`project_id`), operation (`operation`),
reason (`code`), observation time (`observed_at`) and suggested response
(`next_action`). The existing `project_errors` field groups errors by scope.
A successful retry of the same operation clears its warning. Project warnings
and shared failures can appear together. For example, `journal_migration_incomplete`
identifies an incomplete import in the affected project. Checking status leaves
the import untouched. The scope of `execution_source_invalid` depends on the
source. A damaged project journal binding triggers a project warning. A
damaged Workplace identity sets service health to `degraded`.

After processing a batch, the scheduler reports the number of failed
deliveries in `dispatch_failure_count`. A manual tick returns individual
failure details. If a shared database error interrupts the batch after a
delivery failure, status shows both the project warning and the service fault.
The original journal must confirm delivery of every pending event through
the last failed position to clear `dispatch_pending`. A successful page of
other events or an empty replacement journal cannot confirm recovery. Later
arrivals do not delay recovery.

The `runtime status --json` response describes the source and coverage separately.

| Field | Meaning |
| --- | --- |
| `status_source` | `live` means the running instance replied, `snapshot` identifies saved state and `unavailable` indicates insufficient state. The `last_status_error` field describes a failed live request. |
| `observation_status` | `complete` covers the entire sample, `partial` covers some of it, `pending` indicates an ongoing read, `stale` marks old data and `unavailable` indicates a missing result. The `observed_at` field records when the observation began. |
| `active_workers`, `active_agent_sessions` | A `null` count is unknown. Concurrent status requests share one observation with a bounded wait. |

When the process is running, a failed connection to `/readyz` produces
`last_status_error.error=readyz_transport_failed`. A response other than
HTTP 200 produces `readyz_http_error` and `http_status`. An HTTP 200 response
with `ready=false` means the service is still unready.

In Forge, a healthy project can start a worker using its unambiguous published
registration. The service revalidates the selected project and admission for
each operation. Before publishing a new registration, the registry verifies
the entire resulting set of routes, including additions via `runtime-host init`
and partial updates. Moves and guarded shutdown also require full coverage.
Unknown activity preserves write restrictions in the affected
project. Observation leaves project data and registration intact.

Worker failures and collection recovery requirements remain task results, visible
in each project's `inspector_result` under `last_scheduler_result`; they do not
degrade a successfully operating service. `supervisor tick` and Runtime-host
tick retain their nonzero exit/task status for failed outcomes. Runtime-host
tick additionally reports `scheduler_status` for operational health, without
repeating inspection or accepting a blocked collection. A successfully published
metrics sample is a successful job even with partial coverage; its unknown counts,
lower bounds and coverage issues remain explicit.

Runtime state and Host history publication use unique atomic staging files.
Failed write/replacement removes only that invocation's staging and preserves
the original error and destination. Windows sharing-conflict retry stays bounded
to the existing 50 ms admission window. Hook installation retains its configuration
backup while cleaning failed staging. No orphan scan runs on incoming hooks.
Forced process termination and filesystem cleanup denial can still leave files;
stale-file maintenance requires exact paths and verified inactive owners.
Singleton acquisition preserves live or unverifiable owners even when their
lock is missing or inconsistent. Dead ownership records can be recovered; a
live PID alone is insufficient evidence that an incomplete record is stale.

A routed session is recovered from the Ledger record's `project_id` and
`project_root`. A request or event that names a different project is rejected.
This keeps recovery after Runtime-cache removal and cross-project isolation
independent of the daemon.

Supported hook adapters normalize lifecycle and tool events received from the
client. They append PF events and delegate check-in, heartbeat and checkout
to Core. The MCP catalogue also includes governed Work start, state,
transition and cancellation, continuation, worker prepare/start/collect,
project initialization and repair. Each action declares its own selectors,
permissions and apply requirements. [Action discovery](action-discovery.md)

The MCP client launches the stdio server from its own configuration for each
connection. [PF Runtime MCP facade](runtime-mcp.md) · [Runtime autostart and MCP client setup](../getting-started/runtime-autostart.md)

## Declaration-driven technical projections

Process definitions may declare a stage `technical_obligations` entry. The
Runtime Host reads that declaration and writes only a separate generated file
under `.pf/artifacts/projections/`; it does not contain stage business rules or
edit semantic reports, handoffs, or output bodies.

The first projector, `required-output-readiness`, is bound to the
`process-supervisor` `collect` stage. It derives the current stage obligation
from the assignment, Inspector worker state, and required-output fingerprints.
Its view is `current`, `stale`, `missing`, or `invalid`. It can be rebuilt with
`runtime-host rebuild-projections` and verified without a daemon using
`runtime-host projection-doctor`.
