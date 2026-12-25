"""Two replaceable copies of the small set of unfinished Work starts."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..maintenance.temporary_disposal import atomic_staging
from .start_intent import (
    MAX_START_BYTES,
    StartIntentError,
    fingerprint,
    present,
    read_record,
    valid_identifier,
)

# A legacy */start-intent.json reader must refuse to publish after activation.
DIRECTORY = ".start-publications"
FILENAMES = ("start-intent.json", "pending.json")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
_INVALID = "work_start_index_invalid"
_KIND = "pf.work.start-publications"
_VERSION = 1


@dataclass(frozen=True)
class Witness:
    """Bind the two reserved identities to one immutable intent."""

    run_id: str
    assignment_id: str
    checksum: str
    phase: str = "pending"

    @classmethod
    def from_intent(cls, intent: dict[str, Any], phase: str = "pending") -> Witness:
        """Extract an entry from an already validated intent."""
        return cls(
            intent["run"]["id"], intent["assignment"]["id"], intent["checksum"], phase
        )

    @classmethod
    def decode(cls, raw: Any) -> Witness:
        """Reject invalid identifiers before constructing any project path."""
        if not isinstance(raw, dict):
            raise StartIntentError(_INVALID)
        try:
            entry = cls(**raw)
        except TypeError as error:
            raise StartIntentError(_INVALID) from error
        if (
            raw != asdict(entry)
            or not valid_identifier(entry.run_id)
            or not valid_identifier(entry.assignment_id)
            or not isinstance(entry.checksum, str)
            or not _DIGEST.fullmatch(entry.checksum)
            or entry.phase not in ("preparing", "pending")
        ):
            raise StartIntentError(_INVALID)
        return entry


def _unique(entries: tuple[Witness, ...]) -> None:
    if len({item.run_id for item in entries}) != len(entries) or len(
        {item.assignment_id for item in entries}
    ) != len(entries):
        raise StartIntentError(_INVALID)


@dataclass(frozen=True)
class Revision:
    """A checksummed snapshot without completed history."""

    generation: str
    previous: str
    entries: tuple[Witness, ...]
    checksum: str

    @classmethod
    def decode(cls, raw: dict[str, Any], project_id: str) -> Revision:
        """Check the envelope, project binding and uniqueness of both keys."""
        if raw.get("project_id", project_id) != project_id:
            raise StartIntentError("work_start_index_project_mismatch")
        version = raw.get("schema_version", _VERSION)
        if (
            raw.get("kind", _KIND) != _KIND
            or type(version) is not int
            or version != _VERSION
        ):
            # A surviving sibling cannot authorize a format downgrade.
            raise StartIntentError("work_start_index_incompatible")
        try:
            checksum = raw.pop("checksum")
            if (
                set(raw)
                != {
                    "schema_version",
                    "kind",
                    "project_id",
                    "generation",
                    "previous",
                    "entries",
                }
                or not re.fullmatch(r"[a-f0-9]{32}", raw["generation"])
                or (raw["previous"] != "" and not _DIGEST.fullmatch(raw["previous"]))
                or not isinstance(raw["entries"], list)
                or fingerprint(raw) != checksum
            ):
                raise StartIntentError(_INVALID)
        except (KeyError, TypeError, ValueError) as error:
            raise StartIntentError(_INVALID) from error
        entries = tuple(Witness.decode(item) for item in raw["entries"])
        _unique(entries)
        return cls(raw["generation"], raw["previous"], entries, checksum)


def _read(path: Path, project_id: str, audit: bool) -> Revision | None:
    if not present(path):
        return None
    try:
        raw = read_record(path)
    except StartIntentError as error:
        if isinstance(error.__cause__, OSError):
            raise
        if audit:
            return None
        raise StartIntentError(_INVALID) from error
    try:
        return Revision.decode(raw, project_id)
    except StartIntentError as error:
        if audit and error.code == _INVALID:
            return None
        raise


@dataclass(frozen=True)
class Copies:
    """Validated witnesses from both files, including interrupted replacements."""

    directory: Path
    project_id: str
    head: Revision | None = None
    synchronized: bool = False
    entries: tuple[Witness, ...] = ()

    @classmethod
    def read(cls, flow: Path, project_id: str, *, audit: bool = False) -> Copies:
        """Require two equal or adjacent revisions outside explicit recovery."""
        directory = flow / "runs" / DIRECTORY
        if not present(directory.parent, directory=True) or not present(
            directory, directory=True
        ):
            return cls(directory, project_id)
        first, second = (
            _read(directory / name, project_id, audit) for name in FILENAMES
        )
        head = first or second
        if head is None:
            raise StartIntentError(_INVALID)
        if first == second:
            return cls(directory, project_id, head, True, head.entries)
        if first and second:
            if first.generation != second.generation:
                raise StartIntentError(_INVALID)
            if not audit and first.previous != second.checksum:
                raise StartIntentError(_INVALID)
        elif not audit:
            raise StartIntentError(_INVALID)

        # The first replacement may have just retired an entry. Verify both
        # sides against the primary documents before forgetting any evidence.
        merged: dict[str, Witness] = {}
        for revision in (first, second):
            if revision:
                for item in revision.entries:
                    before = merged.get(item.run_id)
                    if before and (before.assignment_id, before.checksum) != (
                        item.assignment_id,
                        item.checksum,
                    ):
                        raise StartIntentError(_INVALID)
                    if not before or item.phase == "pending":
                        merged[item.run_id] = item
        entries = tuple(merged.values())
        _unique(entries)
        return cls(directory, project_id, head, False, entries)

    def matches(self, entries: tuple[Witness, ...]) -> bool:
        """Check if both copies already describe precisely these pending pairs."""
        return self.synchronized and set(entries) == set(self.entries)

    def replace(self, entries: tuple[Witness, ...]) -> Copies:
        """Publish both siblings in order while the project start key is held."""
        _unique(entries)
        if self.matches(entries):
            return self
        raw: dict[str, Any] = {
            "kind": _KIND,
            "schema_version": _VERSION,
            "project_id": self.project_id,
            "generation": self.head.generation if self.head else uuid4().hex,
            "previous": self.head.checksum if self.head else "",
            "entries": [asdict(item) for item in entries],
        }
        raw["checksum"] = fingerprint(raw)
        data = (json.dumps(raw, ensure_ascii=False, sort_keys=True) + "\n").encode()
        if len(data) > MAX_START_BYTES:
            raise StartIntentError("work_start_index_too_large")
        self.directory.mkdir(parents=True, exist_ok=True)
        for name in FILENAMES:
            path = self.directory / name
            with atomic_staging(path) as temporary:
                temporary.write_bytes(data)
                temporary.replace(path)
        head = Revision.decode(raw, self.project_id)
        return Copies(self.directory, self.project_id, head, True, entries)
