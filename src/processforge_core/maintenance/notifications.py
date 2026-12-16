"""Own the Workplace update inbox, including the one-way legacy import."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..common import clock
from ..common.checks import Check
from ..runtime.metrics import contained
from .documents import UpdateDocumentReader
from .notification_store import (
    NotificationSnapshot,
    NotificationStore,
    NotificationStoreError,
)
from .project_event_publication import _sync_parent, publish_immutable_bytes


class NotificationError(ValueError):
    """Report an inbox operation failure without exposing private data or paths."""

    def __init__(self, code: str, message: str, cause: Exception | None = None) -> None:
        self.code = code
        self.errno = getattr(cause, "errno", None)
        self.winerror = getattr(cause, "winerror", None)
        if self.errno is not None or self.winerror is not None:
            message += f" (errno={self.errno}, winerror={self.winerror})"
        super().__init__(f"{code}: {message}")


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except NotificationStoreError as error:
        raise NotificationError(
            error.code, "update notifications storage failed", error
        ) from error
    except OSError as error:
        raise NotificationError(
            "notifications_failed", "update notifications failed", error
        ) from error


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate notification field")
    return result


class UpdateNotifications:
    """Apply validated changes to one Workplace inbox using its SQL revision."""

    def __init__(self, workplace: Path, documents: UpdateDocumentReader) -> None:
        """Bind the existing Workplace and the shipped notification schema."""
        self.workplace = workplace
        self.schema = documents.schema_checks
        self.store = NotificationStore(workplace)
        self.source = documents.legacy_notifications_path(workplace)
        self.backup = self.source.with_suffix(".json.migrated")

    @property
    def database_path(self) -> Path:
        """Expose the actual notification store for the refresh summary."""
        from ..runtime.host_registry import HostRegistry

        return HostRegistry(self.workplace).path

    def _present(self, path: Path) -> bool:
        try:
            contained(path, self.workplace)
            info = path.lstat()
        except FileNotFoundError:
            return False
        except ValueError as error:
            raise NotificationError(
                "unsafe_notifications", "unexpected notification source path"
            ) from error
        if not stat.S_ISREG(info.st_mode):
            raise NotificationError(
                "unsafe_notifications", "expected a regular notification file"
            )
        return True

    def _validate(self, data: dict[str, Any]) -> None:
        checks: list[Check] = []
        self.schema.append(
            checks, data, "update-notifications.schema.json", "update notifications"
        )
        if (
            any(item.level == "FAIL" for item in checks)
            or data["schema_version"] != 1
            or len({item["id"] for item in data["notifications"]})
            != len(data["notifications"])
        ):
            raise NotificationError(
                "invalid_notifications", "invalid update notifications"
            )

    def require_current(self) -> None:
        """Block ordinary access while the old writer's file is still present."""
        with _storage_errors():
            if self._present(self.source):
                raise NotificationError(
                    "migration_required",
                    "stop older writers and run update notifications migrate "
                    "--workplace <workplace> before continuing",
                )

    def read(self) -> NotificationSnapshot:
        """Read only the bound SQL inbox, without creating or migrating anything."""
        self.require_current()
        with _storage_errors():
            snapshot = self.store.read()
            if snapshot.source_digest is None and self._present(self.backup):
                raise NotificationError(
                    "migration_conflict", "missing notification migration record"
                )
        if snapshot.document is not None:
            self._validate(snapshot.document)
        return snapshot

    def change(
        self,
        calculate: Callable[[dict[str, Any] | None], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """Recalculate from a fresh snapshot after contention, before delivery."""
        for _ in range(5):
            snapshot = self.read()
            updated = calculate(snapshot.document)
            if updated == snapshot.document:
                return updated
            if updated is not None:
                self._validate(updated)
            with _storage_errors():
                if self.store.save(snapshot, updated):
                    return updated
        raise NotificationError(
            "notifications_busy", "concurrent inbox changes, retry the operation"
        )

    def acknowledge(self, notification_id: str) -> None:
        """Acknowledge one notification while preserving concurrent publications."""

        def update(data: dict[str, Any] | None) -> dict[str, Any]:
            if data is None:
                raise NotificationError(
                    "notifications_missing", "notifications cache not found"
                )
            items = list(data["notifications"])
            for index, row in enumerate(items):
                if row["id"] == notification_id:
                    now = clock.now_utc()
                    items[index] = {
                        **row,
                        "status": "acknowledged",
                        "acknowledged_at": now,
                    }
                    return {**data, "notifications": items, "updated_at": now}
            raise NotificationError("notification_missing", "notification not found")

        self.change(update)

    def clear(self) -> None:
        """Remove the active document, retaining the revision and import receipt."""
        self.change(lambda _: None)

    def _legacy_document(self, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
            self._validate(data)
            # Reject non-finite numbers and unmatched surrogates in extensions.
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError) as error:
            raise NotificationError(
                "invalid_notifications", "invalid legacy update notifications"
            ) from error
        return data

    def migrate(self, *, apply: bool, offline_confirmed: bool) -> str:
        """Plan or finish an offline import without replaying a committed inbox."""
        if apply and not offline_confirmed:
            raise NotificationError(
                "offline_confirmation_required",
                "stop older writers and pass --offline-confirmed",
            )
        with _storage_errors():
            snapshot = self.store.read()
            if snapshot.document is not None:
                self._validate(snapshot.document)
            source = self._present(self.source)
            backup = self._present(self.backup)
            if not source and not backup and snapshot.source_digest is None:
                return "not_required"
            if not source and not backup:
                raise NotificationError(
                    "migration_conflict", "notification recovery copy missing"
                )
            raw = (self.source if source else self.backup).read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if backup and source and self.backup.read_bytes() != raw:
                raise NotificationError(
                    "migration_conflict", "different notification recovery copy"
                )
            if snapshot.source_digest is not None:
                if snapshot.source_digest.removeprefix("sha256:") != digest:
                    raise NotificationError(
                        "migration_conflict", "notification source changed"
                    )
                if not source:
                    return "already_migrated"
            elif snapshot.revision or backup:
                raise NotificationError(
                    "migration_conflict", "cannot replace an existing inbox or backup"
                )
            data = self._legacy_document(raw)
            if snapshot.source_digest is not None and snapshot.document != data:
                raise NotificationError(
                    "migration_conflict", "imported notifications differ from source"
                )
            if not apply:
                return "pending" if snapshot.source_digest is None else "resume"
            if snapshot.source_digest is None:
                if self.source.read_bytes() != raw or not self.store.save(
                    snapshot, data, source_digest=digest
                ):
                    raise NotificationError(
                        "migration_conflict", "notification import inputs changed"
                    )
                saved = self.store.read()
                if saved.source_digest != digest or saved.document != data:
                    raise NotificationError(
                        "migration_failed", "notification import verification failed"
                    )
            # Leave ordinary operations blocked if retirement is interrupted.
            # A retry checks the durable receipt and never replays the old data.
            publish_immutable_bytes(self.backup, raw)
            if not self._present(self.source) or self.source.read_bytes() != raw:
                raise NotificationError(
                    "migration_conflict", "notification source changed"
                )
            self.source.unlink()
            _sync_parent(self.source)
            return "migrated"
