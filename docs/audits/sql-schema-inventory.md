# Where ProcessForge creates and verifies schemas

[Русская версия](../ru/audits/sql-schema-inventory.md) · [Proposal](sql-schema-migrations.md) · [Comparison](sql-schema-comparison.md)

Static [#236](https://github.com/WebTolk/process-forge/issues/236) comparison of
[v1.4.0](https://github.com/WebTolk/process-forge/tree/eaa84da91316a922798672944b4c90e43b59db4a)
(`eaa84da91316a922798672944b4c90e43b59db4a`) and [dev](https://github.com/WebTolk/process-forge/tree/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3)
(`b32ba6e7a7ffd2699335a4eadca98fd5a99056a3`). This page describes existing paths. Transitions between schema
versions are proposed separately. Initialization and maintenance entry
points were traced in source without updating a live installation.

## Fresh installation

1. The operator [checks the ZIP against its external manifest](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/getting-started/installation.md#L10-L69)
   by name, size and SHA-256, extracts into a separate directory, prepares
   Python and checks `version`. File update [expects an installed Core](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L163-L178)
   with a manifest and a separate installer.
2. [workplace-init](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L1903-L1979) plans first. With `--apply`,
   [HostRegistry.initialize_new_workplace](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L207-L227) establishes an empty
   registry only after checking for prior state and rechecking under
   Workplace admission. An existing `workplace.yaml` skips this path.
   Before writing planned files, setup records
   [workplace.initialization.started](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/workplace_events.py#L64-L71). On a write without an
   established selector [History](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/store.py#L77-L163) can call
   [HostRegistry.ensure](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L325-L393) under admission. It can publish a
   registry from verified legacy JSON state with complete project
   coverage. A missing previously established database with an identity
   witness blocks setup. A separate legacy history can cause
   `history_migration_required` after registry publication. Inspect both
   the binding and the remaining history before resuming setup.
3. [project-onboard](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L3895-L3925) calls [project initialization](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project/initialization.py#L276-L315).
   It [publishes identity and enrollment](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L3648-L3684) before first journal
   access. [Confirmed new storage](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/fresh_project.py#L475-L514) can be created or completed
   using pinned facts. [Ordinary write admission](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/first_write.py#L54-L98) checks readiness
   and can finish the supported initialization path. [first-run](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L4020-L4059)
   calls Workplace and project setup in sequence, stopping on failure
   of the first.

## Upgrade and recovery

1. For ZIP upgrades [core-update plan and apply](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L22037-L22088) use
   [archive payload validation](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L306-L332) and a [plan](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L766-L853) with the original
   manifest, changes and conflicts. [Application](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L943-L978) requires
   confirmation. For channel updates a [verified candidate](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L180-L212)
   provides a pinned archive and [external installer](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L429-L502).
   [Channel execution](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/core_candidate.py#L342-L423) checks supported options and expected
   version. On apply timeout retain the installer and archive.
   [Another Core writer](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L291-L365) remains blocked until executor
   termination is established.
2. The [file operation](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1110-L1150) reserves Core and coordinates with
   Runtime startup for an explicitly selected Workplace.
   [Shutdown checks](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L426-L474) cover that Workplace. Multiple installations
   and standalone Garage clients need separate accounting. This check
   alone cannot rule out every connection to the database.
3. The updater saves the [plan and control manifests](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L843-L895) and
   [verified copies or absence records](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L916-L960) before replacement.
   After replacing individual files the [executor](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1026-L1085) verifies the
   target payload, publishes `processforge-core.manifest.json` and records
   `write_manifest`. Only then can [planned Workplace file changes](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L621-L678)
   run with backups and their own journal. They support
   `copy_if_missing` and `append_registry_entry_if_missing`, for example
   for [Runtime drivers](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/updates/migrations/1.1.0-workplace-runtime-drivers.yaml#L1-L12). Success publishes [last-apply.json](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1079-L1089)
   and clears the incomplete marker. A `file_only` result conveys no
   project schema versions.
4. [core-update repair](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/update.py#L1012-L1058) classifies the state. `safe_to_rollback`
   is an initial assessment from records. It performs no rollback. Before
   publication [explicit resumption](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L614-L744) with
   `--resume --archive ORIGINAL.zip --confirm` requires the same Workplace
   selection, verified plan, archive, copies and [admissible target bytes](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L761-L784).
   If `write_manifest` was recorded, repair reports `manual_repair_required`.
   Even a crash
   between replacing the manifest and recording that step leaves a changed
   manifest unable to pass the [old bytes check](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L676-L708). Preserve the
   evidence and reconcile any Workplace operations already performed.
   There is no automatic SQL rollback here.
5. The [managed path](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_cli/core_update_lifecycle.py#L69-L104) with `--manage-runtime` calls
   [guarded shutdown](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_runtime/service.py#L1891-L1939) after preflight, performs the file operation,
   and starts Runtime from the updated Core only on success.
   [Verification](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_cli/core_update_lifecycle.py#L147-L216) covers readiness, PID and loaded `build_id`.
   A failed start or identity check can return 2 with `runtime_lifecycle`
   after files were replaced. Inspect Runtime before retrying startup.
   Without this option the installer leaves lifecycle management to the operator.

## SQL inventory

The [shared format](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L16-L56) uses `pf_store_meta` for store UUID, scope,
owner and format version, and `pf_schema_versions` for each namespace's
version and digest. `SchemaDefinition` hashes a canonical JSON encoding of
name, version and ordered statements. SQL file digests and physical
structure require separate checks.

- [inspect](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L77-L143) classifies a missing or older required namespace
  as `migration_required`, a newer version or changed checksum at equal
  version as `unsupported`. A missing database has its own state.
- [initialize](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L145-L183) exclusively creates a new file, sets
  `application_id`, `user_version`, identity and initial namespaces.
- [apply](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L185-L239) checks identity and adds absent namespaces. Each known
  version and digest pair must match or the result is
  `database_schema_unsupported`. A `migration_required` status cannot
  make this method upgrade a version.

| Store | Creation, identity and changes |
|---|---|
| Project execution | The [project_main profile](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L80-L94) defaults to `.pf/data/pf.sqlite3`. The [binding](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L120-L205) in `.pf/data/execution-storage.json` pins `project.id`, UUID, profile and relative path. [Initialization](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L211-L286) records intent before creating `execution@1` and `execution_migration@1`, then populates state. [Recovery](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/executions/composition.py#L333-L368) verifies the interrupted operation. [Offline import](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/execution_migration.py#L588-L613) under a verified plan [creates the target or adds namespaces](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/execution_migration.py#L730-L749). |
| Project events and incoming hooks | In the new layout [project_journals@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L35-L49) includes event and raw DDL, metadata and import progress. [Registration](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L307-L344) through `_register` shares a transaction with the two domain UUIDs. [Consolidation](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_database.py#L445-L475) adds the namespace via `apply`. Copying and verifying records is a separate task. |
| Host registry | [HostRegistry](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L89-L115) opens `runtime/pf-runtime-host/registry.sqlite3` in scope `workplace`, with the normalized absolute Workplace path as owner. [Creation](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/host_registry.py#L384-L451) initializes `host_registry@1` in a staging database, switches to `DELETE` journal mode and publishes the file, `registry-identity`, the `state.json` selector and the `published` flag. Verify binding and publication completion. |
| History | [History](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/store.py#L77-L163) selects the project execution database or Host registry. On an authorized write `_prepare` registers missing `scoped_history@1` and, for Workplace, [workplace_journals@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L29-L46). Legacy sources may require explicit import. [Domain UUIDs](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L60-L90) bind raw to the Workplace ID and accounting to its origin. Import separately pins [inputs](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/source_checkpoint.py#L124-L139) and a [checkpoint](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/registry_checkpoint.py#L254-L268) in `workplace_history_inputs@1` and `workplace_history_checkpoint@1`. |
| Update notifications | Only in the examined dev revision. On the first notification write to the Host registry the [store](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notification_store.py#L127-L158) checks binding and revision under Workplace admission, registers [update_notifications@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notification_store.py#L24-L44) and saves rows and metadata. See below for legacy file import. |
| Work declarations | [work@1 and work_migration@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/schema.py#L273-L293), [work_selection@1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/selection_schema.py#L132-L150) and `work_boundary@1` describe SQL. The [repository](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/repository.py#L61-L99) and [boundary index](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/work/boundary_index.py#L66-L87) check prepared structures. No ordinary creator was found in the product paths reviewed. [Test initialization](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tests/work/test_work_repository.py#L110-L133) cannot establish a cutover of Run and Assignment stages from [Work YAML](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/concepts/execution-storage.md#L54-L64). |

### Stores with their own DDL rules

- The older [separate journals](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/composition.py#L242-L306) use
  `.pf/runtime/events/events.sqlite3` and `.pf/runtime/agent-events/hooks.sqlite3`
  in a project and `runtime/agent-events/hooks.sqlite3` in Workplace.
  On an authorized write to an empty database the [SQLite adapter](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/sqlite_storage.py#L245-L291)
  creates `journal_metadata` and [event](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/process_event_journal.py#L20-L39) or [raw](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L21-L36) tables.
  Each format controls its own `application_id` and `user_version`.
  [Identity adoption](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/storage_migration.py#L1687-L1708) preserves these, creates the shared
  metadata tables and registers only `store_identity@1`. Verify
  [bindings](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/storage_migration.py#L191-L221) in the scope's `data/storage-identities.json`,
  UUIDs, native schema and import status separately.
- The [separate accounting store](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/storage.py#L172-L206) at `data/accounting/accounting.sqlite3`
  has its own DDL, column checks and version 1. The [service](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/composition.py#L222-L292)
  selects the Host repository with `origin_id` from
  `data/accounting/identity.json` or a read adapter for the legacy file.
  [Export](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/accounting/workplace_repository.py#L67-L91) creates an accounting file without the rest of the
  Host. During [Host import](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/history/workplace.py#L448-L475) verified old raw and accounting
  databases are protected against older writers by setting `user_version=2`.
- [Search](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L974-L978) uses a derived FTS5 file,
  `runtime/search/local-resource-search.sqlite` in Workplace or
  `.pf/runtime/local-resource-search/search.sqlite` in a project.
  [Schema version 6 and resource identity format 1](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L49-L56) live in
  index metadata. [Creation and inspection](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L1095-L1182) use custom DDL. On a
  recognized version mismatch [rebuild](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/resources/local_search.py#L1441-L1460) replaces selected
  derived tables while preserving the envelope. [Initial Workplace build](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/fresh_workplace.py#L21-L49)
  has a separate procedure. The [temporary import verification index](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/journal_scan.py#L864-L881)
  lives until its connection closes and needs no upgrade chain.
- [Restore](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/backup.py#L541-L583) verifies a copy and creates a separate file.
  Ownership of cutover stays with the store owner. [Single event journal maintenance](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_event_coordinator.py#L649-L688) is available under [specific conditions](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/concepts/execution-storage.md#L182-L219).
  This authority does not automatically cover execution import.
  [Unknown activity](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/remediation.py#L221-L249) leaves scope and kind undetermined.

### Evidence outside the current schema

The [consolidation plan](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/project_database.py#L156-L176) pins the declaration checksum of
`project_journals`. On [ordinary write admission](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/first_write.py#L89-L114), when
there is no fresh creation receipt, [expected_journal_id](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L136-L183)
compares the project and pinned checksum with the current declaration
before using each source UUID. A changed declaration can therefore
cause `project_journal_plan_conflict` even after successful DDL.

With optional raw retention, the [combined project database](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L201-L220)
[stores a reference](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L263-L283) for each archived hook.
[Reading the record](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/raw_hook_journal.py#L350-L379) resolves its
[SHA-256 reference](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project_journals.py#L344-L371). An absent object can cause
`raw_archive_unavailable`, different bytes can cause
`raw_archive_content_changed`. Back up the [project archive](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/concepts/hook-journal-sqlite.md#L12-L16)
and [Workplace archive](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/concepts/hook-journal-sqlite.md#L98-L102) with their owners.

## Differences from 1.4.0

The reviewed revisions share the same schema mechanism in
[1.4.0](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/database/schema.py#L185-L239) and [dev](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/database/schema.py#L185-L239) and the same file publication logic in
[1.4.0](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/maintenance/file_update.py#L1026-L1076) and [dev](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/file_update.py#L1026-L1085). The [1.4.0 first-run order](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/tools/processforge.py#L3992-L4018)
is preserved. On Windows the [project launcher](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project/runtime_launchers.py#L62-L110) passes streams
through `subprocess.call`, replacing the [earlier](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/project/runtime_launchers.py#L64-L102) `os.spawnv`.
[Targeted candidate refresh](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/candidate_publication.py#L157-L196) merges one site's offers into
the current cache before publishing notifications.

In 1.4.0 the [handler](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/tools/processforge.py#L20835-L20895) uses a [notification file](https://github.com/WebTolk/process-forge/blob/eaa84da91316a922798672944b4c90e43b59db4a/src/processforge_core/maintenance/documents.py#L186-L188)
at `runtime/update/notifications.json`. In dev
[#247](https://github.com/WebTolk/process-forge/issues/247) adds the
registry namespace described above. [Explicit import](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/maintenance/notifications.py#L174-L251) requires
confirmation that older writers have stopped. After SQL commit and digest
verification it saves `.json.migrated` and retires the source file.
Interrupted retirement can resume after checking the stored digest and
document. Follow the [update instructions](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/docs/getting-started/update-system.md#L15-L45). This ownership
change has its own recovery protocol.
