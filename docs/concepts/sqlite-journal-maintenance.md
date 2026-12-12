# SQLite backup and journal maintenance

`journal-maintenance` is an explicit local operator command over the shared Core
maintenance services. It supports verified single-database backups, safe restore
to a new path, preflight inspection and import of legacy event/raw journals.
Run commands from the source checkout as shown below, or use the corresponding
installed PF entrypoint. All example paths are placeholders.

| Operation | Required options | Persistent effects |
| --- | --- | --- |
| `backup` | `--database PATH --output BUNDLE` | Immediately creates a new verified bundle. |
| `verify` | `--backup BUNDLE` | Validates the existing bundle. |
| `restore` | `--backup BUNDLE --destination NEW_PATH` | Immediately creates a new database. |
| `inspect` | `--project-root ROOT --workplace ROOT` | Checks journals; explicit `--evidence-dir DIR` writes quarantine evidence. |
| `import` | `--project-root ROOT --workplace ROOT` | Plans by default. `--apply` permits import and writes backups/evidence. Explicit `--evidence-dir DIR` can write quarantine during a plan. |

Every operation accepts `--json` and always prints exactly one JSON object to
stdout, including handled operation failures. Exit `0` means success or a usable
plan; exit `1` means refusal, corrupt/tampered input, verification failure or an
I/O error. Argument syntax errors retain argparse's exit `2` and stderr usage;
help exits `0`. Reports contain operator-selected private source and artifact
locations. Store them with restricted maintenance evidence before sharing a
redacted copy publicly. Error codes omit record contents and raw exception text.

## Public migration baseline

