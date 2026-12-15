"""Exercise cache admission and notification retries directly through Core."""

from __future__ import annotations

import errno
import json
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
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
        path = self.documents.notifications_path(self.workplace)
        for raw in (
            b"{",
            b'{"notifications":false}',
            b'{"notifications":[{}]}',
            b'{"notifications":[{"id":42}]}',
            b'{"notifications":[{"id":"a","status":"acknowledged"},{"id":"a"}]}',
        ):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self.notifications.publish(
                        self.workplace, self.refresh["candidates"], targeted=True
                    )
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(list(self.office.iterdir()), [])
                self.assertFalse(self.cache.exists())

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
        path = self.documents.notifications_path(self.workplace)
        before = path.read_bytes()
        (notification,) = json.loads(before)["notifications"]
        self.assertEqual(list(self.office.iterdir()), [])
        with patch("processforge_core.common.clock.now_utc", return_value="later"):
            self.publisher.publish(self.workplace, self.refresh, self.site)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(
            json.loads((self.office / "notification-b.json").read_bytes()),
            notification,
        )
