"""Adapt the Workplace update inbox commands to their existing CLI formats."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from processforge_core.maintenance.candidate_publication import (
    UpdateCandidatePublicationError,
    UpdateCandidatePublisher,
)
from processforge_core.maintenance.notifications import (
    NotificationError,
    UpdateNotifications,
)


@dataclass(frozen=True)
class CreateUpdateNotificationsCommand:
    """Create notifications from the latest published candidate set."""

    resolve: Callable[[str], Path]
    publisher: UpdateCandidatePublisher

    def execute(self, args: argparse.Namespace) -> int:
        """Publish under the candidate lock and report the resulting count."""
        try:
            result = self.publisher.create_notifications(self.resolve(args.workplace))
        except (NotificationError, UpdateCandidatePublicationError) as error:
            print(f"FAIL: {error}")
            return 1
        print(f"NOTIFICATIONS: {len(result['notifications'])}")
        return 0


@dataclass(frozen=True)
class ListUpdateNotificationsCommand:
    """List current notifications in the requested format."""

    inbox: Callable[[str], UpdateNotifications]

    def execute(self, args: argparse.Namespace) -> int:
        """Keep the public list independent of the SQL storage metadata."""
        try:
            data = self.inbox(args.workplace).read().document
        except NotificationError as error:
            print(f"FAIL: {error}")
            return 1
        notifications = data["notifications"] if data is not None else []
        if args.json:
            print(
                json.dumps(
                    {"schema_version": 1, "notifications": notifications},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        print("ID\tSTATUS\tSUBJECT_ID\tCURRENT\tAVAILABLE\tCHANGELOG")
        for item in notifications:
            print(
                "\t".join(
                    [
                        item["id"],
                        item["status"],
                        item["subject"]["id"],
                        item.get("current_version") or "",
                        item.get("available_version") or item["version"],
                        item.get("changelog_url") or "",
                    ]
                )
            )
        return 0


@dataclass(frozen=True)
class AcknowledgeUpdateNotificationCommand:
    """Acknowledge one notification by its published identifier."""

    inbox: Callable[[str], UpdateNotifications]

    def execute(self, args: argparse.Namespace) -> int:
        """Report success only after the inbox accepted the change."""
        try:
            self.inbox(args.workplace).acknowledge(args.notification)
        except NotificationError as error:
            if error.code == "notification_missing":
                print(f"FAIL: notification not found: {args.notification}")
            elif error.code == "notifications_missing":
                print("FAIL: notifications cache not found")
            else:
                print(f"FAIL: {error}")
            return 1
        print(f"ACKNOWLEDGED: {args.notification}")
        return 0


@dataclass(frozen=True)
class MigrateUpdateNotificationsCommand:
    """Plan a notification import or complete an explicitly offline migration."""

    inbox: Callable[[str], UpdateNotifications]

    def execute(self, args: argparse.Namespace) -> int:
        """Surface the recovery action for an outstanding import."""
        try:
            status = self.inbox(args.workplace).migrate(
                apply=args.apply, offline_confirmed=args.offline_confirmed
            )
        except NotificationError as error:
            print(f"FAIL: {error}")
            return 1
        print(f"NOTIFICATIONS: {status}")
        if status in {"pending", "resume"}:
            print(
                "Stop older writers, then repeat update notifications migrate "
                "with --apply --offline-confirmed."
            )
        return 0
