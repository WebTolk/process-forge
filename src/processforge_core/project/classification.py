"""Match project hints to the rules declared by classifiers."""

from __future__ import annotations

import re
from typing import Any

from processforge_core.common.paths import path_matches_pattern


class ProjectClassifierRulePolicy:
    """Match classifier rules against the available project paths."""

    def matches(self, rule: dict[str, Any], available_paths: set[str]) -> bool:
        """Check whether a classifier rule matches the project facts."""
        when = rule.get("when")
        if not isinstance(when, dict):
            return False
        all_conditions = when.get("all")
        any_conditions = when.get("any")
        if isinstance(all_conditions, list):
            return bool(all_conditions) and all(
                isinstance(item, dict)
                and self._condition_matches(item, available_paths)
                for item in all_conditions
            )
        if isinstance(any_conditions, list):
            return any(
                isinstance(item, dict)
                and self._condition_matches(item, available_paths)
                for item in any_conditions
            )
        return False

    def _condition_matches(
        self, condition: dict[str, Any], available_paths: set[str]
    ) -> bool:
        exists = condition.get("exists")
        if not isinstance(exists, str) or not exists.strip():
            return False
        pattern = exists.strip().replace("\\", "/")
        return any(path_matches_pattern(path, pattern) for path in available_paths)


def normalize_hint(value: str) -> str:
    """Normalize a classifier hint for comparison."""
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def hint_matches(candidate: str, hints: list[str]) -> bool:
    """Check whether normalized detection hints match the project."""
    candidate_variants = {
        candidate,
        normalize_hint(candidate),
        normalize_hint(candidate).replace(" ", "-"),
    }
    for hint in hints:
        hint_variants = {
            hint,
            normalize_hint(hint),
            normalize_hint(hint).replace(" ", "-"),
        }
        if candidate_variants.intersection(hint_variants):
            return True
    return False
