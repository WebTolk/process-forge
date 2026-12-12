# ProcessForge self-update

[Русская версия](../ru/concepts/processforge-self-update.md) · [Operator commands](../getting-started/update-system.md)

| Question | Command | Result |
|---|---|---|
| Which version does this distribution describe? | `self-update-check` | Read the local update index and compare versions. |
| What does a linked project need? | `project-upgrade-check --project-root PROJECT` | Write the project assessment under `.pf/artifacts/`. |
| What does the configured channel offer? | `update candidates refresh --workplace WORKPLACE` followed by `update candidates list` for the same Workplace | Refresh and read the local candidate cache. |
| What would a supplied ZIP change? | `core-update plan --core-root CORE --archive ARCHIVE --workplace-root WORKPLACE` | Inspect an explicit archive offline. |

## Local assessment

The distribution includes `updates/processforge-update-index.yaml`.
`self-update-check` reads this local index, including its declared current
version. Use `--current-version` to compare a previous installation.
Core reads its own release label from `VERSION`. A local index entry alone
gives no information about availability on a remote server.

The project assessment records the versions, channel, breaking changes,
migration instructions, affected files and review steps in
`.pf/artifacts/processforge-update-assessment.md`. It leaves the project's
configuration and databases in place. [Storage checks](../releases/1.4.0-migration.md#4-check-existing-data)
determine which operations are necessary for the actual data.

## Core and package updates

On a fresh Workplace the distribution supplies the default Update URL. Keep
the operator's source settings when checking an existing installation. The
channel obtains the archive and verifies its digest and root Core version.
The [Core installer](core-update-manifest.md) handles file replacement for
both the channel and a supplied ZIP. An operator must confirm application.
For the published 1.3.1 client, follow the [upgrade procedure](../releases/1.4.0-migration.md).

The `installed-subjects.yaml` registry records installed versions and policies
alongside sites discovered from package manifests. Use [package rollback](update-lifecycle.md)
for supported packages. Inspect an interrupted Core update with
`core-update status` and `core-update repair`.

When an update affects resources used by a project snapshot, refresh the
affected project's context after maintenance. Existing assignments keep their
original snapshot ID and checksum. Use the governed handoff for a new binding.
