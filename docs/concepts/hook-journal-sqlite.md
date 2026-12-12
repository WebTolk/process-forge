# Project journals in SQLite

Project journals preserve hook acceptance and the facts used by Work checks.
They are private operational data, separate from public artifacts and reports.
Use the [requirements](../requirements.md) for supported SQLite and storage.

The `project_main` profile selects the accounting database, normally
`.pf/data/pf.sqlite3`. Worker executions, normalized events, dispatch queues and
native hook receipts share that database. The events and raw journals keep
distinct logical UUIDs, history counters and public cursor sequences.

With effective `logging.raw_hooks: true`, retained provider envelopes and
quarantine bodies are stored by SHA-256 under
`.pf/runtime/agent-events/raw-archive/`. Include this directory when backing
up a project with archived hooks. With archiving disabled, admission keeps the
input required for replay until processing completes. An explicit project
setting overrides the workplace setting.

Connections are operation-local, use WAL, explicit write transactions,
`synchronous=FULL` and a bounded busy timeout. SQLite serializes writers; this
supports an orchestrator and concurrent local executors without a server.
Use local storage: WAL does not provide a multi-machine network-filesystem
database. DB, `-wal` and `-shm` files are runtime data, never release material.
For a live backup use SQLite's backup API rather than copying only the DB file.

Admission IDs are unique in SQL. Appends never load previous history to find a
duplicate. Indexed methods provide ID/latest/assignment lookups, constant-size
stored counts and keyset pages (`after` sequence, `limit` 1–1000). The cursor
is the last returned sequence and gaps are valid. On a store bound to a
project identity, a library reader needs the configured storage host. Runtime
obtains it through `ProcessEventRecorder.event_journal_for_project`. Opening
such a journal by path alone can return `storage_host_required`. A page read
includes storage checks, the indexed query and decoding the selected records.
Explicit validation, export, migration and rebuild can visit the full history.

Raw acceptance commits before project effects. Cross-owner effects are
recoverable, not one cross-database transaction: deterministic IDs make retry
safe; pending raw input remains until completion; pending project hook dispatch
is retried by duplicate admission or the Runtime tick. External command/API
execution is not introduced by this migration.

