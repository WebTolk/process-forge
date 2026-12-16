"""Exercise update notification persistence through the real Workplace registry."""

from __future__ import annotations

import errno
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

with patch.object(sys, "path", [str(ROOT / "src"), *sys.path]):
    from processforge_core.maintenance.notification_store import (
        NotificationSnapshot,
        NotificationStore,
        NotificationStoreError,
    )
    from processforge_core.runtime.execution_admission import ExecutionAdmission
    from processforge_core.runtime.host_registry import HostRegistry


def _document(*items: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "extension": {"note": None},
        "notifications": list(items),
    }


class NotificationStoreTests(unittest.TestCase):
    """Cover store identity, atomic revisions and exact notification round trips."""

    def setUp(self) -> None:
        """Use an isolated Workplace without installed data."""
        self.enterContext(patch.object(sys, "path", [str(ROOT / "src"), *sys.path]))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.workplace = Path(directory).resolve()
        self.registry = HostRegistry(self.workplace)
        self.store = NotificationStore(self.workplace)

    def test_read_does_not_create_storage_or_register_schema(self) -> None:
        """Report revision zero on both a fresh Workplace and a Host-only registry."""
        self.assertEqual(self.store.read(), NotificationSnapshot(0, None, None, None))
        self.assertEqual(list(self.workplace.iterdir()), [])
        with ExecutionAdmission().workplace(self.workplace):
            store_id = self.registry.ensure()
        before = self.registry.path.read_bytes()
        empty = NotificationSnapshot(0, None, None, store_id)
        self.assertEqual(self.store.read(), empty)
        self.assertEqual(self.registry.path.read_bytes(), before)
        with self.registry._open(store_id) as con:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM pf_schema_versions WHERE namespace=?",
                    ("update_notifications",),
                ).fetchone()
            )

    def test_acknowledgement_survives_a_stale_refresh(self) -> None:
        """Reject a stale writer and keep the acknowledgement when it retries."""
        first = {"id": "a", "status": "notified", "acknowledged_at": None}
        second = {"id": "b", "status": "notified", "extra": ["данные", None]}
        self.assertTrue(self.store.save(self.store.read(), _document(first, second)))
        stale = NotificationStore(self.workplace).read()
        self.assertEqual(stale.document, _document(first, second))

        acknowledged = {
            **first,
            "status": "acknowledged",
            "acknowledged_at": "2026-12-16T10:01:00Z",
        }
        original_open = HostRegistry._open
        changes: list[int] = []

        @contextmanager
        def observe_writes(
            registry: HostRegistry, store_id: str | None, *, write: bool = False
        ) -> Iterator[sqlite3.Connection]:
            with original_open(registry, store_id, write=write) as con:
                yield con
                changes.append(con.total_changes)

        with patch.object(HostRegistry, "_open", observe_writes):
            self.assertTrue(self.store.save(stale, _document(acknowledged, second)))
        self.assertEqual(changes, [2])  # One notification and the list metadata.

        refreshed = {**second, "version": "2"}
        self.assertFalse(self.store.save(stale, _document(first, refreshed)))
        current = self.store.read()
        self.assertEqual(current.document, _document(acknowledged, second))
        self.assertEqual(current.revision, stale.revision + 1)
        self.assertTrue(self.store.save(current, _document(acknowledged, refreshed)))
        self.assertEqual(self.store.read().document, _document(acknowledged, refreshed))

    def test_reorder_and_clear_preserve_migration_receipt(self) -> None:
        """Keep list order, empty-list semantics and the source digest across clear."""
        digest = "sha256:" + "a" * 64
        first, second = {"id": "a"}, {"id": "b"}
        original = _document(first, second)
        fresh = self.store.read()
        self.assertTrue(self.store.save(fresh, original, source_digest=digest))
        migrated = self.store.read()
        self.assertEqual(migrated.document, original)
        self.assertEqual(migrated.source_digest, digest)

        reordered = _document(second, first)
        self.assertTrue(self.store.save(migrated, reordered))
        current = self.store.read()
        self.assertEqual(current.document, reordered)
        self.assertTrue(self.store.save(current, _document()))
        empty = self.store.read()
        self.assertEqual(empty.document, _document())
        self.assertTrue(self.store.save(empty, None))
        cleared = self.store.read()
        self.assertEqual(
            cleared,
            NotificationSnapshot(empty.revision + 1, None, digest, migrated.store_id),
        )
        self.assertFalse(self.store.save(current, original))
        with self.assertRaisesRegex(NotificationStoreError, "store_already_written"):
            self.store.save(cleared, original, source_digest=digest)
        self.assertEqual(self.store.read(), cleared)

    def test_failed_first_write_rolls_back_rows_and_namespace(self) -> None:
        """Reject metadata after real inserts and retry against the same snapshot."""
        with ExecutionAdmission().workplace(self.workplace):
            self.registry.ensure()
        before = self.store.read()
        original_open = HostRegistry._open
        changes: list[int] = []

        @contextmanager
        def reject_metadata(
            registry: HostRegistry, store_id: str | None, *, write: bool = False
        ) -> Iterator[sqlite3.Connection]:
            with original_open(registry, store_id, write=write) as con:

                def authorize(
                    action: int,
                    table: str | None,
                    _column: str | None,
                    _database: str | None,
                    _trigger: str | None,
                ) -> int:
                    if (
                        action == sqlite3.SQLITE_INSERT
                        and table == "update_notifications_meta"
                    ):
                        changes.append(con.total_changes)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                con.set_authorizer(authorize)
                try:
                    yield con
                finally:
                    con.set_authorizer(None)

        document = _document({"id": "a"}, {"id": "b"})
        with patch.object(HostRegistry, "_open", reject_metadata):
            with self.assertRaises(NotificationStoreError):
                self.store.save(before, document)
        self.assertEqual(changes, [3])  # Namespace registration and two records.
        self.assertEqual(self.store.read(), before)
        self.assertTrue(self.store.save(before, document))

    def test_duplicate_ids_are_rejected_before_creation(self) -> None:
        """Refuse an ambiguous list without initializing Host."""
        with self.assertRaisesRegex(
            NotificationStoreError, "duplicate_notification_id"
        ):
            self.store.save(self.store.read(), _document({"id": "a"}, {"id": "a"}))
        self.assertFalse(self.registry.path.exists())

    def test_legacy_or_unpublished_host_does_not_accept_writes(self) -> None:
        """Require a published Host and leave old Host state to its owner."""
        fresh = self.store.read()
        self.registry.directory.mkdir(parents=True)
        legacy = b'{"projects":[],"sessions":{}}'
        self.registry.selector.write_bytes(legacy)
        with self.assertRaisesRegex(NotificationStoreError, "unbound_host_registry"):
            self.store.read()
        with self.assertRaisesRegex(NotificationStoreError, "unbound_host_registry"):
            self.store.save(fresh, _document())
        self.assertEqual(self.registry.selector.read_bytes(), legacy)
        self.assertFalse(self.registry.path.exists())

        self.registry.selector.unlink()
        with ExecutionAdmission().workplace(self.workplace):
            store_id = self.registry.ensure()
            with self.registry._open(store_id, write=True) as con:
                con.execute("UPDATE host_control SET published=0")
        with self.assertRaisesRegex(
            NotificationStoreError, "unpublished_host_registry"
        ):
            self.store.read()
        with self.assertRaisesRegex(
            NotificationStoreError, "unpublished_host_registry"
        ):
            self.store.save(fresh, _document())

    def test_unknown_namespace_or_missing_rows_are_storage_errors(self) -> None:
        """Refuse unknown schemas and a list whose final record disappeared."""
        document = _document({"id": "a"}, {"id": "b"})
        self.assertTrue(self.store.save(self.store.read(), document))
        before = self.store.read()
        with self.registry._open(before.store_id, write=True) as con:
            con.execute(
                "UPDATE pf_schema_versions SET version=2 WHERE namespace=?",
                ("update_notifications",),
            )
        with self.assertRaisesRegex(NotificationStoreError, "unexpected_namespace"):
            self.store.read()
        with self.assertRaisesRegex(NotificationStoreError, "unexpected_namespace"):
            self.store.save(before, document)
        with self.registry._open(before.store_id, write=True) as con:
            con.execute(
                "UPDATE pf_schema_versions SET version=1 WHERE namespace=?",
                ("update_notifications",),
            )
            con.execute("DELETE FROM update_notifications_rows WHERE id=?", ("b",))
        with self.assertRaisesRegex(
            NotificationStoreError, "notification_count_mismatch"
        ):
            self.store.read()
        with self.assertRaisesRegex(
            NotificationStoreError, "notification_count_mismatch"
        ):
            self.store.save(before, None)

    def test_bound_snapshot_refuses_another_registry_id(self) -> None:
        """Treat changed binding as an error even at the same revision."""
        self.assertTrue(self.store.save(self.store.read(), _document()))
        before = self.store.read()
        foreign = replace(before, store_id="0" * 32)
        with self.assertRaisesRegex(NotificationStoreError, "registry_binding_changed"):
            self.store.save(foreign, _document({"id": "a"}))
        unbound = replace(before, store_id=None)
        with self.assertRaisesRegex(NotificationStoreError, "unbound_snapshot"):
            self.store.save(unbound, _document({"id": "a"}))
        self.assertEqual(self.store.read(), before)

        with self.registry._open(before.store_id, write=True) as con:
            con.execute("UPDATE pf_store_meta SET scope='project' WHERE singleton=1")
        with self.assertRaisesRegex(NotificationStoreError, "database_foreign"):
            self.store.read()
        with self.assertRaisesRegex(NotificationStoreError, "database_foreign"):
            self.store.save(before, _document())

    def test_os_error_has_safe_diagnostics(self) -> None:
        """Preserve native error numbers and the cause for authorized diagnostics."""
        cause = PermissionError(errno.EACCES, "denied", "private-registry")
        with patch.object(HostRegistry, "_marker", side_effect=cause):
            with self.assertRaises(NotificationStoreError) as caught:
                self.store.read()
        self.assertEqual(caught.exception.reason, "permission_denied")
        self.assertEqual(caught.exception.errno, errno.EACCES)
        self.assertIs(caught.exception.__cause__, cause)
        self.assertNotIn("private-registry", str(caught.exception))
