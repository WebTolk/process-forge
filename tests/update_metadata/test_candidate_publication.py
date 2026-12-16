"""Exercise cache admission and notification retries directly through Core."""

from __future__ import annotations

import errno
import json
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
    from processforge_core.maintenance.candidate_publication import (
        UpdateCandidatePublicationError,
        UpdateCandidatePublisher,
        UpdateNotificationPublisher,
    )
    from processforge_core.maintenance.documents import UpdateDocumentReader
    from processforge_core.maintenance.notification_store import NotificationStore
    from processforge_core.maintenance.notifications import (
        NotificationError,
        UpdateNotifications,
    )
    from processforge_core.maintenance.versions import UpdateVersionSelectionPolicy
    from processforge_core.runtime import execution_admission


def _refresh(name: str) -> dict[str, Any]:
    subject = {"id": name, "type": "process_package", "scope": "workplace"}
    return {
        "schema_version": 1,
        "channel": "stable",
        "generated_at": "2026-12-15T00:00:00Z",
        "candidates": [
            {
                "id": name,
                "subject": subject,
                "source_id": "provider",
                "site_id": f"site-{name}",
                "available_version": "1.0.0",
                "status": "available",
                "installable": True,
            }
        ],
        "conflicts": [],
    }


class CandidatePublication(unittest.TestCase):
    """Check writer ordering without a timing race or a CLI callback."""

    def setUp(self) -> None:
        """Create an isolated candidate store and a Director inbox."""
        self.enterContext(patch.object(sys, "path", [str(ROOT / "src"), *sys.path]))
        self.workplace = Path(
            self.enterContext(tempfile.TemporaryDirectory())
        ).resolve()
        self.documents = UpdateDocumentReader(ROOT)
        self.notifications = UpdateNotificationPublisher(self.documents)
        self.publisher = UpdateCandidatePublisher(self.documents, self.notifications)
        self.store = NotificationStore(self.workplace)
        self.cache = self.documents.candidates_path(self.workplace)
        self.cache.parent.mkdir(parents=True)
        self.office = self.workplace / "director" / "inbox"
        self.office.mkdir(parents=True)
        self.refresh = _refresh("b")
        self.site = {
            "site_id": "site-b",
            "source": {"id": "provider"},
            "subject": self.refresh["candidates"][0]["subject"],
        }

    def _document(self) -> dict[str, Any]:
        document = self.store.read().document
        assert document is not None
        return document

    def _save(self, document: dict[str, Any]) -> None:
        self.assertTrue(self.store.save(self.store.read(), document))

    def test_missing_host_with_history_checkpoint_preserves_cache(self) -> None:
        """A lost registry is not an empty Workplace, even after losing its folder."""
        checkpoint = self.workplace / "maintenance/history-v1"
        checkpoint.mkdir(parents=True)
        self.cache.write_bytes(b"retained")
        inbox = UpdateNotifications(self.workplace, self.documents)
        with self.assertRaisesRegex(
            NotificationError, "notification_store_unavailable"
        ):
            inbox.read()
        with self.assertRaisesRegex(
            NotificationError, "notification_store_unavailable"
        ):
            self.publisher.clear(self.workplace)
        self.assertEqual(self.cache.read_bytes(), b"retained")
        self.assertFalse(inbox.database_path.exists())

    def test_unlock_failure_keeps_the_publication_error(self) -> None:
        """The real registry lock must see the primary failure before cleanup."""
        marker, _ = execution_admission._registry_lock_paths(self.cache)
        original = Path.unlink

        def deny_marker(path: Path, missing_ok: bool = False) -> None:
            if path == marker:
                raise PermissionError(errno.EACCES, "private marker")
            original(path, missing_ok=missing_ok)

        failure = UpdateCandidatePublicationError("cache_publish_failed", "primary")
        with (
            patch.object(Path, "unlink", deny_marker),
            patch.object(
                UpdateCandidatePublisher, "_publish_locked", side_effect=failure
            ),
            self.assertRaises(UpdateCandidatePublicationError) as caught,
        ):
            self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertIs(caught.exception, failure)
        self.assertIn(
            "registry_lock_owner_cleanup_failed:PermissionError", failure.__notes__
        )

    def test_unexpected_release_error_preserves_interrupt_or_reports_code(self) -> None:
        """Keep signals primary and classify release failures after success."""

        @contextmanager
        def broken_unlock(path: Path, *, deadline: float) -> Iterator[None]:
            try:
                yield
            finally:
                raise PermissionError(errno.EACCES, "private marker")

        with (
            patch.object(execution_admission, "wait_registry_file_lock", broken_unlock),
            self.assertRaises(UpdateCandidatePublicationError) as caught,
        ):
            self.publisher.clear(self.workplace)
        self.assertEqual(caught.exception.code, "cache_unlock_failed")
        self.assertEqual(caught.exception.errno, errno.EACCES)
        self.assertNotIn("private marker", str(caught.exception))

        signal = KeyboardInterrupt()
        with (
            patch.object(execution_admission, "wait_registry_file_lock", broken_unlock),
            patch.object(UpdateNotifications, "clear", side_effect=signal),
            self.assertRaises(KeyboardInterrupt) as interrupted,
        ):
            self.publisher.clear(self.workplace)
        self.assertIs(interrupted.exception, signal)
        self.assertIn("cache_unlock_failed:PermissionError", signal.__notes__)

    def test_merge_reads_the_last_commit_under_the_writer_lock(self) -> None:
        """A writer that publishes while we wait must keep its own candidate."""
        wait = execution_admission.wait_registry_file_lock
        other = _refresh("a")

        @contextmanager
        def contested(path: Path, *, deadline: float) -> Iterator[None]:
            self.assertEqual(path, self.cache)
            with wait(path, deadline=deadline):
                path.write_text(json.dumps(other), encoding="utf-8")
                yield

        with patch.object(execution_admission, "wait_registry_file_lock", contested):
            path = self.publisher.publish(self.workplace, self.refresh, self.site)

        self.assertEqual(path, self.cache)
        self.assertEqual(
            json.loads(path.read_bytes())["candidates"],
            other["candidates"] + self.refresh["candidates"],
        )
        self.assertEqual(
            [p.name for p in self.office.iterdir()], ["notification-b.json"]
        )

    def test_targeted_notifications_reject_corruption_without_losing_rows(self) -> None:
        """A targeted call cannot reconstruct notifications for other sites."""
        path = self.documents.legacy_notifications_path(self.workplace)
        inbox = UpdateNotifications(self.workplace, self.documents)
        for raw in (
            b"{",
            b'{"notifications":false}',
            b'{"notifications":[{}]}',
            b'{"notifications":[{"id":42}]}',
            b'{"notifications":[{"id":"a","status":"acknowledged"},{"id":"a"}]}',
        ):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "invalid_notifications"):
                    inbox.migrate(apply=True, offline_confirmed=True)
                with self.assertRaisesRegex(ValueError, "migration_required"):
                    self.notifications.publish(
                        self.workplace, self.refresh["candidates"], targeted=True
                    )
                self.assertIsNone(self.store.read().document)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(list(self.office.iterdir()), [])
                self.assertFalse(self.cache.exists())

    def test_targeted_retry_validates_saved_notice_before_delivery(self) -> None:
        """Only a complete notice for the same offer may reach the inbox."""
        with patch.object(UpdateNotificationPublisher, "mirror"):
            self.notifications.publish(
                self.workplace, self.refresh["candidates"], targeted=True
            )
        original = self.store.read()
        doc = self._document()
        (notice,) = doc["notifications"]
        other = {**notice["subject"], "id": "other"}
        wrong_scope = {**notice["subject"], "scope": "unrelated"}
        for changes in (
            {"schema_version": 2},
            {"notifications": [{"id": notice["id"]}]},
            {"notifications": [notice, notice]},
            {"notifications": [{**notice, "status": "invalid"}]},
            {"notifications": [{**notice, "subject": other}]},
            {"notifications": [{**notice, "subject": wrong_scope}]},
            {"notifications": [{**notice, "version": "2.0.0"}]},
            {"notifications": [{**notice, "source_id": "other"}]},
            {"notifications": [{**notice, "channel": "other"}]},
            {"notifications": [{**notice, "candidate_id": "other"}]},
            {"notifications": [{**notice, "available_version": "2.0.0"}]},
        ):
            with self.subTest(changes=changes):
                damaged = replace(original, document={**doc, **changes})
                with (
                    patch.object(NotificationStore, "read", return_value=damaged),
                    self.assertRaisesRegex(
                        UpdateCandidatePublicationError,
                        "candidate cache published, update notifications are invalid",
                    ) as caught,
                ):
                    self.publisher.publish(self.workplace, self.refresh, self.site)
                self.assertEqual(caught.exception.code, "invalid_notifications")
                self.assertEqual(json.loads(self.cache.read_bytes()), self.refresh)
                self.assertEqual(self.store.read(), original)
                self.assertEqual(list(self.office.iterdir()), [])

        acknowledged = {**notice, "status": "acknowledged"}
        # Older records may lack the optional candidate_id field.
        del acknowledged["candidate_id"]
        self._save({**doc, "notifications": [acknowledged]})
        saved = self.store.read()
        self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertEqual(self.store.read(), saved)
        self.assertEqual(list(self.office.iterdir()), [])

        self._save(doc)
        restored = self.store.read()
        self.publisher.publish(self.workplace, self.refresh, self.site)
        delivered = self.office / "notification-b.json"
        self.assertEqual(json.loads(delivered.read_bytes()), notice)
        # A retry cannot replace a message already handled by Director.
        delivered.write_bytes(b"handled")
        self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertEqual(delivered.read_bytes(), b"handled")
        self.assertEqual(self.store.read(), restored)

    def test_channel_switch_requires_evidence_for_the_previous_channel(self) -> None:
        """Use the verified earlier site record even if it is no longer offered."""
        self.publisher.publish(self.workplace, self.refresh, self.site)
        (notice,) = self._document()["notifications"]
        self.refresh["candidates"][0]["channel"] = "beta"
        self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertEqual(
            self._document()["notifications"],
            [{**notice, "channel": "beta"}],
        )
        switched = json.loads(self.cache.read_bytes())
        origins = switched.pop("notification_origins")
        self.assertEqual(set(origins), {self.site["site_id"]})
        self.assertEqual(switched, self.refresh)

    def test_channel_evidence_is_scoped_to_the_same_offer(self) -> None:
        """A different site, scope or version cannot prove the old channel."""
        self.publisher.publish(self.workplace, self.refresh, self.site)
        old = self.store.read()
        candidate = self.refresh["candidates"][0]
        candidate["channel"] = "beta"
        selected = {**candidate, "version": candidate["available_version"]}
        release = {"version": selected["version"], "channels": ["stable"]}
        owner = {**candidate["subject"], "versions": [release]}
        manifest = {
            "subjects": [
                {**owner, "scope": "project"},
                {**owner, "id": "other"},
                {**owner, "versions": [{**release, "version": "2.0.0"}]},
                {**owner, "versions": [{**release, "source": {"id": "other"}}]},
            ]
        }
        channels = UpdateVersionSelectionPolicy.offered_channels(manifest, selected)
        self.assertEqual(channels, {("project", "stable")})
        with self.assertRaisesRegex(
            ValueError, "unexpected update notification channel"
        ):
            self.notifications.publish(
                self.workplace,
                [candidate],
                targeted=True,
                offered_channels=channels,
            )
        self.assertEqual(self.store.read(), old)

    def test_retry_channel_switch_after_notification_write_failure(self) -> None:
        """A missing old channel remains provable after repeated failures."""
        self.publisher.publish(self.workplace, self.refresh, self.site)
        old = self.store.read()
        doc = self._document()
        (notice,) = doc["notifications"]
        self.refresh["candidates"][0]["channel"] = "beta"
        channels = frozenset({("workplace", "beta")})
        for _ in range(2):
            with (
                patch.object(
                    NotificationStore, "save", side_effect=OSError(errno.ENOSPC, "full")
                ),
                self.assertRaisesRegex(
                    UpdateCandidatePublicationError, "update notifications failed"
                ),
            ):
                self.publisher.publish(
                    self.workplace, self.refresh, self.site, offered_channels=channels
                )
            switched = json.loads(self.cache.read_bytes())
            origins = switched.pop("notification_origins")
            self.assertRegex(origins[self.site["site_id"]], "^[a-f0-9]{64}$")
            self.assertEqual(switched, self.refresh)
            self.assertEqual(self.store.read(), old)
        # A receipt for stable does not authorize an arbitrary previous channel.
        bad = {**notice, "channel": "other"}
        self._save({"schema_version": 1, "notifications": [bad]})
        with self.assertRaisesRegex(
            UpdateCandidatePublicationError, "update notifications are invalid"
        ):
            self.publisher.publish(
                self.workplace, self.refresh, self.site, offered_channels=channels
            )
        self._save(doc)
        self.publisher.publish(
            self.workplace, self.refresh, self.site, offered_channels=channels
        )
        self.assertEqual(
            self._document()["notifications"],
            [{**notice, "channel": "beta"}],
        )

    def test_retry_repairs_inbox_without_rewriting_notifications(self) -> None:
        """Retry the undelivered notification after a successful cache switch."""
        with (
            patch.object(
                UpdateNotificationPublisher,
                "mirror",
                side_effect=OSError(errno.ENOSPC, "private fixture detail"),
            ),
            self.assertRaisesRegex(
                UpdateCandidatePublicationError,
                "candidate cache published, update notifications failed",
            ) as caught,
        ):
            self.publisher.publish(self.workplace, self.refresh, self.site)

        self.assertEqual(caught.exception.code, "notifications_failed")
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertNotIn("private fixture detail", str(caught.exception))
        self.assertEqual(json.loads(self.cache.read_bytes()), self.refresh)
        before = self.store.read()
        (notification,) = self._document()["notifications"]
        self.assertEqual(list(self.office.iterdir()), [])
        with patch("processforge_core.common.clock.now_utc", return_value="later"):
            self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertEqual(self.store.read(), before)
        self.assertEqual(
            json.loads((self.office / "notification-b.json").read_bytes()),
            notification,
        )
