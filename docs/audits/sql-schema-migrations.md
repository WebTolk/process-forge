# Versioned SQL schema changes in ProcessForge

[Русская версия](../ru/audits/sql-schema-migrations.md) · [Current PF behavior](sql-schema-inventory.md) · [Joomla, Laravel and four databases](sql-schema-comparison.md)

**Proposal for [#236](https://github.com/WebTolk/process-forge/issues/236).**
Ship a full baseline and an ordered set of SQL changes with a manifest
in the verified Core archive. Start with SQLite. The installer owns files.
At the operator's explicit request the verified new Core services each
database separately. It reopens the database and verifies the result before
admitting writers. This proposal introduces no commands, drivers or
automatic migrations.

## Why separate the operations

| Where to run DDL | Benefit | Cost and decision |
|---|---|---|
| Inside the installer before file replacement finishes | One invocation suits an empty standalone installation | A file installer may lack data authority and visibility of all Workplaces. Failure on database two could leave database one updated. Reject a single global operation. |
| Explicitly from the new Core after replacement | Each database has observable versions and access. One operation can be retried | There is a gap between file replacement and data readiness. Adopt with mandatory admission checks and per-binding reports. On a new installation a wizard may call both operations and show separate results. |

Preserve [D14–D17 and D19](../architecture/README.md) and the
[compatibility rules](../../CONTRIBUTING.md). Internal migration must
preserve public interfaces, workflows, data and identity. Breaking the
user contract requires MAJOR. Updating files grants no project access.
Only an authorized operator acting through the corresponding store owner
may change data.

**Fresh installation**

```text
operator → installer → verify archive, contents, version and plan
         → reserve directory → place and verify Core and its manifest
operator → new Core → select Workplace or project and confirm creation
         → prove no previous binding or data → reserve target
         → exclusively create a new database → set identity
         → apply baseline and subsequent steps → verify and reopen
         → complete binding → admit ordinary writers
```

Persist the operation ID and intended UUID before creation. If interrupted
between creation and binding, reconcile and resume with the same UUID.
A file of unknown ownership requires investigation. A newly installed
Core may connect to older data. Follow the upgrade path for that database.

**In-place upgrade**

```text
external installer → verify archive and plan → exclude active writers
                   → reserve Core → verify backups of affected files
                   → replace and verify files → publish the manifest
                   → finish Workplace file operations → report file status
new Core           → inspect bindings without writing → plan per database
operator           → approve a specific target and plan
database owner     → exclude competitors → recheck plan and binding
                   → take and verify backup → run and verify steps
                   → reopen → check admission → allow writes to this database
```

Until files are ready, follow the current `core-update repair` procedure.
After replacement an example report might read “Core updated. Workplace A
ready, project P pending, project Q disconnected, Workplace B unverified.”
Only known bindings can be reported. First access to any previously unknown
database must also check admission. A running Runtime cannot establish
project readiness. If starting Runtime writes to a pending shared store,
defer startup until that store is serviced. Otherwise allow only safe
diagnostics and independent projects.

## Package and baseline

The [SemVer 2.0.0](https://semver.org/spec/v2.0.0.html) Core version
selects a target set. The format version governs metadata and identity
decoding. An integer namespace version determines the next step. A format
change requires a separate transition. Respect exact build pins and
archive checks. Metadata after `+` does not affect precedence. Reject
equally ranked, different plans without an unambiguous selection. Never
downgrade automatically.

Consider the fictional `example_notes` namespace in format 1. Release
1.4.0 has schema 1. Release 1.5.0-rc.2 adds a column (2) and 1.5.0-rc.10
an index (3). Stable 1.5.0 keeps schema 3. These releases are illustrative.

| Method | Empty database at 1.5.0 | Upgrade from 1.4.0 | Maintenance |
|---|---|---|---|
| Replay the entire chain | 001 → 002 → 003 | 002 → 003 | A single history, at the cost of running and supporting every historical operation on a fresh install. Keep as a CI control. |
| Full baseline and later steps | base-003, then only steps above 3 when added | 002 → 003 | Fast setup. Adopt if CI constructs and compares both databases from scratch. Schema 2 needs only 003. |

This example supports upgrades from schema 1. Preserve all needed
transitions and hashes through the supported range. Older versions require
a verified intermediate release or a dedicated import. Retain historical
digests and coverage evidence after squashing. A baseline creation record
covers 1–3. It cannot claim three individually executed migrations.

```text
sql/manifest.yaml
sql/sqlite/project/example_notes/001.sql
sql/sqlite/project/example_notes/002.sql
sql/sqlite/project/example_notes/003.sql
sql/sqlite/project/example_notes/base-003.sql
```

Example manifest entry for 003.

```yaml
scope: project
namespace: example_notes
dialect: sqlite
format: 1
introduced_in: 1.5.0-rc.10
step: 3
from: 2
to: 3
depends_on: [example_notes/002]
path: sql/sqlite/project/example_notes/003.sql
sha256: 303730cddc16f879b594551ff19553d49b32ba8485f7d7df97ddfc3726d4e904
```

A `workplace` target needs its own set. Each SHA-256 below covers the SQL
block's UTF-8 bytes without BOM, with one LF after each line. The baseline
has two lines. Use a disposable database for this example.

`001.sql` · `a728ea470dc81361623c6bcc74f871fe7987b9e91490b2b4313aede7681a1b5b`

```sql
CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL UNIQUE);
```

`002.sql` · `86caee407a00e30ac47b7f72f21f0b0c8405ac5eb7c8eb768673ff6405ffb0f4`

```sql
ALTER TABLE notes ADD COLUMN rank INTEGER NOT NULL DEFAULT 0 CHECK(rank >= 0);
```

`003.sql` · `303730cddc16f879b594551ff19553d49b32ba8485f7d7df97ddfc3726d4e904`

```sql
CREATE INDEX notes_by_rank ON notes(rank, id);
```

`base-003.sql` · `9d9167f13bf4b26da95a12c99ff4188e1dd03391bc7aacc2fcd8a1edafca486f`

```sql
CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT NOT NULL UNIQUE, rank INTEGER NOT NULL DEFAULT 0 CHECK(rank >= 0));
CREATE INDEX notes_by_rank ON notes(rank, id);
```

### Before writing to the target database

1. Verify the trusted package source and the manifest's inclusion in the
   Core inventory. Reject root escapes, links, duplicate and colliding
   paths. Verify exact bytes, lengths and SHA-256 of all declared files.
   Pin the verified bytes for execution. Compare previously accepted
   hashes to package history, including steps covered by the baseline.
2. Resolve the real binding and check UUID, scope, owner, driver, format,
   access, available space, declared version and actual structure. Require
   one continuous path from current state to target. Reject gaps, duplicate
   numbers, forks, cycles, unknown dependencies and dialects. Schedule
   dependencies first, ordering available steps by namespace and number.
   A dependency on another database requires a separate readiness check.
   Repeat checks under reservation. Return a changed plan to the operator.
   Verify that the new Core can still validate old bindings. For example,
   a consolidated project can [pin an older checksum](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L136-L183) in its
   immutable plan. Before upgrading `project_journals`, require a supported
   proof linking that plan and both original domain UUIDs to the target
   declaration and steps. Keep the original plan intact. Reject the
   transition before DDL if the new admission path cannot verify this link.
3. Rehearse SQL on a disposable copy using the target engine version.
   Restrict operations and objects. Forbid script-level transaction control,
   attaching databases, external extensions and altering the step journal.
   Use [SQLite's parser](https://www.sqlite.org/c3ref/prepare.html), advancing
   through the unconsumed input. Check statements when preparing and
   executing, including trigger actions through an
   [authorizer](https://www.sqlite.org/c3ref/set_authorizer.html).
   Delimiters can occur inside strings, comments and trigger bodies.
   [Completeness](https://www.sqlite.org/c3ref/complete.html) does not
   validate syntax. Python 3.11 [executescript](https://docs.python.org/3.11/library/sqlite3.html#transaction-control)
   commits a pending transaction first. This protocol needs a driver-aware
   parser or one complete statement per item executed sequentially on the
   same connection. Reject multi-statement files when neither is available.

## Writer admission and commit

Identify the databases each operation requires. Block writes that depend
on a store that is not ready. An unhealthy database for P must leave an
independent Q usable. If both require a pending Workplace registry, both
are affected. CLI, MCP, Runtime and standalone Garage must receive the
same Core decision, reason and supported action as in
[#214](https://github.com/WebTolk/process-forge/issues/214).
Unknown activity alone cannot establish that migration is needed.

1. The owner acquires exclusive maintenance authority by stable store
   identity, including exclusion between processes on the device.
   During creation use the protected target binding as the key. Prevent
   new operations, drain known writers and verify the absence of older
   applications, external connections and unresolved launch attempts.
   In the absence of proof require a shared maintenance window. One Runtime
   cannot control standalone Garage. Online per-project maintenance
   remains the subject of [#210](https://github.com/WebTolk/process-forge/issues/210).
2. After rechecking, take a [consistent backup](https://www.sqlite.org/backup.html)
   and retain the binding, permissions, configuration, original package
   and checksums. Preserve a [complete recovery set](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/releases/1.4.0-migration.md#L24-L28)
   including side files, owner receipts and referenced external data
   such as raw hook archives. Reopen at a separate path and resolve each
   required reference against the copy, verifying its bytes and digest.
   SQLite integrity alone cannot establish that these objects are present.
   Copying just the main file of an open WAL database is insufficient. Publish a durable
   maintenance marker before the first schema change. Preserve it if the
   executor disappears. Keep clients unable to honor the marker stopped.
3. Under the reservation run `BEGIN IMMEDIATE` for each supported SQLite
   step, recheck the source version, execute DDL, verify structure and
   data, write the step record and update `pf_schema_versions` in the
   same database, then `COMMIT`. Update only when the previous version
   and checksum match the expected pair. Reopen after an uncertain commit.
4. Reopen after the last step, check identity, history, version, physical
   schema, constraints and reader and writer compatibility. Only then
   clear the durable block. Every ordinary write must check the binding
   generation and admission under protection against concurrent
   maintenance through transaction completion. Lease expiry alone
   cannot authorize writes.

`pf_schema_versions` tracks the current declaration. Recovery also needs a
step journal. In this example
the operation has its own UUID. The store uses the
[DatabaseIdentity format](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/contracts.py#L80-L112) of 32 lowercase hexadecimal digits.
The following fragment illustrates a record in that database.

```yaml
operation: 57d4da72-5b64-44f1-b7be-ced830cadb4b
store_id: 0c1a31ce837249e791734733d4d69f1b
scope: project
namespace: example_notes
step: 3
from: 2
to: 3
sha256: 303730cddc16f879b594551ff19553d49b32ba8485f7d7df97ddfc3726d4e904
state: applied
```

A complete record also binds the operation to owner, format, release,
package and plan digests, time, backup and before/after fingerprints.
The applied step key is unique by store UUID, namespace and step number.
Record attempts and failures separately. A fresh store records a baseline
event, its digest and covered steps. For a legacy store without this
journal, establish the initial record only on an exact match of known
schema, metadata and binding. Never fabricate earlier steps. Agree on a
bootstrap procedure for the journal and for stores with different metadata.

### SQLite experiment

Windows 11 (Python 3.11.9) and Ubuntu 24.04.1 on WSL2 (Python 3.12.3)
both used SQLite 3.45.1, separate WAL files and `synchronous=FULL`.
To reproduce, build one database from `base-003.sql` and the other
incrementally. Insert `(1, 'kept')` before upgrading the second and the
equivalent row into the first. The helper table
`steps(n INTEGER PRIMARY KEY, digest TEXT NOT NULL)` models only the
part of the protocol being tested.

- The `sqlite_schema` entries for `notes`, `table_xinfo`, `index_list`,
  `index_xinfo`, foreign key list and retained row with `rank = 0` matched.
  A duplicate title, negative rank and both forbidden `NULL` values
  were rejected. Real schemas also require comparing check expressions,
  collations, foreign keys, partial indexes, views and triggers. The
  declaration digest alone cannot establish these properties.
- At step 002 terminate the child process via `os._exit` before DDL,
  after DDL, after logging and after `COMMIT`. Reopening in the first
  three cases showed version 1 without the new column. The fourth kept
  the column and the version 2 record. Repeating 002 and 003 with matching
  hashes avoided executing them twice.
- A second connection encountered `SQLITE_BUSY` while the first held the
  writer slot. Restoring a version 1 backup to a separate file and
  replaying 002–003 gave the same schema and row. `integrity_check`
  returned `ok` and `foreign_key_check` found no violations. This
  example has no foreign keys.

The experiment covers process loss on one file. It excludes power loss,
ownership transfer, future PF admission controls and other database drivers.

## Recovery decisions

“Blocked” refers to ordinary writes by dependent operations. Status reads
must never create stores, indexes, logs or markers, or repair schemas.
Return uncertainty if safe inspection is impossible.

| Initial state | Required evidence | Writes and operator action |
|---|---|---|
| New target | No prior binding or file, explicit creation authority | Blocked until a verified binding is published. Create the current schema. |
| Several releases behind | Plan 1 → 2 → 3, backup and each state's fingerprint | Blocked until 3 is verified. Resume at the first unconfirmed step. |
| Unchanged retry | Version, digests, objects and completion proof match | Allow compatible clients. Report no work and perform no DDL. |
| Interrupted before DDL | Previous fingerprint and version, no applied step | Blocked. Confirm previous executor exit, revalidate the plan and retry. |
| After DDL before stamp | SQLite rollback should restore the source shape. For non-atomic operations check every object and affected row | Blocked. Retry only from the exact source. A complete target without a stamp requires explicit reconciliation against plan, backup and authority. Investigate any divergence in atomic mode. |
| After commit before response | Journal and target fingerprint match | Skip DDL. Finish admission checks, then open. |
| Partial change or structural drift | No permitted state matches, even if the version matches | Blocked. Preserve the affected state, restore the backup or use a separately verified repair. |
| Restore | Backup, UUID, permissions, contents, binding and previous Core compatibility agree | Blocked until verified at a separate path and switched under control. Reconcile any subsequent writes first. Replacing Core files cannot roll back a database. |
| Missing or changed external object | Check the reference, archive and digest against the verified recovery set | Block dependent writes. Preserve conflicting bytes and restore the verified object before switching. |
| Historical binding incompatible with the new schema | Check the immutable plan, both domain UUIDs and the proof linking schema versions | Reject before DDL. Keep the old plan and require a compatible admission path. |
| Missing bound file, foreign UUID or owner | Check path, binding and permissions without file creation | Blocked. Restore access or the original store. Never claim a foreign database. |
| Missing script, changed applied hash, ambiguous path or wrong dialect | Match package and journal before modification | Reject the transition. Recover the exact verified package. Block dependent writes by the new client. |
| Client newer or older than schema | Check supported read and write ranges, generation and format | Block incompatible writes. Service the old database or replace the old client. Read only with confirmed compatibility. |
| Second executor, busy store or unknown activity | Check reservation and actual writers | The second executor cannot write. Preserve the active operation. Wait for release or arrange shutdown and recheck. |
| Disconnected project or another Workplace | Access and state unconfirmed | Leave unverified. Recheck on connection before writes. Independent ready databases remain usable. |

## DDL boundaries

| Operation | Preconditions | Evidence and owner |
|---|---|---|
| Schema extension | Known version, compatible step | Expected objects, preserved rows and a step record. DDL executor. |
| Row transformation | Defined rules, collision handling and control samples | Keys, relationships, counts and control values match. Versioned converter with checkpoints. |
| Journal import | Confirmed ownership, previous writers stopped, final cursor known | UUIDs, order, payload and cutover boundary agree. Separate importer with no parallel legacy writer. |
| Archive restore | Verified provenance, checksum, integrity and compatibility | Reopen and verify data and permissions. Dedicated restore operation. |
| Rebinding | Confirmed owners, access to old target excluded | One live binding, new generation and stale writer rejection. Separate transfer protocol. |

**Next decisions.** After A0, define ownership, versions, writers and
admission in A1 of [#235](https://github.com/WebTolk/process-forge/issues/235).
Agree on the earliest supported schema, structural proof format and step
journal bootstrap for older stores. Include the risk of invalidating older
binding evidence in A1. Verify #210 before promising service
without a shared outage. With separate approval, implement package checks
and prototype one SQLite namespace with fault tests. Qualify space for
copies and large table rebuilds, interruption at every boundary and stale
writer exclusion. C1 importers depend on B1–B4 and need separate tests.
Implementation requires a separate decision.
