"""Format human-readable identifiers and preserve opaque identity keys."""

from __future__ import annotations

import hashlib
import re


def safe_id(value: str, default: str = "project") -> str:
    """Normalize a name to lowercase letters, digits and hyphens."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned or default


def title_from_id(value: str) -> str:
    """Render a normalized identifier as a space-separated title."""
    return " ".join(part.capitalize() for part in safe_id(value, "item").split("-"))


def opaque_identity_digest(identity: str) -> str:
    """Return a filesystem-safe key without normalizing the opaque identity."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()
