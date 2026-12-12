"""Read the package publication fence without taking a writer lock."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..common.ids import safe_id


def publication_path(workplace: Path) -> Path:
    """Locate the package activation publication record."""
    return workplace / "runtime/update/package-publication.json"


class PackageUnavailable(RuntimeError):
    """The package read overlapped an unfinished or completed switch."""

    code = "package_temporarily_unavailable"

    def __init__(self) -> None:
        """Initialize the package publication error with its public code."""
        super().__init__(self.code)


def legacy_pending(workplace: Path) -> Iterator[tuple[str, str]]:
    """Find legacy pending publications that require recovery."""
    runtime = workplace / "runtime/update"
    for entry in sorted((runtime / "backups").glob("*/installed-subject.yaml")):
        from .update_metadata import _read

        data = _read(entry)
        candidate = entry.parent.name
        if data.get("package_publication") == 1 or safe_id(candidate) != candidate:
            continue
        phase = data.get("phase")
        receipt = runtime / "applied" / candidate / "apply-record.yaml"
        if phase in ("backup_ready", "prepared") or (
            phase == "applied" and not receipt.is_file()
        ):
            yield candidate, str(phase)


def publication_state(workplace: Path) -> tuple[str, str]:
    """Return the generation and any pending candidate without creating files."""
    path = publication_path(workplace)
    try:
        try:
            if os.name == "nt":
                from processforge_platforms.windows_shared_read import (
                    read_published_file,
                )

                raw = read_published_file(path)
            else:
                raw = path.read_bytes()
        except FileNotFoundError:
            return "", next(
                (candidate for candidate, _ in legacy_pending(workplace)), ""
            )
        state = json.loads(raw)
        if (
            not isinstance(state, dict)
            or type(state.get("schema_version")) is not int
            or state["schema_version"] != 1
        ):
            raise ValueError("invalid publication record")
        generation, pending = state["generation"], state["pending"]
        if not isinstance(generation, str) or not re.fullmatch(
            "[0-9a-f]{32}", generation
        ):
            raise ValueError("invalid generation")
        if not isinstance(pending, str) or (pending and safe_id(pending) != pending):
            raise ValueError("invalid pending candidate")
    except (OSError, KeyError, ValueError) as error:
        raise PackageUnavailable() from error
    return generation, pending


def _checkpoint(workplace: Path) -> str:
    generation, pending = publication_state(workplace)
    if pending:
        raise PackageUnavailable()
    return generation


@contextmanager
def package_read(workplace: Path | None, expected: str | None = None) -> Iterator[str]:
    """Only return a reader's result if all its reads saw one publication."""
    if workplace is None:
        yield ""
        return
    before = _checkpoint(workplace)
    if expected is not None and before != expected:
        raise PackageUnavailable()
    try:
        yield before
    except (OSError, ValueError, SystemExit) as error:
        if publication_state(workplace) != (before, ""):
            raise PackageUnavailable() from error
        raise
    if _checkpoint(workplace) != before:
        raise PackageUnavailable()
