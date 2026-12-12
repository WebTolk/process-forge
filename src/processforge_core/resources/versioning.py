"""Existing shared resource version algorithm."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ResourceVersionPolicy:
    """Existing numeric/lexical version rules, without state or I/O."""

    def key(self, value: str) -> tuple[int, tuple[int, ...] | str]:
        """Classify a version for numeric or lexical comparison."""
        text = value.strip()
        match = re.fullmatch(
            r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+][A-Za-z0-9.-]+)?", text
        )
        if not match:
            return (1, text)
        parts = tuple((int(part) for part in match.groups(default="0")))
        return (0, parts)

    def is_newer(
        self, available: str, installed: str | None
    ) -> tuple[bool, str | None]:
        """Compare two versions and report use of lexical ordering."""
        if not installed:
            return (True, None)
        available_key = self.key(available)
        installed_key = self.key(installed)
        if available_key[0] or installed_key[0]:
            return (
                str(available) > str(installed),
                "non-semver version compared lexically",
            )
        available_parts, installed_parts = available_key[1], installed_key[1]
        if not isinstance(available_parts, tuple) or not isinstance(
            installed_parts, tuple
        ):
            raise AssertionError("A numeric version key must have numeric parts")
        return (available_parts > installed_parts, None)
