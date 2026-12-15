"""Live reads of existing update candidate documents."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..common import clock as _canonical_clock
from ..common.checks import Check
from .documents import UpdateDocumentReader


class UpdateCandidateCacheError(ValueError):
    """The retained candidate cache cannot be merged safely."""


class UpdateCandidateReader:
    """Load update candidates from the selected Workplace."""

    def __init__(self, distribution_root: Path) -> None:
        """Bind candidate reads to the update document reader."""
        self.documents = UpdateDocumentReader(distribution_root)

    def read(self, workplace_root: Path) -> dict[str, Any]:
        """Read retained candidates from the selected workplace."""
        path = self.documents.candidates_path(workplace_root)
        if not path.is_file():
            return {
                "schema_version": 1,
                "generated_at": _canonical_clock.now_utc(),
                "channel": "stable",
                "candidates": [],
                "conflicts": [],
            }
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {
                "schema_version": 1,
                "generated_at": _canonical_clock.now_utc(),
                "channel": "stable",
                "candidates": [],
                "conflicts": [],
            }
        return (
            data
            if isinstance(data, dict)
            else {
                "schema_version": 1,
                "generated_at": _canonical_clock.now_utc(),
                "channel": "stable",
                "candidates": [],
                "conflicts": [],
            }
        )

    def merge_site(
        self, workplace_root: Path, site: dict[str, Any], refresh: dict[str, Any]
    ) -> dict[str, Any]:
        """Build a replacement cache for one site under the refresh writer lock."""
        path = self.documents.candidates_path(workplace_root)
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return refresh
        except (ValueError, RecursionError) as error:
            raise UpdateCandidateCacheError("candidate cache is invalid") from error
        checks: list[Check] = []
        self.documents.schema_checks.append(
            checks, previous, "update-candidates.schema.json", "candidate cache"
        )
        if (
            any(item.level == "FAIL" for item in checks)
            or previous["schema_version"] != 1
        ):
            raise UpdateCandidateCacheError("candidate cache is invalid")

        subject = site["subject"]
        site_id = site["site_id"]
        source_id = site["source"]["id"]
        retained = [
            item
            for item in previous["candidates"]
            if not (
                item["subject"]["type"] == subject["type"]
                and item["subject"]["id"] == subject["id"]
                and item["source_id"] == source_id
                and item.get("site_id") in (site_id, None)
            )
        ]
        refreshed_ids = {item["id"] for item in refresh["candidates"]}
        if any(item.get("id") in refreshed_ids for item in retained):
            raise UpdateCandidateCacheError(
                "candidate cache has a conflicting candidate ID"
            )
        return {
            **previous,
            "generated_at": refresh["generated_at"],
            "candidates": retained + refresh["candidates"],
            "conflicts": [
                item for item in previous["conflicts"] if item.get("site_id") != site_id
            ]
            + refresh["conflicts"],
        }

    def find(self, workplace_root: Path, candidate_id: str) -> dict[str, Any] | None:
        """Find a candidate in the current workplace update records."""
        data = self.read(workplace_root)
        for item in (
            data.get("candidates", [])
            if isinstance(data.get("candidates"), list)
            else []
        ):
            if isinstance(item, dict) and item.get("id") == candidate_id:
                return item
        return None
