"""Verify the explicit Workplace inbox import, retries and failure boundaries."""

from __future__ import annotations

import errno
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

with patch.object(sys, "path", [str(ROOT / "src"), *sys.path]):
    from processforge_core.maintenance.documents import UpdateDocumentReader
    from processforge_core.maintenance.notification_store import NotificationStore
    from processforge_core.maintenance.notifications import (
        NotificationError,
        UpdateNotifications,
    )
    from processforge_core.runtime.host_registry import HostRegistry


class NotificationMigration(unittest.TestCase):
    """Use a real isolated Workplace registry and historical version-one data."""

    def setUp(self) -> None:
        """Create a source with extra fields, a nullable value and an acknowledgement."""
        self.enterContext(patch.object(sys, "path", [str(ROOT / "src"), *sys.path]))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.inbox = UpdateNotifications(root, UpdateDocumentReader(ROOT))
        self.inbox.source.parent.mkdir(parents=True)
        notice = {
            "id": "notice-б",
            "subject": {
                "id": "example",
                "scope": "workplace",
                "type": "process_package",
            },
            "channel": "stable",
            "version": "2.0.0",
            "source_id": "test-provider",
            "first_seen_at": "2026-01-01T10:00:00Z",
            "status": "acknowledged",
            "acknowledged_at": "2026-01-01T10:05:00Z",
            "extra": {"provider": [None, "тест"]},
        }
        other = {**notice, "id": "notice-a", "status": "new", "acknowledged_at": None}
        self.data: dict[str, Any] = {
            "schema_version": 1,
            "notifications": [notice, other],
            "origin": "Workplace",
        }
        self.raw = (json.dumps(self.data, ensure_ascii=False) + "\r\n").encode()
        self.inbox.source.write_bytes(self.raw)

    def apply(self) -> str:
        """Confirm the offline condition only for the isolated fixture."""
        return self.inbox.migrate(apply=True, offline_confirmed=True)

    def test_explicit_import_and_clear(self) -> None:
        """Preserve exact bytes, ids, ordering and receipt across later changes."""
        inbox = self.inbox
        self.assertEqual(inbox.migrate(apply=False, offline_confirmed=False), "pending")
        with self.assertRaisesRegex(NotificationError, "offline_confirmation_required"):
            inbox.migrate(apply=True, offline_confirmed=False)
        for action in (inbox.read, inbox.clear):
            with self.assertRaisesRegex(NotificationError, "migration_required"):
                action()
        self.assertFalse(inbox.database_path.exists())
        self.assertFalse(inbox.backup.exists())
        self.assertEqual(inbox.source.read_bytes(), self.raw)

        self.assertEqual(self.apply(), "migrated")
        initial = inbox.read()
        self.assertEqual(initial.document, self.data)
        self.assertEqual(initial.source_digest, hashlib.sha256(self.raw).hexdigest())
        self.assertFalse(inbox.source.exists())
        self.assertEqual(inbox.backup.read_bytes(), self.raw)
        inbox.acknowledge("notice-a")
        updated = inbox.read()
        assert updated.document is not None
        self.assertEqual(updated.document["origin"], self.data["origin"])
        self.assertEqual(
            updated.document["notifications"][0], self.data["notifications"][0]
        )
        self.assertEqual(updated.document["notifications"][1]["status"], "acknowledged")
        self.assertEqual(self.apply(), "already_migrated")
        self.assertEqual(inbox.read(), updated)
        inbox.clear()
        self.assertEqual(self.apply(), "already_migrated")
        empty = inbox.read()
        self.assertIsNone(empty.document)
        self.assertEqual(empty.source_digest, initial.source_digest)
        self.assertGreater(empty.revision, updated.revision)

    def test_failed_save_and_interrupted_retirement(self) -> None:
        """Either side of the commit is recoverable without a second import."""
        inbox = self.inbox
        full = OSError(errno.ENOSPC, "private fixture data")
        with (
            patch.object(NotificationStore, "save", side_effect=full),
            self.assertRaises(NotificationError) as failed,
        ):
            self.apply()
        self.assertEqual(failed.exception.errno, errno.ENOSPC)
        self.assertNotIn("private fixture", str(failed.exception))
        self.assertIsNone(inbox.store.read().document)
        self.assertFalse(inbox.backup.exists())
        unlink = Path.unlink

        def interrupted(path: Path, missing_ok: bool = False) -> None:
            if path == inbox.source:
                raise full
            unlink(path, missing_ok=missing_ok)

        with (
            patch.object(Path, "unlink", interrupted),
            self.assertRaises(NotificationError),
        ):
            self.apply()
        committed = inbox.store.read()
        self.assertEqual(committed.document, self.data)
        self.assertEqual(inbox.source.read_bytes(), inbox.backup.read_bytes())
        with self.assertRaisesRegex(NotificationError, "migration_required"):
            inbox.read()
        inbox.source.write_bytes(self.raw + b" ")
        with self.assertRaisesRegex(NotificationError, "migration_conflict"):
            self.apply()
        self.assertEqual(inbox.store.read(), committed)
        inbox.source.write_bytes(self.raw)
        self.assertEqual(inbox.migrate(apply=False, offline_confirmed=False), "resume")
        self.assertEqual(self.apply(), "migrated")
        self.assertEqual(inbox.read(), committed)

    def test_damaged_host_does_not_accept_or_retire_legacy_data(self) -> None:
        """A valid schema receipt cannot stand in for the actual Host tables."""
        inbox = self.inbox
        registry = HostRegistry(inbox.workplace)
        registry.initialize_new_workplace()
        with registry._open(registry._marker(), write=True) as con:
            con.execute("DROP TABLE host_projects")
        before = registry.path.read_bytes()
        for apply in (False, True):
            with self.assertRaisesRegex(
                NotificationError, "notification_store_unsupported_schema"
            ):
                inbox.migrate(apply=apply, offline_confirmed=apply)
            self.assertEqual(registry.path.read_bytes(), before)
            self.assertEqual(inbox.source.read_bytes(), self.raw)
            self.assertFalse(inbox.backup.exists())

    def test_old_writer_cannot_replace_a_live_sql_inbox(self) -> None:
        """An old Core publishing after the new one creates a conflict."""
        inbox = self.inbox
        inbox.source.unlink()
        inbox.change(lambda _: self.data)
        inbox.acknowledge("notice-a")
        current = inbox.read()
        inbox.source.write_bytes(self.raw)
        with self.assertRaisesRegex(NotificationError, "migration_required"):
            inbox.read()
        for apply in (False, True):
            with self.assertRaisesRegex(NotificationError, "migration_conflict"):
                inbox.migrate(apply=apply, offline_confirmed=apply)
            self.assertEqual(inbox.store.read(), current)
            self.assertEqual(inbox.source.read_bytes(), self.raw)
            self.assertFalse(inbox.backup.exists())

    def test_resume_verifies_sql_content_before_retiring_the_source(self) -> None:
        """A valid but different list cannot prove that the import finished."""
        inbox = self.inbox
        digest = hashlib.sha256(self.raw).hexdigest()
        changed = {**self.data, "notifications": self.data["notifications"][1:]}
        self.assertTrue(
            inbox.store.save(inbox.store.read(), changed, source_digest=digest)
        )
        saved = inbox.store.read()
        for apply in (False, True):
            with self.assertRaisesRegex(NotificationError, "migration_conflict"):
                inbox.migrate(apply=apply, offline_confirmed=apply)
            self.assertEqual(inbox.source.read_bytes(), self.raw)
            self.assertFalse(inbox.backup.exists())
            self.assertEqual(inbox.store.read(), saved)

    def test_resume_after_commit_before_backup(self) -> None:
        """Check the committed document and receipt without replacing either."""
        inbox = self.inbox
        digest = "sha256:" + hashlib.sha256(self.raw).hexdigest()
        self.assertTrue(
            inbox.store.save(inbox.store.read(), self.data, source_digest=digest)
        )
        saved = inbox.store.read()
        self.assertEqual(inbox.migrate(apply=False, offline_confirmed=False), "resume")
        self.assertFalse(inbox.backup.exists())
        self.assertEqual(self.apply(), "migrated")
        self.assertEqual(inbox.backup.read_bytes(), self.raw)
        self.assertEqual(inbox.read(), saved)
        self.assertEqual(self.apply(), "already_migrated")

    def test_ambiguous_documents_do_not_initialize_the_database(self) -> None:
        """Reject conflicting sources, unsupported versions and duplicate keys or ids."""
        notice = self.data["notifications"][0]
        for raw in (
            self.raw.replace(b'"origin"', b'"origin": 42, "origin"'),
            self.raw.replace(b'"origin"', b'"bad": NaN, "origin"'),
            json.dumps({**self.data, "schema_version": 2}).encode(),
            json.dumps({**self.data, "notifications": [notice, notice]}).encode(),
        ):
            with self.subTest(raw=raw):
                self.inbox.source.write_bytes(raw)
                with self.assertRaisesRegex(NotificationError, "invalid_notifications"):
                    self.apply()
                self.assertEqual(self.inbox.source.read_bytes(), raw)
                self.assertFalse(self.inbox.database_path.exists())
        self.inbox.backup.write_bytes(b"other")
        with self.assertRaisesRegex(NotificationError, "migration_conflict"):
            self.apply()
        self.assertEqual(self.inbox.backup.read_bytes(), b"other")
        self.assertFalse(self.inbox.database_path.exists())
