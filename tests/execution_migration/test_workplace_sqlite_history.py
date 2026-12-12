"""Exercise SQLite-only Workplace history migration through the offline CLI."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from processforge_core.accounting.storage import SQLiteAccountingRepository
from processforge_core.composition import build_storage_migration_host
from processforge_core.configuration import ConfigurationProvider, PFConfig
from processforge_core.history import registry_checkpoint, source_checkpoint, workplace
from processforge_core.history.migration import migrate
from processforge_core.history.store import History
from processforge_core.maintenance.backup import SQLiteBackupService
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.project_journals import read_payload
from processforge_core.raw_hook_journal import RawHookJournal
from processforge_core.runtime.execution_admission import ExecutionAdmission
from processforge_core.runtime.host_registry import HostRegistry

CLI = Path(__file__).resolve().parents[2] / "tools/migrate-storage.py"
EVENT = {
    "raw_event_id": "hook-1",
    "raw_payload_hash": "digest",
    "provider": "codex",
    "adapter": "fixture",
    "received_at": "2026-01-01",
    "payload": "original body",
}
CURSOR = ("local-origin", "fixture", 9, '{"position":700}')


class WorkplaceSQLiteHistory(unittest.TestCase):
    """Keep each legacy database independent of any file journal or other store."""

    def setUp(self) -> None:
        """Use a private Workplace and an explicit, unused device configuration."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.device = root / "device.yaml"
        self.root = root / "workplace"
        self.root.mkdir()
        (self.root / "workplace.yaml").write_text(
            "workplace: {id: sqlite-only}\n", encoding="utf-8"
        )
        self.registry = HostRegistry(self.root)
        self.bundle = self.root / "maintenance/history-v1"

    def _seed(self, kind: str) -> Path:
        path = self.root / workplace.LEGACY[kind]
        if kind == "raw":
            with RawHookJournal.connection(path, writable=True) as journal:
                RawHookJournal._accept(journal, path, EVENT, retain_raw=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.with_name("identity.json").write_text(
                json.dumps({"schema_version": 1, "origin_id": CURSOR[0]}),
                encoding="utf-8",
            )
            SQLiteAccountingRepository(path)
            with closing(sqlite3.connect(path)) as con, con:
                con.execute("INSERT INTO source_cursors VALUES(?,?,?,?)", CURSOR)
        return path

    def _cli(self, action: str, *, error: str | None = None) -> dict[str, Any]:
        result = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "--workplace-root",
                str(self.root),
                "--device-config",
                str(self.device),
                "--history",
                "workplace",
                action,
                "--offline-confirmed",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            result.returncode, int(error is not None), result.stdout + result.stderr
        )
        self.assertTrue(result.stdout, result.stderr)
        report = json.loads(result.stdout)
        if error is not None:
            self.assertTrue(report["blocked"])
            self.assertEqual(report["error"]["code"], error, report)
        else:
            self.assertEqual((report["files"], report["records"]), (0, 0))
        return report

    def _apply(self) -> None:
        host = build_storage_migration_host(
            project_root=None,
            workplace_root=self.root,
            device_config_path=self.device,
            configuration=ConfigurationProvider.pinned(PFConfig()),
            offline_confirmed=True,
        )
        migrate(History(self.root, "workplace"), apply=True, host=host)

    def _checkpoint(self) -> str:
        token = (self.bundle / "registry-checkpoint").read_text(encoding="ascii")
        self.assertEqual(
            source_checkpoint.initial(self.bundle),
            source_checkpoint.InitialSources(
                {},
                token,
                workplace.database_identities(History(self.root, "workplace")),
            ),
        )
        # A separate reader must see committed proof even during the first import.
        identity = self.registry._marker()
        self.assertIsNotNone(identity)
        with self.registry._open(identity) as con:
            self.assertEqual(registry_checkpoint._token(con), token)
            self.assertEqual(source_checkpoint.database_inventory(con), {})
        return token

    def _backup_hashes(self) -> dict[Path, str]:
        return {
            path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (self.bundle / "sql").rglob("*")
            if path.is_file()
        }

    def _check_rows(self, *kinds: str) -> None:
        # Ordinary readers must still be admitted after any rejected retry.
        with History(self.root, "workplace").connection() as con:
            assert con is not None
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertIsNone(con.execute("SELECT 1 FROM history_sources").fetchone())
            owners = con.execute(
                "SELECT kind,owner_id FROM workplace_journal_domains "
                "WHERE backup IS NOT NULL"
            ).fetchall()
            expected = {"raw": "sqlite-only", "accounting": CURSOR[0]}
            self.assertEqual(dict(owners), {kind: expected[kind] for kind in kinds})
            if "raw" in kinds:
                receipts = con.execute(
                    "SELECT raw_event_id,raw_payload_hash FROM receipts"
                ).fetchall()
                self.assertEqual(
                    receipts, [(EVENT["raw_event_id"], EVENT["raw_payload_hash"])]
                )
                ((record,),) = con.execute("SELECT record FROM raw_events").fetchall()
                self.assertTrue(record.startswith("sha256:"))
                path = self.root / workplace.LEGACY["raw"]
                self.assertEqual(json.loads(read_payload(path, record)), EVENT)
            if "accounting" in kinds:
                rows = con.execute("SELECT * FROM source_cursors").fetchall()
                self.assertEqual(rows, [CURSOR])

    def _round_trip(self, kind: str) -> None:
        path = self._seed(kind)
        original = path.read_bytes()
        self.assertEqual(self._cli("--inspect")["status"], "migration_required")
        self.assertFalse(self.registry.path.exists())
        self.assertFalse(self.bundle.exists())
        self.assertEqual(path.read_bytes(), original)
        applied = self._cli("--apply")
        self.assertEqual(applied["status"], "ready")
        self.assertEqual(applied["native_records"], 2 if kind == "raw" else 1)
        token = self._checkpoint()
        self._check_rows(kind)
        (backup,) = (self.bundle / "sql").iterdir()
        frozen = path.read_bytes()
        for action in ("--inspect", "--apply", "--resume"):
            result = self._cli(action)
            self.assertEqual(path.read_bytes(), frozen)
            self.assertEqual(result["status"], "ready")
            if action != "--inspect":
                self.assertEqual(result["native_records"], 0)
            self.assertEqual(self._checkpoint(), token)
            self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
            self._check_rows(kind)
        with closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (2,))

    def test_hooks_only(self) -> None:
        """Keep the original receipt and archived hook payload across retries."""
        self._round_trip("raw")

    def test_accounting_only(self) -> None:
        """Keep the accounting origin, cursor revision and payload across retries."""
        self._round_trip("accounting")

    def _interrupt(self, kind: str) -> tuple[Path, Path]:
        path = self._seed(kind)
        original = path.read_bytes()
        create = SQLiteBackupService.create

        def interrupt(service: SQLiteBackupService, source: Path, bundle: Path) -> None:
            self.assertEqual(source, path)
            self._checkpoint()
            create(service, source, bundle)
            raise RuntimeError("interrupted after SQLite backup")

        with (
            patch.object(SQLiteBackupService, "create", interrupt),
            self.assertRaisesRegex(RuntimeError, "interrupted after SQLite backup"),
        ):
            self._apply()
        self.assertEqual(path.read_bytes(), original)
        self._checkpoint()
        (backup,) = (self.bundle / "sql").iterdir()
        SQLiteBackupService().verify(backup)
        return path, backup

    def _interrupt_and_resume(self, kind: str) -> None:
        path, backup = self._interrupt(kind)
        original = path.read_bytes()
        token = self._checkpoint()
        self.assertEqual(self._cli("--inspect")["status"], "migration_required")
        # A known empty inventory excludes a journal added during the interruption.
        journal = self.root / "runtime/events/events.ndjson"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(b'{"event_id":"late"}\n')
        self._cli("--resume", error="history_backup_invalid")
        self.assertEqual(journal.read_bytes(), b'{"event_id":"late"}\n')
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
        journal.unlink()
        for expected in (2 if kind == "raw" else 1, 0):
            resumed = self._cli("--resume")
            self.assertEqual(resumed["status"], "ready")
            self.assertEqual(resumed["native_records"], expected)
            self.assertEqual(self._checkpoint(), token)
            self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
            self._check_rows(kind)

    def test_interrupted_hooks_backup(self) -> None:
        """Recover an interrupted hook backup without duplicating receipts."""
        self._interrupt_and_resume("raw")

    def test_interrupted_accounting_backup(self) -> None:
        """Recover an interrupted accounting backup without duplicating cursors."""
        self._interrupt_and_resume("accounting")

    def test_interrupted_source_missing_or_replaced(self) -> None:
        """Require the original physical database even for a byte-identical copy."""
        path, backup = self._interrupt("raw")
        original = path.rename(self.root.parent / "original.sqlite3")
        self._cli("--resume", error="history_source_missing")
        self.assertFalse(path.exists())
        shutil.copyfile(original, path)
        self._cli("--resume", error="history_source_changed")
        self.assertEqual(path.read_bytes(), original.read_bytes())
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
        path.unlink()
        original.rename(path)
        self.assertEqual(self._cli("--resume")["status"], "ready")
        self._check_rows("raw")

    def test_interrupted_source_changed(self) -> None:
        """Do not replace an uncommitted backup with a newer version of the data."""
        path, backup = self._interrupt("accounting")
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("UPDATE source_cursors SET revision=10")
        changed = path.read_bytes()
        copies = self._backup_hashes()
        self._cli("--resume", error="history_source_changed")
        self.assertEqual(self._backup_hashes(), copies)
        self.assertEqual(path.read_bytes(), changed)
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("UPDATE source_cursors SET revision=9")
        self.assertEqual(self._cli("--resume")["native_records"], 1)
        self._check_rows("accounting")

    def test_interrupted_backup_damaged(self) -> None:
        """Verify the original backup even when the import transaction rolled back."""
        path, backup = self._interrupt("raw")
        original = path.read_bytes()
        (backup / "database.sqlite3").write_bytes(b"damaged")
        copies = self._backup_hashes()
        self._cli("--resume", error="backup_hash_mismatch")
        self.assertEqual(self._backup_hashes(), copies)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])

    def test_interrupted_batch_rejects_late_source(self) -> None:
        """An added database must not expand the interrupted migration."""
        late = self._seed("raw")
        staged = late.rename(self.root.parent / "late.sqlite3")
        path, backup = self._interrupt("accounting")
        original = path.read_bytes()
        staged.rename(late)
        self._cli("--resume", error="history_source_changed")
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
        self.assertEqual(path.read_bytes(), original)
        late.rename(staged)
        self.assertEqual(self._cli("--resume")["native_records"], 1)
        self._check_rows("accounting")

    def test_interrupted_batch_requires_both_sources(self) -> None:
        """Bind the second database before the first database is backed up."""
        accounting = self._seed("accounting")
        hooks, backup = self._interrupt("raw")
        original = hooks.read_bytes()
        token = self._checkpoint()
        first = self._backup_hashes()
        staged = accounting.rename(self.root.parent / "other.sqlite3")
        self._cli("--resume", error="history_source_missing")
        shutil.copyfile(staged, accounting)
        self._cli("--resume", error="history_source_changed")
        self.assertEqual(self._backup_hashes(), first)
        self.assertEqual(list((self.bundle / "sql").iterdir()), [backup])
        self.assertEqual(hooks.read_bytes(), original)
        self.assertEqual(accounting.read_bytes(), staged.read_bytes())
        accounting.unlink()
        staged.rename(accounting)
        for expected in (3, 0):
            self.assertEqual(self._cli("--resume")["native_records"], expected)
            self.assertEqual(self._cli("--inspect")["status"], "ready")
            self._check_rows("raw", "accounting")
            self.assertEqual(self._checkpoint(), token)
            bundles = list((self.bundle / "sql").iterdir())
            self.assertEqual(len(bundles), 2)
            for bundle in bundles:
                SQLiteBackupService().verify(bundle)
            current = self._backup_hashes()
            self.assertLessEqual(first.items(), current.items())
            if not expected:
                self.assertEqual(first, current)
            first = current

    def test_unbound_legacy_backup_requires_independent_evidence(self) -> None:
        """Existing SQLite evidence alone cannot establish the initial inventory."""
        path = self._seed("raw")
        with ExecutionAdmission().workplace(self.root):
            self.registry.ensure()
        sql = self.bundle / "sql"
        sql.mkdir(parents=True)
        SQLiteBackupService().create(path, sql / "old")
        before = (path.read_bytes(), self.registry.path.read_bytes())
        for action in ("--inspect", "--apply", "--resume"):
            result = self._cli(action, error="history_backup_invalid")
            self.assertEqual(
                result["error"]["inputs"],
                {
                    "verified_host_backup": "required",
                    "verified_journal_backup": "required",
                },
            )
            self.assertEqual(list(self.bundle.iterdir()), [sql])
            self.assertEqual(
                (path.read_bytes(), self.registry.path.read_bytes()), before
            )

    def test_replaced_registry(self) -> None:
        """Reject an earlier registry with the same store ID and no matching token."""
        path = self._seed("raw")
        earlier = self.root.parent / "earlier.sqlite3"
        with ExecutionAdmission().workplace(self.root):
            self.registry.ensure()
            shutil.copy2(self.registry.path, earlier)
            self.registry.merge({"sessions": {"kept": {"agent_id": "operator"}}})
        self._cli("--apply")
        original = path.read_bytes()
        shutil.copy2(earlier, self.registry.path)
        for action in ("--inspect", "--resume"):
            result = self._cli(action, error="history_backup_invalid")
            self.assertEqual(result["error"]["reason"], "host_checkpoint_mismatch")
            self.assertEqual(self.registry.path.read_bytes(), earlier.read_bytes())
            self.assertEqual(path.read_bytes(), original)

    def test_damaged_backup(self) -> None:
        """Refuse a damaged registered SQLite copy without replacing the source."""
        path = self._seed("raw")
        self._cli("--apply")
        original = path.read_bytes()
        (backup,) = (self.bundle / "sql").iterdir()
        (backup / "database.sqlite3").write_bytes(b"damaged")
        for action in ("--inspect", "--apply", "--resume"):
            self._cli(action, error="backup_hash_mismatch")
            self._check_rows("raw")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual((backup / "database.sqlite3").read_bytes(), b"damaged")
        self._check_rows("raw")

    def test_changed_source(self) -> None:
        """Retain both the changed source and the already imported cursor."""
        path = self._seed("accounting")
        self._cli("--apply")
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("UPDATE source_cursors SET revision=10")
        changed = path.read_bytes()
        for action in ("--inspect", "--resume"):
            self._cli(action, error="history_source_changed")
            self._check_rows("accounting")
        self.assertEqual(path.read_bytes(), changed)

    def test_replaced_source_preserves_ready_history(self) -> None:
        """Refuse a clone even after import without locking out ordinary readers."""
        path = self._seed("raw")
        self._apply()
        copies = self._backup_hashes()
        original = path.rename(self.root.parent / "original.sqlite3")
        shutil.copyfile(original, path)
        for action in ("--inspect", "--apply", "--resume"):
            self._cli(action, error="history_source_changed")
            self._check_rows("raw")
        self.assertEqual(self._backup_hashes(), copies)
        self.assertEqual(original.read_bytes(), path.read_bytes())

    def test_first_receipt_already_binds_sqlite_inputs(self) -> None:
        """Require the original SQL input even before the Host checkpoint exists."""
        path = self._seed("raw")
        with (
            patch.object(registry_checkpoint, "bind", side_effect=RuntimeError("stop")),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            self._apply()
        self.assertTrue((self.bundle / "initial-source-set").is_file())
        self.assertFalse((self.bundle / "registry-checkpoint").exists())
        original = path.rename(self.root.parent / "original.sqlite3")
        for action in ("--inspect", "--resume"):
            self._cli(action, error="history_source_missing")
        shutil.copyfile(original, path)
        self._cli("--resume", error="history_source_changed")
        self.assertFalse((self.bundle / "sql").exists())
        path.unlink()
        original.rename(path)
        self.assertEqual(self._cli("--resume")["native_records"], 2)
        self._check_rows("raw")

    def _later_source(self, first: str, second: str) -> None:
        self._seed(first)
        path = self._seed(second)
        pending = path.rename(self.root.parent / "later.sqlite3")
        self._apply()
        self._check_rows(first)
        receipt = self.bundle / "initial-source-set"
        original = receipt.read_bytes()
        copies = self._backup_hashes()
        pending.rename(path)
        self.assertEqual(self._cli("--inspect")["status"], "migration_required")
        with (
            patch.object(workplace, "freeze_imports", side_effect=RuntimeError("stop")),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            self._apply()
        self.assertEqual(self._cli("--inspect")["status"], "resume_required")
        saved = self._backup_hashes()
        self.assertLess(copies.items(), saved.items())
        for _ in range(2):
            resumed = self._cli("--resume")
            self.assertEqual(resumed["native_records"], 0)
            self.assertEqual(resumed["status"], "ready")
            self.assertEqual(receipt.read_bytes(), original)
            self.assertEqual(self._backup_hashes(), saved)
            self._check_rows(first, second)

    def test_interrupted_accounting_after_ready_hooks(self) -> None:
        """Accept a committed cursor after an earlier, independent raw migration."""
        self._later_source("raw", "accounting")

    def test_interrupted_hooks_after_ready_accounting(self) -> None:
        """Accept a committed raw event after an earlier accounting migration."""
        self._later_source("accounting", "raw")

    def _interrupt_after_commit(self) -> Path:
        path = self._seed("raw")
        with (
            patch.object(workplace, "freeze_imports", side_effect=RuntimeError("stop")),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            self._apply()
        (archive,) = (path.parent / "raw-archive").glob("*/*")
        return archive

    def test_restore_missing_payload_after_commit(self) -> None:
        """Repair a missing object from the verified copy only during application."""
        archive = self._interrupt_after_commit()
        original = archive.read_bytes()
        copies = self._backup_hashes()
        archive.unlink()
        self._cli("--inspect", error="raw_archive_unavailable")
        self.assertFalse(archive.exists())
        for _ in range(2):
            self.assertEqual(self._cli("--resume")["native_records"], 0)
            self.assertEqual(archive.read_bytes(), original)
            self._check_rows("raw")
        self.assertEqual(self._backup_hashes(), copies)

    def test_corrupt_payload_after_commit(self) -> None:
        """Keep conflicting bytes and block readiness until explicitly resolved."""
        archive = self._interrupt_after_commit()
        archive.write_bytes(b"damaged")
        for action in ("--inspect", "--resume"):
            self._cli(action, error="raw_archive_content_changed")
            self.assertEqual(archive.read_bytes(), b"damaged")
            with (
                self.assertRaisesRegex(
                    MaintenanceError, "history_migration_incomplete"
                ),
                History(self.root, "workplace").connection(),
            ):
                self.fail("Incomplete history admitted an ordinary reader")
        archive.unlink()
        self.assertEqual(self._cli("--resume")["status"], "ready")
        self._check_rows("raw")

    def test_wrong_payload_reference_after_commit(self) -> None:
        """A readable but foreign reference cannot validate the imported event."""
        archive = self._interrupt_after_commit()
        original = archive.read_bytes()
        with self.registry._open(self.registry._marker(), write=True) as con:
            con.execute("UPDATE raw_events SET record=?", ("sha256:" + "0" * 64,))
        for action in ("--inspect", "--apply"):
            self._cli(action, error="history_import_parity_failed")
        self.assertEqual(archive.read_bytes(), original)
        self.assertFalse((archive.parent.parent / "00" / ("0" * 64)).exists())

    def test_resume_restores_quarantine_without_touching_later_events(self) -> None:
        """Check both imported archives while leaving later records untouched."""
        path = self._seed("raw")
        conflict = {**EVENT, "raw_payload_hash": "different", "payload": "kept"}
        with RawHookJournal.connection(path, writable=True) as db:
            RawHookJournal._accept(db, path, conflict, retain_raw=True)
        self._apply()
        history = History(self.root, "workplace")
        with history.write_connection() as con:
            (reference,) = con.execute("SELECT record FROM quarantine").fetchone()
            later = {**EVENT, "raw_event_id": "later"}
            RawHookJournal._accept(con, path, later, retain_raw=True)
        digest = reference.removeprefix("sha256:")
        archived = path.parent / "raw-archive" / digest[:2] / digest
        archived.unlink()
        self._cli("--inspect", error="raw_archive_unavailable")
        self.assertEqual(self._cli("--resume")["native_records"], 0)
        self.assertEqual(json.loads(read_payload(path, reference)), conflict)
        with history.connection() as con:
            assert con is not None
            (record,) = con.execute(
                "SELECT record FROM raw_events WHERE raw_event_id='later'"
            ).fetchone()
            self.assertEqual(json.loads(read_payload(path, record)), later)

    def test_legacy_first_receipts_remain_readable(self) -> None:
        """Distinguish earlier receipts from the new physical SQL inventory."""
        token = "1" * 32
        self.bundle.mkdir(parents=True)
        for payload, binding in ((b"{}", None), (f"v2\n{token}\n{{}}".encode(), token)):
            proof = hashlib.sha256(payload).hexdigest().encode()
            (self.bundle / "initial-source-set").write_bytes(proof + b"\n" + payload)
            self.assertEqual(
                source_checkpoint.initial(self.bundle),
                source_checkpoint.InitialSources({}, binding),
            )

    def test_clean_workplace(self) -> None:
        """Do not publish evidence when there is nothing to back up."""
        for action in ("--apply", "--inspect", "--apply"):
            self.assertEqual(self._cli(action)["status"], "ready")
            self.assertFalse(self.bundle.exists())
        with self.registry._open(self.registry._marker()) as con:
            self.assertIsNone(registry_checkpoint._token(con))
            self.assertIsNone(source_checkpoint.database_inventory(con))

    def test_unenrolled_database(self) -> None:
        """An unqualified accounting database cannot trigger a new checkpoint."""
        path = self._seed("accounting")
        path.with_name("identity.json").unlink()
        original = path.read_bytes()
        self._cli("--apply", error="storage_enrollment_conflict")
        self.assertFalse(self.bundle.exists())
        self.assertFalse(self.registry.path.exists())
        self.assertEqual(path.read_bytes(), original)

    def test_missing_inventory_blocks_backup(self) -> None:
        """Check the durable inventory even when publication appears to succeed."""
        path = self._seed("raw")
        original = path.read_bytes()
        with (
            patch.object(source_checkpoint, "pin", return_value=None),
            self.assertRaisesRegex(MaintenanceError, "history_backup_invalid"),
        ):
            self._apply()
        self.assertFalse((self.bundle / "sql").exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self._cli("--resume")["status"], "ready")
        self._checkpoint()
        self._check_rows("raw")

    def _change_database_set(self, *, arriving: bool) -> None:
        path = self._seed("accounting")
        original = path.read_bytes()
        staged = self.root.parent / "staged.sqlite3"
        if arriving:
            path.rename(staged)
        before, after = (staged, path) if arriving else (path, staged)
        import_databases = workplace.import_databases

        def move_database(*args: Any) -> int:
            before.rename(after)
            return import_databases(*args)

        with (
            patch.object(workplace, "import_databases", move_database),
            self.assertRaisesRegex(MaintenanceError, "history_source_changed"),
        ):
            self._apply()
        self.assertFalse((self.bundle / "sql").exists())
        self.assertEqual(after.read_bytes(), original)
        if arriving:
            self.assertFalse(self.bundle.exists())
        else:
            staged.rename(path)
            self.assertEqual(self._cli("--resume")["status"], "ready")
            self._check_rows("accounting")

    def test_database_appearing_after_preparation(self) -> None:
        """Never copy a late database without a committed inventory."""
        self._change_database_set(arriving=True)

    def test_database_disappearing_after_preparation(self) -> None:
        """Refuse a vanished database until the original is restored."""
        self._change_database_set(arriving=False)
