# How Joomla and Laravel update schemas

[Русская версия](../ru/audits/sql-schema-comparison.md) · [PF proposal](sql-schema-migrations.md) · [PF inventory](sql-schema-inventory.md)

This [#236](https://github.com/WebTolk/process-forge/issues/236) comparison
uses source and manuals for the other products. Only the SQLite example
in the proposal was executed.

## Joomla 6.1.2

Compare [the pinned release](https://github.com/joomla/joomla-cms/tree/c623e73b17c749f4644cb5634f59ca683b69d17b)
with the [extension manifest guide](https://manual.joomla.org/docs/building-extensions/install-update/installation/manifest/).
The CMS and extension installers have different entry points.

1. For a fresh CMS, the [controller](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Controller/InstallationController.php#L153-L190) selects
   `base`, `supports` and `extensions`. [DatabaseModel](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/DatabaseModel.php#L295-L318)
   finds `installation/sql/<server>/<name>.sql`, then
   [splits and executes queries](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/DatabaseModel.php#L406-L441).
   [ConfigurationModel](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/installation/src/Model/ConfigurationModel.php#L81-L124) picks the greatest version
   under the server's `com_admin` update directory, resolves the ID of
   `files_joomla` and inserts it with the version into `#__schemas`.
   An empty file list fails setup. The full schema already includes the
   changes from older updates.
2. On extension installation [InstallerAdapter](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/InstallerAdapter.php#L464-L480) runs
   install SQL. [With an update section](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/InstallerAdapter.php#L821-L843) it calls
   [setSchemaVersion](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1164-L1212). For a matching `schemapath` this
   sorts filenames without `.sql` using `version_compare`, deletes the old
   row and inserts the last version. The guide says there is no record
   without update files. This method has no explicit empty-list check
   before `end($files)` for a declared empty directory. Avoid relying on
   that edge case to initialize a database.
3. During a CMS update [finaliseUpgrade](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_joomlaupdate/src/Model/UpdateModel.php#L928-L954) reads
   [joomla.xml](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/manifests/files/joomla.xml#L9-L20) and sets the root. The [installer call](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_joomlaupdate/src/Model/UpdateModel.php#L1064-L1075)
   passes `update/schemas` and the extension ID. The manifest supplies
   different MySQL and PostgreSQL paths. [parseSchemaUpdates](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1226-L1318)
   chooses the driver path, sorts versions and reads `version_id` for the
   `extension_id`. An empty result selects `0.0.0` and requests an insert.
   A read throwing `ExecutionFailureException` also selects `0.0.0` but
   retains the update flag. No matching path in the manifest or no files
   returns zero.
4. For each newer version the [loop](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1302-L1364) reads the file,
   calls `splitSql` and executes statements in order. A file read failure
   or regular SQL error returns `false`. A statement explicitly marked
   `CAN FAIL` can fail without stopping the file. Only after the file
   does [updateSchemaTable](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/libraries/src/Installer/Installer.php#L1379-L1417) update or insert its version.
   If statement three in file two fails, file one's stamp remains.
   The first two statements in file two may have taken effect. A retry
   starts that file from the beginning. No transaction here covers the
   whole file together with its stamp.

The product is 6.1.2. The latest [MySQL file](https://github.com/joomla/joomla-cms/blob/c623e73b17c749f4644cb5634f59ca683b69d17b/administrator/components/com_admin/sql/updates/mysql/6.1.0-2026-03-13.sql#L1-L11) is
`6.1.0-2026-03-13` and changes data. Selection uses
[PHP version comparison](https://www.php.net/manual/en/function.version-compare.php).
Release and schema numbers carry different information.

## Laravel 13

Sources are [framework 13.x](https://github.com/laravel/framework/tree/3add6c500f8620159d74c6b0132cbdf32b832685)
and its [application skeleton](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/composer.json#L34-L65). For example, an operator
runs `composer run setup` after checkout. The script installs dependencies,
creates `.env` if missing, generates a key and calls
`php artisan migrate --force`. [Connection settings](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/config/database.php#L19-L40)
come from the environment, defaulting to SQLite. Connection selection
precedes repository inspection. The first query can open the connection.
The separate project creation script creates the SQLite file and uses
`migrate --graceful`. For an existing installation the deployer invokes
migrations after configuring the environment and database access.

1. [MigrateCommand](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L82-L158) checks confirmation, selects the
   connection via `usingConnection`, calls `prepareDatabase` and runs
   `migrate:install` for a missing repository. With no recorded migrations
   and no `--pretend`, the [loader](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L293-L325) looks for a schema
   dump for that connection. With an applicable file it deletes the empty
   repository before loading. Remaining migrations run unless
   `--schema-only` is set. Certain missing databases have a separate
   [creation path](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Console/Migrations/MigrateCommand.php#L165-L230).
2. [Migrator](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L132-L182) gets [files keyed by name](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L607-L617),
   sorts the keys, uses `pendingMigrations` to exclude [getRan](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/DatabaseMigrationRepository.php#L40-L46)
   and explicit skip names, then loads files. [runPending](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L191-L228)
   selects the next batch number. With `--step` it increments after each
   loop iteration.
3. [runUp](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L241-L270) resolves the PHP migration. Pretending or
   `shouldRun() == false` leaves no applied row. Normally it
   [invokes](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L530-L541) `up()`, for example to
   [create user tables](https://github.com/laravel/laravel/blob/238e7861b16b8ee97a20488fc239e4c614e2793e/database/migrations/0001_01_01_000000_create_users_table.php#L12-L35). A [transaction](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migrator.php#L444-L468)
   wraps the call when the grammar supports it and
   [withinTransaction](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/Migration.php#L12-L21) is true. The
   [base grammar](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Schema/Grammars/Grammar.php#L30-L38) defaults to false.
   [PostgreSQL](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Schema/Grammars/PostgresGrammar.php#L20-L29) enables it.
4. After the call returns, the [repository](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Database/Migrations/DatabaseMigrationRepository.php#L112-L139) logs name and
   batch. If the migration transaction committed and the process exited
   before logging the name, the next run selects the file again. A batch
   number alone cannot demonstrate table state.

The [manual](https://laravel.com/docs/13.x/migrations) covers dumps and
`--isolated`. Isolation requires a shared cache with atomic locking.
The [command](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Console/Command.php#L279-L304) may return success without executing when
the [lock](https://github.com/laravel/framework/blob/3add6c500f8620159d74c6b0132cbdf32b832685/src/Illuminate/Console/CacheCommandMutex.php#L43-L61) is held. With `--graceful` a caught exception can
also become a warning with exit code 0. Check the target database itself.

## Decisions for PF

| Mechanism | Decision and rationale |
|---|---|
| Joomla dialect directory | Adopt. Keep other dialects out of the SQLite executor. |
| Joomla full schema and Laravel dump | Adapt. Require a verified baseline and coverage of prior steps. An arbitrary live dump could contain private data. |
| Version derived from filename and fallback on missing row | Reject. A missing row cannot explain existing tables. Require binding, fingerprint and explicit transitions. |
| Ordering and pending selection | Adapt. A signed or otherwise trusted manifest assigns step numbers and dependencies. Sorting names cannot resolve collisions. |
| Names and batches | Adapt. Verify the result and digests before accepting a step. Keep batch grouping for diagnostics. |
| Arbitrary PHP, skipping required steps or ignoring errors | Reject. Operations must be constrained and repeatable. Fail explicitly if the target is unreachable. |
| Separate command, exclusion and transaction handling | Adapt. Reserve the actual database, verify writer compatibility and reopen to check the result. Exit status cannot establish these facts. |

## What survives a failure

PF uses only SQLite at the examined revisions. The other rows describe
constraints on possible future drivers.

| Database and version | Commit boundary and verification |
|---|---|
| SQLite [3.45.1](https://www.sqlite.org/releaselog/3_45_1.html) in the experiment | [BEGIN IMMEDIATE](https://www.sqlite.org/lang_transaction.html) acquires the single writer slot or encounters `SQLITE_BUSY`. Normal DDL, validation and the stamp can commit together within one database. [In WAL mode](https://www.sqlite.org/lang_attach.html) a crash can split commits across attached files. Reopen and verify each file. |
| MySQL 8.4, InnoDB | An [implicit commit](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html) ends an active transaction before ordinary DDL and usually occurs afterwards as well. [Atomic DDL](https://dev.mysql.com/doc/refman/8.4/en/atomic-ddl.html) covers one supported operation. A subsequent journal write commits separately. `CREATE/DROP TEMPORARY TABLE` avoids this commit yet cannot be rolled back. The exception excludes `ALTER TABLE`. Reconcile each object. |
| MariaDB 11.4 | [MariaDB rules](https://mariadb.com/docs/server/reference/sql-statements/transactions/sql-statements-that-cause-an-implicit-commit) commit prior work even if DDL fails. Exceptions for creating and dropping temporary tables exclude `TRUNCATE` on those tables. [Crash safety](https://mariadb.com/docs/server/reference/sql-statements/data-definition/atomic-ddl) since 10.6.1 depends on the operation. For example, 11.4 cannot treat `CREATE OR REPLACE TABLE` as atomic replacement. Check both old and new objects before retrying. |
| PostgreSQL 18 | Ordinary `CREATE INDEX` can share a [transaction](https://www.postgresql.org/docs/18/tutorial-transactions.html) with the stamp. [CREATE INDEX CONCURRENTLY](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY) runs outside such a block, using multiple transactions and two scans. Failure may leave an invalid index with update overhead and possibly uniqueness enforcement. Check definition and validity, then authorize drop and retry or concurrent reindexing separately. |

For a [SQLite rebuild](https://www.sqlite.org/lang_altertable.html#making_other_kinds_of_table_schema_changes)
save dependent definitions, create the new table, copy verified rows,
drop the old table, rename the new one and recreate indexes, triggers and
views. If [foreign keys](https://www.sqlite.org/foreignkeys.html) must be
disabled, use a dedicated connection before the transaction, check
`foreign_key_check` before committing and restore the setting after commit
or rollback. Changing it inside a transaction has no effect. Verify row
preservation as part of this operation.

The experiment did not exercise concurrent WAL writes and checkpoints.
[SQLite documents a separate defect](https://www.sqlite.org/wal.html#the_wal_reset_bug)
fixed in 3.51.3 and selected earlier branches. Qualify the actual build,
patch status and concurrency mode before adoption.
