"""Explicit provider/session binding at the accounting ingress boundary."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from processforge_core.accounting.model import Attribution, identifier, utc
from processforge_core.common.privacy import contains_secret_value

INTERACTIVE = "codex-interactive-v1"
INTERACTIVE_PREFIX = "codex-interactive:"
PROFILES = {
    INTERACTIVE: "codex",
    "codex-exec-v1": "codex",
    "kimi-code-2.3.0-v1": "kimi",
    "kimi-cli-legacy-unsupported": "kimi",
}


_LABEL = re.compile(r"[\w.:-]{1,256}")
_PRIVATE_LABEL = re.compile(
    r"(?i)(?:api[_-]?key|secret|password|credential|authorization|bearer|"
    r"private[_-]?key|(?:^|[.:-])(?:sk-|gh[pousr]_|github_pat_|token[:_-]))"
)


def public_label(value: Any) -> str | None:
    """Restrict provider metadata to identifiers safe for the usage view."""
    if (
        isinstance(value, str)
        and _LABEL.fullmatch(value)
        and not _PRIVATE_LABEL.search(value)
        and not contains_secret_value(value)
    ):
        return value
    return None


def interactive_source(session_id: str) -> str:
    """Bind the primary thread independently of the filename or import label."""
    return INTERACTIVE_PREFIX + session_id


def counter(data: dict[str, Any], name: str) -> int | None:
    """Read an optional nonnegative provider counter without coercion."""
    value = data.get(name)
    if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
        raise ValueError("invalid_usage_counter")
    return value


def timestamp(value: object) -> datetime:
    """Parse an explicit aware UTC timestamp without interpreting local time."""
    if not isinstance(value, str):
        raise ValueError("source_timestamp_string_required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    utc(parsed, "source timestamp")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True, kw_only=True)
class CollectionBinding:
    """Operator/managed-driver assertion for one stable primary source stream.

    A binding authorizes no project queries. Source ids identify an append-only
    stream, not its filename or payload hash. Kimi imports must first project
    qualified primary wire occurrences into the documented import envelope.
    """

    origin_id: str
    source_id: str
    profile: str
    attribution: Attribution
    observed_at: datetime

    def __post_init__(self) -> None:
        """Validate explicit attribution and its required source profile."""
        identifier(self.origin_id, "origin_id")
        identifier(self.source_id, "source_id")
        if self.profile not in PROFILES:
            raise ValueError("unsupported_source_profile")
        if self.attribution.project_id is None or not self.attribution.session_id:
            raise ValueError("explicit_project_and_session_binding_required")
        if self.attribution.provider != PROFILES[self.profile]:
            raise ValueError("provider_profile_mismatch")
        work = (
            self.attribution.run_id,
            self.attribution.assignment_id,
            self.attribution.attempt,
        )
        if any(value is not None for value in work) and not all(
            value is not None for value in work
        ):
            raise ValueError("incomplete_work_binding")
        if self.profile == INTERACTIVE:
            session = self.attribution.session_id
            if (
                not public_label(session)
                or self.source_id != interactive_source(session)
                or session.startswith(("pf-worker-", "pf-worker:"))
                or any(value is not None for value in work)
            ):
                raise ValueError("interactive_source_mismatch")
        utc(self.observed_at, "observed_at")

    def fingerprint(self) -> str:
        """Preserve the version-one cursor identity shared by import and history."""
        data = {
            "profile": self.profile,
            "attribution": vars(self.attribution),
            "observed_at": self.observed_at.isoformat(),
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, project_id: str) -> CollectionBinding:
        """Validate a bounded explicit import manifest against the selected project."""
        if data.get("schema_version") != 1 or data.get("primary_records") is not True:
            raise ValueError("qualified_primary_binding_required")
        attr = data.get("attribution")
        if not isinstance(attr, dict) or attr.get("project_id") != project_id:
            raise ValueError("project_binding_mismatch")
        return cls(
            origin_id=data["origin_id"],
            source_id=data["source_id"],
            profile=data["profile"],
            attribution=Attribution(**attr),
            observed_at=timestamp(data["observed_at"]),
        )
