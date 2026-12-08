"""Immutable source names and hashes for recovery of an offline Workplace import."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..maintenance.contracts import MaintenanceError
from ..maintenance.project_event_publication import (
    _sync_parent,
    publish_immutable_bytes,
)
from ..maintenance.storage_migration import _safe


def verify(bundle: Path, available: dict[str, str]) -> set[str]:
    """Verify every previously observed source before another database or file write."""
    directory = _safe(bundle / "source-inventory")
    known: set[str] = set()
    if not directory.exists():
        return known
    if not directory.is_dir():
        raise MaintenanceError("history_backup_invalid")
    for path in directory.glob("*.json"):
        if not _safe(path).is_file():
            raise MaintenanceError("history_backup_invalid")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != path.stem:
            raise MaintenanceError("history_backup_invalid")
        try:
            records = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise MaintenanceError("history_backup_invalid") from error
        if not isinstance(records, dict) or not records:
            raise MaintenanceError("history_backup_invalid")
        for name, digest in records.items():
            if not isinstance(digest, str) or available.get(name) != digest:
                raise MaintenanceError("history_backup_invalid")
        known.update(records)
    return known


def publish(bundle: Path, records: dict[str, str]) -> None:
    """Commit this batch's complete input inventory before copying source bytes."""
    if not records:
        return
    directory = _safe(bundle / "source-inventory")
    directory.mkdir(parents=True, exist_ok=True)
    _sync_parent(bundle)
    _sync_parent(directory)
    raw = json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")
    publish_immutable_bytes(
        directory / (hashlib.sha256(raw).hexdigest() + ".json"), raw
    )