For 1.4.0 the previous stable release is 1.3.1. Start with the
[operator's upgrade sequence](../releases/1.4.0-migration.md). A successful
Core file update and a successful database migration are separate results.
Inspect the enrolled stores before choosing an import.

- [Consolidate an enrolled project](hook-journal-sqlite.md#upgrade-an-enrolled-project)
  with `--project-database` when its inspection calls for consolidation.
- [Inspect each history owner](hook-journal-sqlite.md#ownership-and-migration-of-other-journals)
  with `--history workplace` or `--history project`. Keep both existing
  Workplace databases, their original paths, backups and raw payloads together
  through recovery. Projects sharing a Workplace use one Workplace history.

The older 1.2.0 compatibility check also exercises a retained worker. The
importer preserves the original heartbeat bytes and uses versioned task
status to identify the latest attempt, including a re-prepared worker.

## Backup, verification and restore

Choose a new bundle directory whose parent already exists:

```sh
python -B tools/processforge.py journal-maintenance backup --database "DATABASE_PATH" --output "NEW_BACKUP_BUNDLE" --json
python -B tools/processforge.py journal-maintenance verify --backup "NEW_BACKUP_BUNDLE" --json
python -B tools/processforge.py journal-maintenance restore --backup "NEW_BACKUP_BUNDLE" --destination "NEW_DATABASE_PATH" --json
```

`backup` and `restore` write immediately and take no `--apply` flag. Existing
bundle directories and restore destinations are refused. The destination's
parent must already exist. Unsafe symlinks/reparse paths or unexpected bundle
members are refused by the backend.

A bundle contains `database.sqlite3` and `manifest.json`. The source is opened
read-only and copied with SQLite's backup API, including committed WAL data.
Verification checks manifest structure, members, stable SHA256 hashes and SQLite
`PRAGMA integrity_check`. Restore verifies the bundle before creating a new
destination, checks the restored database and retains the backup. Keep the
manifest beside its database; hashes detect changes against that manifest and
provide no independent signature or provenance guarantee.

Each backup is one database snapshot. Backups of multiple databases have
independent snapshot boundaries. Restore produces a separate database file;
installation cutover and selection of active databases use existing operator
procedures.

## Inspect before importing

Use an existing project with `.pf/process-forge.yaml` and an explicit workplace
root. Source discovery reads the project's legacy `runtime/events/events.ndjson`
under its PF flow root, former shared raw shards under the workplace's
`runtime/agent-events/raw/v1/`, and the supported project-local legacy raw layout.
Only raw records for the selected project qualify for import.

```sh
python -B tools/processforge.py journal-maintenance inspect --project-root "PROJECT_ROOT" --workplace "WORKPLACE_ROOT" --json
python -B tools/processforge.py journal-maintenance inspect --project-root "PROJECT_ROOT" --workplace "WORKPLACE_ROOT" --evidence-dir "NEW_QUARANTINE_DIR" --json
python -B tools/processforge.py journal-maintenance import --project-root "PROJECT_ROOT" --workplace "WORKPLACE_ROOT" --json
```

Inspect and import planning leave destination databases unchanged. Without an
explicit evidence directory, these operations create no lasting project evidence.
An explicit directory permits quarantine writes, including when preflight refuses
corruption. `inspect` has no skip option. Invalid rows produce status `blocked`
and exit `1`. Duplicate identity with different content remains an error even
when an import permits invalid rows to be skipped.

Quarantine preserves each invalid line's exact bytes, including NUL and line
endings. `manifest.json` records source, line number, byte offset, byte length,
SHA256, reason and the corresponding `records/*.bin` member. The report supplies
the manifest path/hash. Existing identical evidence is reusable only after
verification; conflicting evidence is refused. Keep the manifest and binary
members together, along with the unchanged source journals and operator report.

If scanning stops after capturing corruption, the retained
`manifest.incomplete-*.json` preserves the captured bytes and provenance with
`scan_complete: false` and a failure code. It does not certify the full source
scan. A completed manifest from an earlier pass stays intact. Import failure
evidence marks incomplete preflight explicitly; its counters do not certify a
complete scan. Identity conflicts and source drift still require investigation.

## Explicit import and repeat execution

Coordinate the cutover of legacy journal writers through existing operator
procedures before applying. Review the plan and retain originals and evidence.

```sh
python -B tools/processforge.py journal-maintenance import --project-root "PROJECT_ROOT" --workplace "WORKPLACE_ROOT" --apply --evidence-dir "MAINTENANCE_EVIDENCE_BASE" --json
```

Applying creates a unique operation directory under the explicit evidence base,
or under the project's `.pf/runtime/journal-maintenance/` by default. It preserves
invalid bytes even when import is refused. It creates verified backups of each
existing destination database before mutation and records missing destinations.
The destinations are `runtime/events/events.sqlite3` and
`runtime/agent-events/hooks.sqlite3` under the project flow root.

Skipping corruption requires an explicit operator choice after reviewing it:

```sh
python -B tools/processforge.py journal-maintenance import --project-root "PROJECT_ROOT" --workplace "WORKPLACE_ROOT" --apply --skip-invalid --evidence-dir "MAINTENANCE_EVIDENCE_BASE" --json
```

`--skip-invalid` also works with a plan, and never implies `--apply`. Valid IDs and
original envelopes are preserved. Successful import checks source stability,
SQLite integrity, unique IDs/counts, migration state and semantic replay. Repeating
the explicit import uses existing journal deduplication; already present records
are reported rather than inserted twice. Each applied attempt retains its own
evidence and backups.

The import report's `counts` distinguishes `read`, `valid`, `imported`,
`already_present`, `skipped` and `corrupted`. Inspect also reports `read_rows`,
`valid_rows`, `invalid_rows`, `skipped_rows`, `duplicate_rows`, blank/filtered rows
and per-kind totals. Valid rows include duplicates. Skipped import counts include
other-project raw records and corrupt rows only when skip was explicit; inspect
reports filtering separately. Corrupted records remain corrupted in evidence.

An interrupted import retains incomplete migration barriers and recovery evidence.
Use the retained phase/failure reports to review destination state before an
explicit retry. Required backup/evidence/verification failures remain failures.
Source drift or identity conflicts require operator investigation; there is no
force option or automatic source rewriting.

## Maintenance boundary

Maintenance preserves source journals and historical PF artifacts. It does not
repair project contexts, create/resume historical Work, change grants, update an
installation, or start/stop Runtime, MCP or other services. SQLite source/hash
checks detect observed changes; operator procedures control the writer cutover.
This CLI adds no MCP endpoint or shell passthrough.

The existing `tools/migrate-hook-journals.py` keeps its explicit plan/apply/skip
entrypoint as a thin delegate to the same maintenance service; its optional
`--evidence-dir` selects evidence storage. See
[Project journals in SQLite](hook-journal-sqlite.md) for journal ownership and
cutover context.

## Execution storage engine (R02 source slice)

The execution engine imports observable latest `status.json` snapshots into the
project main store. It preserves explicit project/run/task/attempt identity,
unknown compatibility fields and exact original bytes. Numeric attempt directory
names set allocation floors; their bodies are never used to invent history.
After explicit offline confirmation and accepted maintenance checks, directory-only
attempts are retained in
`execution_allocation_floors` without creating execution/head/current/history rows.
For example, `attempts/7` with no status imports zero executions and reserves 8 for
the first real allocation. Missing status never proves idle. Frozen provenance
includes every validated directory name, not just the maximum, so adding,
removing or renaming a lower directory also invalidates the plan. Skipped proved
historical snapshots retain their allocation floor. Historical completeness is
not claimed. Unknown/current activity, ambiguous names, source drift, foreign schemas
or an absent explicit manifest `project.id` refuse migration.

`ExecutionMigrationService` takes the database/repository/admission/backup
dependencies and a private typed `safety` verifier. Its
`ExecutionMigrationContext` pins project/workplace routing, project and store
identity, target, generations, plan and whole-inventory checksum. The supported
composition in `tools/migrate-storage.py` uses explicit offline maintenance:
`--offline-confirmed` records that the operator/updater has already stopped PF
and the other writers. Garage assigns that responsibility to the operator;
the Forge updater stops its managed PF executor.

The composition requires held maintenance admission, rejects a known live Runtime
or invalid Runtime state, and rechecks the selected roots, targets and
configuration before mutation. Freeze, resume and pre-cutover verifier calls
run under admission; missing, changed, invalid, active or unknown results refuse.
The retained `MigrationSafety` interface describes these checks. It does not
prove the absence of every historical writer or fence arbitrary old binaries;
those remain under operator/updater control.

Inspect/plan do not create a database or binding. Explicit evidence is contained
under the selected flow root's `maintenance/` directory. The manifest is streamed
in raw UTF-8 relative-path order; only 256 directory names or import records are
buffered. Read-only sorting may repeat directory passes for large fanout. Bodies
are bounded to 64 KiB; stdout/stderr, reports and prepared inputs are never read.
Only positively historical invalid snapshots may be skipped, with the selected
maintenance verifier's checks accepted; exact bytes, hashes and provenance remain
in evidence. Offline confirmation does not make unknown activity historical.

For an imported attempt, a valid `collection-complete.json` and matching
`collection-receipt.json` preserve `collection_state=collected`. The importer
checks their schema, receipt checksum, project/Work/attempt identity and the
prepared-input reference saved in the status. It reads historical metadata only,
without reopening outputs or executing collection again. Without a completion
file the state remains `pending`; damaged or conflicting proof blocks import.
Both receipt files enter the frozen source inventory and remain unchanged.

Apply publishes a pending `data/execution-storage.json` binding under admission
before database mutation. An existing store receives one verified WAL-aware
recovery backup. A source unit is one snapshot with its floor, or one floor-only
fact. At most 256 units are buffered per batch; import and checkpoint commit in
the same transaction even when the batch has zero ExecutionRecords. Checkpoint
counts all units (`counts.import_units`), while `counts.imported` counts snapshots
and `counts.floor_only` counts floor-only facts. Schema/source/count/FK checks,
exact floor parity before replay and no-op snapshot replay precede cutover. A separate, deterministic
`verification/` bundle reuses BackupPort to check SQLite integrity without
bypassing the public SQL session's prohibition on administrative PRAGMAs. Resume
verifies and reuses both evidence bundles; the verification snapshot never
replaces the pre-mutation recovery backup. SQL `execution_state` and the migration
ready marker change together in the sole CAS authority cutover.

Exact `migration_id`, `plan_checksum` and evidence select resume. Pending binding
blocks capable execution clients; there is no JSON fallback. After committed
cutover, resume repairs only the derived report and leaves indexed dirty heads
for the existing projection owner. Later status.json changes are never imported
as truth. Explicit `abort` removes only this engine's pending binding before any
target/schema mutation. Once import/schema commits exist, recovery rolls forward;
restore requires a new target and a controlled offline binding switch.

The command/parser adapters add `execution-inspect`, `execution-import` (plan by
default) and `execution-resume`. Apply needs `--apply --offline-confirmed` and
`--evidence-dir`; resume additionally requires exact migration/checksum selectors.
They emit one JSON object, with exit 0 for plan/ready, 1 for refusal and argparse 2
for invalid syntax. Without host composition/verifier they fail closed. Use the
supported storage migration entrypoint below for the composed offline procedure.

## Explicit storage migration and stable UUIDs

Storage migration is an explicit operator/updater operation.
`tools/migrate-storage.py` accepts `--project-root` and/or `--workplace-root`,
optional `--device-config`, and one of `--inspect` (default), `--apply`,
`--resume`. General storage apply and resume require `--offline-confirmed`.
The operator stops PF and all writers in Garage, and the Forge updater manages
its single PF executor. Exit codes are 0 for planned/ready, 1 for blocked/failed,
and 2 for invalid arguments.

Import event/raw journals with the command above, then run:

```text
python -B tools/migrate-storage.py --project-root PROJECT --workplace-root WORKPLACE --apply --offline-confirmed --json
```

Run this command to migrate the enrolled project's event journal in place
while its compatible Runtime is online.

```text
python -B tools/migrate-storage.py --project-root PROJECT --workplace-root WORKPLACE --project-events --apply --json
```

Import any legacy NDJSON event history for that project before applying. Use the
same roots and `--project-events --resume` after interruption. A verified v1 plan
keeps its original checksum, UUID, and verified backup. The online route
requires Runtime authority even if the command includes `--offline-confirmed`.
Finish pending recovery with the compatible coordinator before allowing a
predecessor to open that project's journal.

Ordinary Work/worker writes only check readiness and refuse legacy storage with
`storage_migration_required`. They do not launch automatic import. Pure reads
create no migration files. Existing stop/cancel/collection remain available for
recovery; they do not grant readiness for a new attempt.

Recognized existing events/raw/accounting/search stores receive only
`pf_store_meta`, `pf_schema_versions` and `store_identity@1`. Their original
application IDs, versions, domain SQL/constraints/indexes/FTS shadow objects,
rows/IDs/blobs and paths remain unchanged. Exact qualified schema fingerprints
are in `schemas/storage-migration-v1.json`; extra/foreign/future/drifting objects
refuse. The search baseline is meta version 6, application_id/user_version 0/0.
This is qualification of specific schemas, not all historical releases.

Project owners require explicit manifest project.id. Accounting checks its
existing `data/accounting/identity.json` origin_id. Other workplace targets require
a stable identity from a qualified host metadata source; a directory name or new
ID is insufficient. Main keeps the strict W2 envelope and only its execution
binding; no second legacy identity pin is created for main.

Each owner has `data/storage-identities.json`, with slots pinning kind, relative
target, scope/owner, UUID, state and plan checksum. An exact target selector first
persists its UUID in `data/storage-migrations/r02-storage-v1/targets/`; its immutable
plan and journal live under the checksum directory. No newest/first journal
selection or UUID remint is permitted. Pending publication precedes mutation.
A verified WAL backup is related to the source logical/schema fingerprint and
plan before metadata commits. Streaming typed row digests, counts, integrity and
FK checks prove parity; metadata is excluded from domain digests. Resume verifies
the same backup and source facts, including after a metadata commit with a stale
file journal. Each target commits independently; an already-ready target is not
rolled back when a later target fails. Original backup bytes are retained.

`storage_identity_access` holds the owner identity gate from before adapter open
through connection close. Ready verifies pinned UUID/owner/domain schema; pending
refuses, and unpinned metadata never remints. Internal backup uses the raw injected
driver without recursively entering migration. `new_store_identity` fences an
explicit writable initializer and publishes pending before file creation;
`add_store_identity` adds metadata inside its domain initialization transaction.
A failed initializer retains pending; retry uses the same UUID. Inventory never
creates absent unused stores. Rebuild must preserve UUID or use controlled rebind;
backup/restore preserve it.

The coordinator delegates execution snapshots, checkpointed import and the sole
SQL authority CAS to the frozen `ExecutionMigrationService`. It does not invent
history or duplicate that engine. Main resume uses a durable exact plan selector;
after cutover SQL stays authoritative and projection repair belongs to its owner.

The host pins one configuration snapshot, exact roots, stable owners and selected
targets. Explicit maintenance requires actual admission and rejects a known live
Runtime. It rechecks the same selection before mutation. This is cooperating
local maintenance under operator/updater responsibility, not proof that every
unknown historical process has been technically fenced.

Resume uses the same roots with `--resume --offline-confirmed`. Pending identity,
source/schema/transform drift, foreign UUIDs, unknown active executions and
changed recovery evidence still refuse. Plans remain bound to exact transform
hashes; changed code does not silently rewrite an older pending plan.
See [execution storage](execution-storage.md#explicit-migration-and-update-responsibility).
