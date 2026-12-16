# Update System

Run these operator commands from the installed distribution root with the
Python environment selected during [installation](installation.md). Workplaces
and projects remain outside the replaceable Core directory. Ordinary project
agents must not update Core or repair optional infrastructure as a task workaround.

| Starting point | Next step |
|---|---|
| Installed 1.3.1 | [Use the verified target installer](../releases/1.4.0-migration.md) |
| Channel candidate for Core | Discover, stage and verify below, then [review the plan](#update-the-installed-core) |
| Verified ZIP supplied directly | Go to [Core installation](#update-the-installed-core) and use the explicit archive procedure |
| Optional process pack | [Install and activate the pack](#install-an-optional-official-process-pack) |

## Import older update notifications

New Workplaces use the Workplace database on the first write. When the old
`runtime/update/notifications.json` exists, `migration_required` blocks the inbox
and candidate publication. Run the following commands with the new Core.
The first command only checks the source and reports the plan.

```bash
python bin/pf.py update notifications migrate --workplace <workplace>
```

For `pending` or `resume`, stop all writers to this Workplace, including older
Core versions. Take a consistent offline backup of the Workplace, including
the Host registry, its identity files and the old notification file. Keep
writers stopped until you have checked the imported list and acknowledgements.

```bash
python bin/pf.py update notifications migrate --workplace <workplace> --apply --offline-confirmed
python bin/pf.py update notifications list --workplace <workplace> --json
python bin/pf.py update doctor --workplace <workplace>
```

The importer verifies the SQL copy before retiring the original. It preserves
the exact bytes in `runtime/update/notifications.json.migrated`. Retry the same
command after an interruption. A matching import receipt protects subsequent
acknowledgements and clears. A changed source, conflicting backup or an
unverified database requires investigation with writers stopped. Preserve
both copies. Restore the complete offline backup only if no later Workplace
changes would be lost. Once new writes exist, keep the current database and
resolve the conflict before resuming. Running the old Core against the same
Workplace can create a conflicting file.

## Discover and review an update

On a fresh Workplace, candidate refresh uses the Update URL declared by the
installed Core. To check a different installation, pass its directory to
`update candidates refresh --core-root` and use that same directory for
`update verify` and `update apply`. The commands below prepare the selected
candidate. Choose the procedure for its type before confirming any change.

```bash
python bin/pf.py update entity-sources rebuild --workplace <workplace>
python bin/pf.py update candidates refresh --workplace <workplace>
python bin/pf.py update candidates list --workplace <workplace>
python bin/pf.py update notifications list --workplace <workplace>
python bin/pf.py update changelog show --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update stage --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update verify --workplace <workplace> --candidate <candidate-id>
```

Use `file:///` manifest/artifact URLs for deterministic local testing. Real
remote servers need HTTPS and trusted certificates, sha256 hashes, and review
of the release source and migration notes. See [requirements](../requirements.md).

## Install an optional official process pack

Enable a trusted release source in the Workplace's `registries/update-sources.yaml`.
Restrict the source to the exact package identity, for example
`subjects: [{type: process_package, ids: [processforge.official.joomla-content-management]}]`.
The external pack's `package.yaml` declares the same `type` and `id`. Select that
ID explicitly for the first installation.

```bash
python bin/pf.py update candidates refresh --workplace <workplace> --install-pack processforge.official.joomla-content-management
python bin/pf.py update candidates list --workplace <workplace>
python bin/pf.py update stage --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update verify --workplace <workplace> --candidate <candidate-id>
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --confirm
python bin/pf.py pack-activate --workplace <workplace> --id processforge.official.joomla-content-management --apply
```

With `--install-pack`, refresh updates only the selected pack and source.
`CANDIDATES` counts offers from that source for the pack. Use `candidates list`
to see all cached offers. You can still verify an archive staged for a different
pack with its original candidate ID. If the manifest is unavailable, empty or
invalid, refresh reports `FAIL`, returns a nonzero exit code and keeps the cache.
A valid catalog with no eligible version clears only that site's offer and
returns `CANDIDATES: 0`. Catalogs with `subjects` require `schema_version: 1`,
`product.id`, `generated_at` and an ID, type and version list for each subject.
The selected artifact in a normalized catalog must have a valid URL.
Only the compact channel format also accepts a workplace-relative archive path.

If notification delivery fails after the cache is published, repeat the same
refresh to retry delivery. If PF reports invalid notifications, it leaves the
stored notifications unchanged. Restore valid records for the affected offers
before retrying. PF preserves acknowledgements on retry.
Switching channels for the same pack, version and source keeps the candidate
ID and the original notification, including its first-seen time and any
acknowledgement. PF checks the previous channel against the cached offer,
the release declarations or a matching fingerprint of the preceding offer.
When a targeted refresh replaces or withdraws an offer, the optional
`notification_origins` map in the cache can retain one fingerprint per site.
It binds the previous scope and channel to the site, source, subject and
version. A retry can use it even if the old channel left the catalog.

PF verifies the archive and publishes it in the running Core's
`packs/official/joomla-content-management/`. The installed-subject registry records
the version and manifest path. Activation is scoped to the selected Workplace.
Subsequent candidate refreshes use the installed pack's update source. Package
rollback restores the previous installed subject and payload. Core updates
preserve the separately installed files and refuse a collision with an incoming
Core-owned path. Existing Work retains its pinned process definition.

On a Workplace with an earlier copy under `packages/`, explicit selection can
install the same release into the official catalog. Its rollback restores the
legacy registration. Use the existing package ID for updates and the process ID
for Work.

For a supported package, `update rollback --workplace <workplace> --candidate <candidate-id>`
restores the recorded previous state. Run it only when you intend to undo the
package update. Keep its apply record and backup until then.

## Update the installed Core

For a staged `processforge_core` candidate, `update verify` checks the ZIP
against the channel SHA-256 and checks that the version in its root
`processforge-core.manifest.json` matches the candidate. To inspect the plan
and then apply it to a specific installation, use the same staged archive
for both commands.

```bash
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --core-root <installed-core> --confirm --dry-run
python bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --core-root <installed-core> --confirm
```

The channel command delegates file replacement to the same external Core
installer used for an explicit archive. With
`--core-root` omitted, it targets the current distribution. For a managed
Runtime, add `--manage-runtime` on apply. Core recovery uses `core-update
status` and `core-update repair` with the original archive. Package rollback
applies to Workplace packages.

When the installed client is 1.3.1, its channel verifier can reject the Core ZIP
with `artifact subject id mismatch`. Check the target archive against the
official release digest and use the explicit archive procedure below.

The channel command checks the installed version against the candidate's
baseline before starting the installer. Target installers that support
`--expected-installed-version` recheck the baseline under the write lock.
Keep other Core writers stopped until the update finishes.

Do not unpack a release over a project's `.pf/`. Back up the installation and
its mutable data. For file-only replacement, stop PF and other writers before
apply and restart the intended version after validation. In Forge, add
`--manage-runtime` to apply to request a guarded stop and restart of the
workplace Runtime.

For a ZIP supplied by the operator, the explicit archive procedure runs offline.
Extract the verified target archive outside the installed Core. Run the
following commands from that extracted distribution, retaining the original ZIP.
Inspect conflicts and any planned Workplace file changes before apply.

```bash
python bin/pf.py core-update plan --core-root <installed-processforge> --archive <release-archive.zip> --workplace-root <workplace>
python bin/pf.py core-update apply --core-root <installed-processforge> --archive <release-archive.zip> --workplace-root <workplace> --confirm
python bin/pf.py core-update status --core-root <installed-processforge>
python bin/pf.py doctor-workplace --root <workplace>
```

The updater validates the archive's managed-file manifest and records backups
and an operation journal. After publishing the Core manifest, it applies
matching archive-declared Workplace file operations in the plan when
`--workplace-root` is supplied. Run any other Workplace maintenance or project
journal migration separately. Use `workplace-init` for initial setup.
For an interrupted file replacement,
inspect `core-update status` and use the supported `core-update repair` flow.
[Workplace and project data](../concepts/core-update-manifest.md#workplace-and-project-data)

After an interrupted channel update keep the reported `CORE_INSTALLER` and
`CORE_ARCHIVE` together. Confirm the installer has stopped and inspect the
operation before using [repair with the retained ZIP](../releases/1.4.0-migration.md#3-recover-an-interrupted-replacement-if-needed).

The older public 1.0.2 distribution has no manifest-based Core updater. Its
first managed transition uses the updater from an extracted target distribution,
with the same explicit installed Core and workplace targets. The original
[1.0.2 → 1.1.0 migration guide](../../updates/migrations/1.1.0-stable-release.md)
records that historical transition; its version-specific statements are not a
blanket migration promise for later releases. Keep project staging/scratch under
that project's `.pf/tmp/`, separate from the installation being replaced.

## Check each linked project

After Core and Workplace validation, assess each project with the installed CLI:

```bash
python bin/pf.py project-upgrade-check --project-root <project>
```

This writes `.pf/artifacts/processforge-update-assessment.md` using the installed
update index. It does not automatically migrate project configuration or prove
that journal data has been migrated. Read the assessment and the target release's
migration instructions before changing files.

Start with [storage inspection](../releases/1.4.0-migration.md#4-check-existing-data).
The following import commands apply only to the named legacy formats. Follow
the specific diagnosis for project database consolidation or history migration.
Check the Workplace history once and each project's history separately.

Existing projects with legacy journals refuse ordinary writes with
`storage_migration_required`. New projects create SQL journals immediately;
they do not need an upgrade migration. With PF and writers stopped, run:

```bash
python bin/pf.py journal-maintenance import --project-root <project> --workplace <workplace> --apply
python tools/migrate-storage.py --project-root <project> --workplace-root <workplace> --apply --offline-confirmed --json
```

The first command imports event/raw-hook journals; the second imports execution
snapshots and binds supported stores to stable UUIDs. This is separate from Core
replacement and context refresh. For an interrupted second command, repeat its
exact roots with `--resume --offline-confirmed`. Preserve the original journals,
plans and backups. See [SQLite journal maintenance](../concepts/sqlite-journal-maintenance.md)
for checks, refusal states and recovery. Other NDJSON owners are not obsolete
merely because they use that format.

When required migrations are complete, refresh and check the current project:

```bash
python bin/pf.py project-context-refresh --project-root <project>
python bin/pf.py project-context-check --project-root <project>
python bin/pf.py doctor-project --project-root <project>
```

Existing assignment capsules stay pinned to their original context. A refresh
does not authorize silently rewriting or widening them. Resolve any required
handoff through the governed Work flow, and refresh resource indexes when their
status requires it. Inside a linked project use `python .pf/runtime/bin/pf.py`
instead of the distribution-relative launcher.

## Verify project hooks after a Core update

Before resuming work, check each project that requires or already uses PF hooks.
Leave an opted-out Garage project unchanged. For Codex, run these checks from
the **installed Core** with the project's absolute path in place of `PROJECT`.

```bash
python tools/pf_runtime/codex_integration.py status --project-root PROJECT
python tools/pf_runtime/codex_integration.py install --project-root PROJECT
```

The second command previews changes. Check that `adapter` points to this
installation, `complete` is true, `registered_events` contains all eight events
and `changed_events` is empty. A successful exit alone is insufficient.
Inspect both `command` and `commandWindows` in `.codex/hooks.json`. Check for
duplicate PF handlers and paths into a checkout, temporary extraction or old
installation. PF 1.4.0 recognizes the exact generated `commandWindows` string,
including the launcher and adapter path. A different command can leave an
old handler in place when you install the new one.

On Windows, run `py -3 -V` in the client's environment. Compare the selected
interpreter with the one used by Runtime and for the journal import. Different
Python versions can report different device identifiers (`st_dev`) for the
same file. If only one interpreter reports `journal_migration_required`,
compare the source metadata and SHA-256 before planning another migration.
Keep the source and recovery copies intact.

Back up the file before a correction. With the operator's approval, update only
the confirmed PF paths in both fields, preserving other handlers and settings.
For missing handlers, review the preview before repeating `install` with
`--apply`. Repeat both checks. If ownership is unclear, stop and resolve the
conflict before enabling the hooks.

Review the hooks in the Codex CLI (`/hooks`) or the app's hook settings.
Start a fresh session if needed. After the required migrations, perform a
supported action once. Match its receipt to the expected event in the intended
project and session. Check the [project diagnostics](../concepts/hook-journal-sqlite.md)
for routing, admission and migration errors. A receipt without a final result
does not confirm delivery. Record configuration and live delivery separately.
Keep the recovery files until the checks pass. See [Forge hooks](../guides/forge-init-hooks.md).
