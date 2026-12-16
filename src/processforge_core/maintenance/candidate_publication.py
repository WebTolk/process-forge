"""Publish full or single-site candidate refreshes and their notifications."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common import clock
from ..common.checks import Check
from ..common.ids import safe_id
from ..common.values import as_dict, as_list
from .candidate_read import UpdateCandidateReader
from .documents import UpdateDocumentReader
from .notifications import NotificationError, UpdateNotifications
from .temporary_disposal import CleanupError, atomic_staging
from .versions import OfferedChannels


class UpdateCandidatePublicationError(RuntimeError):
    """Report the failed operation without exposing paths or provider data."""

    def __init__(
        self, code: str, message: str, cause: OSError | NotificationError | None = None
    ) -> None:
        self.code = code
        self.errno = cause.errno if cause is not None else None
        self.winerror = getattr(cause, "winerror", None)
        if self.errno is not None or self.winerror is not None:
            message += f" (errno={self.errno}, winerror={self.winerror})"
        super().__init__(message)


def _write_json(path: Path, data: dict[str, Any], *, atomic: bool) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    if atomic:
        with atomic_staging(path) as temporary:
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, path)
    else:
        path.write_text(text, encoding="utf-8")


def _offer_stamp(candidate: dict[str, Any], scope: str, channel: str) -> str:
    """Bind the mutable scope and channel to an exact site and release."""
    subject = candidate["subject"]
    fields = (
        candidate.get("site_id"),
        candidate["id"],
        subject["type"],
        subject["id"],
        candidate["source_id"],
        candidate["available_version"],
        scope,
        channel,
    )
    return hashlib.sha256(json.dumps(fields).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class UpdateCandidatePublisher:
    """Serialize refresh writers and preserve records owned by other sites."""

    documents: UpdateDocumentReader
    notifications: UpdateNotificationPublisher

    def publish(
        self,
        workplace_root: Path,
        refresh: dict[str, Any],
        site: dict[str, Any] | None,
        *,
        offered_channels: OfferedChannels = frozenset(),
    ) -> Path:
        """Switch the cache, then notify for this refresh under the same lock."""
        with self._writer(workplace_root) as path:
            self._publish_locked(workplace_root, path, refresh, site, offered_channels)
        return path

    @contextmanager
    def _writer(self, workplace_root: Path) -> Iterator[Path]:
        """Order candidate mutations and create before the short inbox write."""
        from ..runtime import execution_admission

        inbox = UpdateNotifications(workplace_root, self.documents)
        try:
            inbox.require_current()
        except NotificationError as error:
            raise UpdateCandidatePublicationError(error.code, str(error)) from error
        path = self.documents.candidates_path(workplace_root)
        stack = ExitStack()
        try:
            stack.enter_context(
                execution_admission.wait_registry_file_lock(
                    path, deadline=time.monotonic() + 30.0
                )
            )
        except execution_admission.RegistryLockTimeout as error:
            raise UpdateCandidatePublicationError(
                "cache_lock_timeout", f"candidate cache lock: {error}"
            ) from error
        except OSError as error:
            raise UpdateCandidatePublicationError(
                "cache_lock_failed", "candidate cache lock failed", error
            ) from error
        try:
            yield path
        except BaseException as primary:
            # Give the registry lock the original failure for its cleanup notes.
            try:
                stack.__exit__(type(primary), primary, primary.__traceback__)
            except OSError as cleanup:
                primary.add_note(f"cache_unlock_failed:{type(cleanup).__name__}")
            raise
        else:
            try:
                stack.close()
            except OSError as error:
                raise UpdateCandidatePublicationError(
                    "cache_unlock_failed", "candidate cache lock release failed", error
                ) from error

    def create_notifications(self, workplace_root: Path) -> dict[str, Any]:
        """Read candidates under their publishing lock before creating notices."""
        with self._writer(workplace_root):
            try:
                reader = UpdateCandidateReader(self.documents.distribution_root)
                rows = as_list(reader.read(workplace_root).get("candidates"))
                return self.notifications.publish(
                    workplace_root, [row for row in rows if isinstance(row, dict)]
                )
            except OSError as error:
                raise UpdateCandidatePublicationError(
                    "notifications_failed", "update notifications failed", error
                ) from error

    def clear(self, workplace_root: Path) -> None:
        """Clear the SQL inbox before removing the replaceable offer cache."""
        with self._writer(workplace_root) as path:
            UpdateNotifications(workplace_root, self.documents).clear()
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                raise UpdateCandidatePublicationError(
                    "cache_clear_failed",
                    "notifications cleared, retry clearing the candidate cache",
                    error,
                ) from error

    def _publish_locked(
        self,
        workplace_root: Path,
        path: Path,
        refresh: dict[str, Any],
        site: dict[str, Any] | None,
        offered_channels: OfferedChannels,
    ) -> None:
        cache = refresh
        prior: dict[str, dict[str, Any]] = {}
        if site is not None:
            try:
                cache, prior = self._merge_site(path, site, refresh)
            except OSError as error:
                raise UpdateCandidatePublicationError(
                    "cache_read_failed", "candidate cache read failed", error
                ) from error
        try:
            _write_json(path, cache, atomic=True)
        except CleanupError as error:
            raise UpdateCandidatePublicationError(
                "cache_cleanup_failed",
                "candidate cache published, staging cleanup failed",
                error,
            ) from error
        except OSError as error:
            raise UpdateCandidatePublicationError(
                "cache_publish_failed", "candidate cache publication failed", error
            ) from error
        except (TypeError, ValueError, RecursionError) as error:
            raise UpdateCandidatePublicationError(
                "invalid_candidate_metadata",
                "candidate cache publication failed: invalid candidate metadata",
            ) from error

        candidates = refresh["candidates"]
        if candidates or site is None:
            try:
                self.notifications.publish(
                    workplace_root,
                    candidates,
                    targeted=site is not None,
                    prior=prior,
                    offered_channels=offered_channels,
                    origins=as_dict(cache.get("notification_origins")),
                )
            except NotificationError as error:
                if error.code == "invalid_notifications":
                    raise UpdateCandidatePublicationError(
                        error.code,
                        "candidate cache published, update notifications are invalid",
                    ) from error
                raise UpdateCandidatePublicationError(
                    error.code,
                    f"candidate cache published, update notifications failed ({error.code})",
                    error,
                ) from error
            except (ValueError, RecursionError) as error:
                raise UpdateCandidatePublicationError(
                    "invalid_notifications",
                    "candidate cache published, update notifications are invalid",
                ) from error
            except OSError as error:
                raise UpdateCandidatePublicationError(
                    "notifications_failed",
                    "candidate cache published, update notifications failed",
                    error,
                ) from error

    def _merge_site(
        self, path: Path, site: dict[str, Any], refresh: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Return the merged cache and the offers it replaces under the lock."""
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return refresh, {}
        except (ValueError, RecursionError) as error:
            raise UpdateCandidatePublicationError(
                "invalid_cache", "candidate cache is invalid"
            ) from error
        checks: list[Check] = []
        self.documents.schema_checks.append(
            checks, previous, "update-candidates.schema.json", "candidate cache"
        )
        if (
            any(item.level == "FAIL" for item in checks)
            or previous["schema_version"] != 1
        ):
            raise UpdateCandidatePublicationError(
                "invalid_cache", "candidate cache is invalid"
            )

        subject = site["subject"]
        site_id = site["site_id"]
        source_id = site["source"]["id"]
        retained = []
        replaced = []
        for item in previous["candidates"]:
            if (
                item["subject"]["type"] == subject["type"]
                and item["subject"]["id"] == subject["id"]
                and item["source_id"] == source_id
                and item.get("site_id") in (site_id, None)
            ):
                replaced.append(item)
            else:
                retained.append(item)
        current = {row["id"]: row for row in refresh["candidates"]}
        if any(item.get("id") in current for item in retained):
            raise UpdateCandidatePublicationError(
                "candidate_id_conflict",
                "candidate cache has a conflicting candidate ID",
            )
        prior = {item["id"]: item for item in replaced if item["id"] in current}
        merged = {
            **previous,
            "generated_at": refresh["generated_at"],
            "candidates": retained + refresh["candidates"],
            "conflicts": [
                item for item in previous["conflicts"] if item.get("site_id") != site_id
            ]
            + refresh["conflicts"],
        }
        # A pin can withdraw the only proof of an earlier channel. A failed
        # notification write can do the same after a successful cache switch.
        # Keep one fingerprint per site in that same atomic cache publication.
        # Repeating the new selection must not overwrite it with its own stamp.
        for old in replaced:
            new = current.get(old["id"])
            scope = old["subject"]["scope"]
            channel = old.get("channel") or "stable"
            if new is not None and (
                scope == new["subject"]["scope"]
                and channel == (new.get("channel") or "stable")
            ):
                continue
            if old["status"] == "available":
                origins = as_dict(previous.get("notification_origins"))
                stamp = _offer_stamp({**old, "site_id": site_id}, scope, channel)
                merged["notification_origins"] = {**origins, site_id: stamp}
                break
        return merged, prior


