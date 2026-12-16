# Update Lifecycle

The operator controls each update. For an ordinary package, follow these steps.

1. `update entity-sources rebuild` derives installed update sites from subject manifests, installed subjects, registries, and overrides.
2. `update candidates refresh` fetches local/remote manifests, compares installed and available versions, writes `runtime/update/candidates.json`, and creates notifications.
3. `update changelog show` prints the candidate changelog URL and local changelog content for file-based manifests.
4. `update stage` copies or downloads the artifact into `runtime/update/staged/<candidate-id>/` and verifies sha256 when required.
5. `update verify` checks the staged artifact against the expected SHA-256 when
   supplied and checks the subject ID, type, and version when a ZIP package
   manifest is available. On success it records the result in `stage-record.yaml`.
6. `update apply --confirm` repeats the verification and records a successful
   result before checking the update policy. If application proceeds, it creates
   a backup, applies the local-file update for supported subject types, updates
   installed-subject metadata in the registry, and writes an apply record.
7. `update rollback --candidate <id>` uses the recorded application and associated local backup to restore the package and its installed-subject metadata. The same ID works after candidate refresh and when the update source is unavailable.
8. `update doctor` validates update caches and shows local recovery actions.

### Core candidates

For `processforge_core`, verification checks the channel digest and version in
the root `processforge-core.manifest.json`. Embedded package manifests keep
their own versions. Application delegates to the target Core installer.
Use an explicit, nonempty `--core-root` for another installation and keep
that selection across refresh, verify and apply. A supplied ZIP goes directly
to the installer. See [Core updates and recovery](../getting-started/update-system.md#update-the-installed-core).

Package rollback and Core recovery have different inputs. Keep the candidate ID
and backup for a package. For Core keep the original ZIP and installer, inspect
`core-update repair` and check whether file replacement can resume.

### Interrupted package updates

Apply unpacks and verifies the candidate away from the installed path. A
preparation failure leaves the installed files and registry entry usable. The
same candidate can be retried. After its preimage has been recorded, it can also
be cancelled with `update rollback --candidate <id>`.

During a switch, ProcessForge publishes the complete prepared file or directory.
Package and process readers can report `package_temporarily_unavailable` if
their read overlaps a switch. This also covers a process exit between the two
directory renames. Run `update doctor` to obtain the retained candidate ID,
then `update rollback --candidate <id>` to restore the previous files, permissions
and installed-subject entry. Recovery uses local history and works after the
discovery cache or update source becomes unavailable. It is safe to repeat.

The private `runtime/update/package-publication.json` record contains an opaque
generation and a pending candidate ID. Consumers reading multiple files directly
can accept their result when the generation is the same before and after the
read and the pending ID is empty at both points. Use PF readers for older
installations with interrupted version-one histories. Apply reports success
after publishing the installed entry, snapshot/index invalidation and receipt.

`apply` never runs automatically. Tool updates with `custom_command_requires_confirmation` are blocked by default; ProcessForge does not execute arbitrary remote postinstall scripts.

Use `--dry-run` with `--confirm` to preview application for a staged candidate.

```text
bin/pf.py update apply --workplace <workplace> --candidate <candidate-id> --confirm --dry-run
```

The preview checks the staged artifact and the applicable update policy. On
success it prints `VERIFIED` followed by `DRY_RUN: would apply <candidate-id>`
and exits with status `0`. The preview treats the staged artifact, its
`stage-record.yaml` (including verification metadata), update runtime state
(including backups and apply records), the installed-subject registry, and
installed package files as read-only. This also applies when the policy refuses
the update after successful verification.

Runtime state is not public archive content:

```text
runtime/update/candidates.json
runtime/pf-runtime-host/registry.sqlite3
runtime/update/staged/
runtime/update/applied/
runtime/update/backups/
runtime/update/rollbacks/
```

Keep applied records and their backups together for rollback. The staged record
can also be needed to recover an interrupted application or to determine the
payload type of an older update that created the destination.

Director integration is optional. When a Workplace has `director/inbox/`,
PF can deliver a copy with `type=update_available` after the database commit.
Use the CLI to read and acknowledge notifications in the Workplace database.

## Update notifications

The Workplace inbox uses the `update_notifications` namespace in
`runtime/pf-runtime-host/registry.sqlite3`. Use `update notifications list`
with `--json` for the version-one document and `update notifications acknowledge`
with `--notification <id>` to acknowledge an item. Both require
`--workplace <workplace>`. Publication preserves existing acknowledgements.
`update candidates clear` clears the candidate list and the active inbox.
Staged packages, Director deliveries and the import receipt remain intact.
See [import and recovery](../getting-started/update-system.md#import-older-update-notifications).