`logging.raw_hooks` and `logging.events` follow the effective PFConfig for
the operation, including device, workplace and project settings. Disabling
history preserves minimal admissions, pending work
and latest verification facts. It does not suspend Work or chat delivery. The
existing transcript owner stores conversation bodies; event history refers to
them. These settings do not erase earlier data or promise physical secure erasure.
See [configuration](../authoring/workplace-configuration.md#project-history-and-raw-hooks).

For an upgrade, start with the [storage decision table](../releases/1.4.0-migration.md#4-check-existing-data).
Inspect existing sources before the first backup. Keep all original databases
in place until the selected owner's inspection reports `ready`.

## Ownership and migration of other journals

| Owner | Database | Journals |
| --- | --- | --- |
| Project | Selected project database, normally `.pf/data/pf.sqlite3` | Executions, process events, hook receipts, complete chat messages, session telemetry, authoring, diagnostic segments and completed worker output |
| Workplace | `runtime/pf-runtime-host/registry.sqlite3` | Project and session registry, Agent Ledger, resource events, usage accounting, unrouted hook receipts, learning exports, authoring, operator events and detached Runtime output |

Ordered records are in `history_records`. The columns `kind`, `stream` and `position` select one journal in order. Native usage, event and receipt tables retain their individual schemas. The `history_output` table stores byte streams by offset. Worker attempt attachments also retain the paths referenced by their execution receipts. Explicit exports and optional raw provider archives use private files.

For an existing installation, complete the enrolled database migrations below as applicable, stop writers, then inspect and apply for each owner. Pass absolute paths. The selected owner keeps verified backups and recovery evidence under `maintenance/history-v1` inside its storage root. Use `--resume` after an interrupted apply.

```bash
python tools/migrate-storage.py --history project --project-root <project> --workplace-root <workplace> --inspect --json
python tools/migrate-storage.py --history project --project-root <project> --workplace-root <workplace> --apply --offline-confirmed --json
python tools/migrate-storage.py --history workplace --workplace-root <workplace> --inspect --json
python tools/migrate-storage.py --history workplace --workplace-root <workplace> --apply --offline-confirmed --json
```

For a legacy Workplace with an Agent Ledger and no previous Host registry, the
offline Workplace history migration establishes the SQLite destination. It
preserves Ledger records and their IDs, and leaves presence records in place.
If there is evidence of a missing Host registry, recover that registry before
retrying. Keep writers stopped and use `--history workplace --resume --offline-confirmed`
with the same Workplace after correcting an interruption.

Before copying journal bytes, PF commits the complete set of source paths and
SHA-256 hashes through the Workplace database driver. Before that commit, PF
writes one immutable receipt in `maintenance/history-v1/initial-source-set`
binding all names and hashes to the exact Host state. When SQLite sources
exist, the same receipt records which databases were present and identifies
their physical files before any of them can be copied. Resume checks the Host
checkpoint, the saved originals and the active or retired journal bytes. If a
journal disappeared or changed during an interruption, restore its original
bytes at the same path and resume.

If the Workplace has only `hooks.sqlite3`, `accounting.sqlite3`, or both, PF
records an empty set of file journals. Before the first SQLite backup, PF
binds each database to its owner, the Host registry and the original file.
Keep the original databases and the entire `maintenance/history-v1` directory
in place while writers are stopped. After an interruption, `--resume` verifies
the existing copy and compares it with the original before importing rows.
If a database was moved, return that same file to its path. A replacement
with identical bytes has a different file identity.

Keep the Workplace `runtime/agent-events/raw-archive/` with the Host database.
`--inspect` verifies imported references without repairing them. If an object
is missing, `--resume` can republish it from the verified SQLite backup.
If an object has different bytes, preserve it for investigation and restore
the verified original before resuming. PF does not overwrite conflicting data.

An older importer could stop before recording which Host it was using. An
earlier Host can have the same UUID and still lack sessions. If PF reports
`host_backup_required` or `host_backup_invalid` in `error.reason`, restore the
Host state at the interruption and select an independent offline copy of that state.
The following example covers an interruption that requires both backups.

```bash
python tools/migrate-storage.py --history workplace --workplace-root <workplace> --inspect --verified-host-backup <host-backup-file> --verified-journal-backup <workplace-backup-directory> --json
python tools/migrate-storage.py --history workplace --workplace-root <workplace> --resume --offline-confirmed --verified-host-backup <host-backup-file> --verified-journal-backup <workplace-backup-directory> --json
```

PF compares the complete logical databases through the storage driver. A live
registry path or a copy made from an uncertain restore cannot establish which
sessions existed. PF recognizes a completed older import from the committed
ready state, registered sources, verified originals and retired files. An
ambiguous interruption requires a separate complete offline backup of the same
Workplace from before the import. Restore the journals to their original paths.
PF checks their names and bytes and the backup's Host identity when present.
The JSON response lists the status of each backup in `error.inputs` and the
required arguments for read-only inspection in `remediation.next_action`.
After inspection, keep the same bindings for the offline resume. Later retries
use the recorded inventory, including a confirmed empty inventory. If PF reports
`host_checkpoint_mismatch`, restore the active Host database to the checkpoint
and run the returned inspection. A journal backup marked `pending` can be
verified once that Host has been restored.

## Upgrade an enrolled project

Fresh onboarding creates the journal tables in the selected database. A released project continues using its enrolled journal stores until the consolidation plan is published. For an
existing project with UUID-bound event and hook stores, inspect the layout,
quiesce its writers using the installation's normal procedure, then apply the
offline migration. Supply the project's enrolled workplace if it has one.

```sh
python -B tools/migrate-storage.py --project-database --inspect --project-root <project> --workplace-root <workplace> --json
python -B tools/migrate-storage.py --project-database --apply --offline-confirmed --project-root <project> --workplace-root <workplace> --json
```

An interrupted import resumes with `--resume --offline-confirmed`. The command
verifies backups, source rows, sequence floors and archived bodies before
publishing both journals together. Originals and migration evidence are kept
under the project's private state. For older file journals, import and qualify
the historical stores before consolidating them.

If inspection reports `journal_migration_required`, keep writers stopped and run
the file import below. This also repairs a project that an earlier consolidation
reported as `ready` while a file event was missing. The importer selects the
current journal, verifies matching IDs against their contents and retains the
original file. Repeat `--project-database --inspect` after the import. If it
reports `migration_required`, apply the consolidation. Resume normal operation
when this check and all other required history migrations report `ready`.

Imported verification events can supply a result when no live result matches
the check. They remain queryable in the event history after subsequent checks.
Live results follow admission order even if the system clock moves backward.
Projects with older imports report `journal_migration_required` until their
completed receipts and pre-import backups establish which events were imported.
The backup can also recover a current verification result stored without a
history row. Its accepted event ID and payload must match the active journal.
When a backup records an earlier import, its manifest must match an earlier
receipt. The backup can also establish ordinary admissions between imports.
After the first new history row, the utility checks whether skipped admission
numbers could account for a replay of the last known event source.
The check fits whole event batches into the gaps in admission order.
The older importer processed the event file before the raw sources.
If the gaps could not accommodate such a replay, the live rows keep
their admission order. Otherwise the utility requires the original receipts and
backups to confirm their origin.
Run the import again to check that evidence. Use the original `--evidence-dir`
if the utility reports `migration_legacy_receipt_required`.
If receipts are in several directories, copy the complete `operation-*`
directories with their backup bundles into one new directory. Pass that
directory as `--evidence-dir` and keep the original evidence intact.
After a database restoration, older receipts can describe a different history
of the same admissions. Resolve conflicting receipts using evidence from the
restored history and retain the other copies outside the recovery catalogs.

## Temporary file migrator

`tools/migrate-hook-journals.py` is a temporary PF utility. It imports a project's
legacy `events.ndjson` and only that project's raw records from the former shared
`<workplace>/runtime/agent-events/raw/v1/` shards (or a project-local legacy raw
layout). It preserves IDs, envelopes, source ordering per journal and raw source
locations. Files are streamed; SQL uniqueness detects duplicate/conflicting IDs.
Original files are never rewritten or deleted.

Prepare a controlled cutover: stop old journal writers using the existing
operator lifecycle procedure, back up the source journals, and keep them stopped
until both databases are ready and all consumers use the new Core. The migrator
does not stop/start services, update an installation, or coordinate old writers.
Source hashes, file signatures, source-list stability, SQL counts and integrity
are checked, but those checks cannot prevent a writer resuming after completion.

```sh
python -B tools/migrate-hook-journals.py --project-root <project-root> --workplace <workplace-root>
python -B tools/migrate-hook-journals.py --project-root <project-root> --workplace <workplace-root> --apply
```

Without `--apply`, the utility reports its plan and creates no project database.
Invalid rows block application. After reviewing diagnostics, add `--skip-invalid`
to explicitly omit damaged rows; identity conflicts always fail. Reports contain
private source paths and belong in private operator evidence.

An import commits an `importing` barrier in both databases. Normal reads/writes
refuse an unfinished import. Re-run the same command after correcting the source
or environment to resume; existing matching IDs are not inserted twice. Both
owners become `ready` only after validation. Keep original files frozen after
cutover: later legacy appends are not automatically mirrored into SQLite.

This utility can be removed after the required projects have migrated. Installing
the source changes, migrating real device journals and reconnecting the actual
Runtime/MCP host are separate qualification steps.

SQLite design references: [WAL](https://sqlite.org/wal.html),
[query planning](https://sqlite.org/queryplanner.html),
[UPSERT](https://sqlite.org/lang_upsert.html) and
[Python sqlite3](https://docs.python.org/3/library/sqlite3.html).