@dataclass(frozen=True)
class UpdateNotificationPublisher:
    """Deliver cached offers for refresh and the standalone notifications command."""

    documents: UpdateDocumentReader

    @staticmethod
    def _matches_offer(notice: dict[str, Any], candidate: dict[str, Any]) -> bool:
        """Check the selected offer before reusing a notice or its acknowledgement."""
        subject = as_dict(candidate.get("subject"))
        version = candidate.get("available_version")
        return (
            notice.get("candidate_id", candidate["id"]) == candidate["id"]
            and notice["source_id"] == candidate.get("source_id")
            and notice["version"] == version
            and notice.get("available_version") in (None, version)
            and notice["subject"]["type"] == subject.get("type")
            and notice["subject"]["id"] == subject.get("id")
        )

    def _discovered_scope(
        self, workplace_root: Path, candidate: dict[str, Any], subject: dict[str, Any]
    ) -> bool:
        """Recover the previous site scope after the cache has already switched."""
        path = self.documents.derived_sites_path(workplace_root)
        try:
            data = as_dict(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return False
        return any(
            isinstance(site, dict)
            and site.get("site_id") == candidate.get("site_id")
            and as_dict(site.get("source")).get("id") == candidate["source_id"]
            and all(
                as_dict(site.get("subject")).get(key) == subject[key]
                for key in ("type", "id", "scope")
            )
            for site in as_list(data.get("sites"))
        )

    def _validate_saved_notice(
        self,
        workplace_root: Path,
        notice: dict[str, Any],
        candidate: dict[str, Any],
        prior: dict[str, Any] | None,
        offered_channels: OfferedChannels,
        origins: dict[str, Any],
    ) -> None:
        """Require the same offer and proof of any scope or channel change."""
        if not self._matches_offer(notice, candidate):
            raise ValueError("update notification does not match the candidate")
        previous = notice["subject"]
        subject = candidate["subject"]
        site_id = candidate.get("site_id")
        remembered = site_id and origins.get(site_id) == _offer_stamp(
            candidate, previous["scope"], notice["channel"]
        )
        known = (
            prior is not None
            and self._matches_offer(notice, prior)
            and prior["subject"]["scope"] == previous["scope"]
        )
        # Official installation moves a legacy pack into the global scope.
        # Scope is absent from both the site key and the candidate ID.
        if previous["scope"] != subject["scope"] and not (
            candidate.get("managed_official_pack") is True
            and subject["type"] == "process_package"
            and subject["scope"] == "global"
            and (
                known
                or remembered
                or self._discovered_scope(workplace_root, candidate, previous)
            )
        ):
            raise ValueError("unexpected update notification scope")
        # Channel is not part of the ID. On a retry the cache may already
        # have switched, so the selected release can prove the old channel.
        old_channel = notice["channel"]
        if remembered or old_channel == (candidate.get("channel") or "stable"):
            return
        # A legacy scope is usable only after the site check above.
        if any(
            (scope, old_channel) in offered_channels
            for scope in (subject["scope"], previous["scope"])
        ):
            return
        if known and prior and old_channel == (prior.get("channel") or "stable"):
            return
        raise ValueError("unexpected update notification channel")

    def publish(
        self,
        workplace_root: Path,
        candidates: list[dict[str, Any]],
        *,
        targeted: bool = False,
        prior: dict[str, dict[str, Any]] | None = None,
        offered_channels: OfferedChannels = frozenset(),
        origins: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create update notifications for the supplied candidate records."""
        inbox = UpdateNotifications(workplace_root, self.documents)
        selected_ids = {
            f"notification-{candidate.get('id')}"
            for candidate in candidates
            if candidate.get("status") == "available"
        }

        def calculate(data: dict[str, Any] | None) -> dict[str, Any] | None:
            return self._offers(
                data,
                workplace_root,
                candidates,
                targeted,
                prior,
                offered_channels,
                origins,
            )

        result = inbox.change(calculate) or {"schema_version": 1, "notifications": []}
        delivery = result
        if targeted:
            delivery = {
                "notifications": [
                    row for row in result["notifications"] if row["id"] in selected_ids
                ]
            }
        self.mirror(workplace_root, delivery, atomic=targeted)
        return result

    def _offers(
        self,
        data: dict[str, Any] | None,
        workplace_root: Path,
        candidates: list[dict[str, Any]],
        targeted: bool,
        prior: dict[str, dict[str, Any]] | None,
        offered_channels: OfferedChannels,
        origins: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        existing = {row["id"]: row for row in (data or {}).get("notifications", [])}
        now = clock.now_utc()
        changed = False
        for candidate in candidates:
            if candidate.get("status") != "available":
                continue
            notification_id = f"notification-{candidate.get('id')}"
            previous = existing.get(notification_id, {})
            channel = candidate.get("channel") or "stable"
            if targeted and previous:
                self._validate_saved_notice(
                    workplace_root,
                    previous,
                    candidate,
                    (prior or {}).get(candidate["id"]),
                    offered_channels,
                    origins or {},
                )
                scope = candidate["subject"]["scope"]
                if (
                    previous["channel"] != channel
                    or previous["subject"]["scope"] != scope
                ):
                    existing[notification_id] = {
                        **previous,
                        "channel": channel,
                        "subject": {**previous["subject"], "scope": scope},
                    }
                    changed = True
                continue
            if previous.get("status") == "acknowledged":
                continue
            subject = as_dict(candidate.get("subject"))
            changed = True
            existing[notification_id] = {
                **previous,
                "id": notification_id,
                "type": "update_available",
                "candidate_id": candidate.get("id"),
                "subject": subject,
                "channel": channel,
                "version": candidate.get("available_version"),
                "current_version": candidate.get("installed_version")
                or candidate.get("current_version"),
                "available_version": candidate.get("available_version"),
                "source_id": candidate.get("source_id"),
                "changelog_url": candidate.get("changelog_url"),
                "message": f"Update available: {subject.get('id')} {candidate.get('installed_version') or 'unknown'} -> {candidate.get('available_version')}",
                "first_seen_at": previous.get("first_seen_at") or now,
                "last_notified_at": now,
                "status": "notified",
                "acknowledged_at": None,
                "snoozed_until": None,
            }
        if targeted and not changed:
            return data
        return {
            **(data or {}),
            "schema_version": 1,
            "updated_at": now,
            "notifications": sorted(
                existing.values(), key=lambda item: str(item.get("id"))
            ),
        }

    @staticmethod
    def mirror(
        workplace_root: Path, notifications: dict[str, Any], *, atomic: bool = False
    ) -> None:
        """Copy update notifications to the configured director inbox."""
        office = workplace_root / "director" / "inbox"
        if not office.is_dir():
            return
        for item in (
            notifications.get("notifications", [])
            if isinstance(notifications.get("notifications"), list)
            else []
        ):
            if not isinstance(item, dict) or item.get("status") == "acknowledged":
                continue
            target = office / f"{safe_id(str(item.get('id')))}.json"
            if target.exists():
                continue
            _write_json(target, item, atomic=atomic)
