"""Operation-local write-scope comparisons with the existing conflict contract."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .context_documents import ContextContractInputs
from .reservation_paths import native_pattern_matches, path_key


@dataclass
class ScopeConflictService:
    """Compare declared paths without reading repository contents."""

    project_root: Path
    inputs: ContextContractInputs = field(default_factory=ContextContractInputs)
    project_reservations: bool = field(default=False, kw_only=True)
    _keys: dict[str, str] = field(default_factory=dict, init=False)
    _pairs: dict[tuple[str, str], tuple[bool, str]] = field(
        default_factory=dict, init=False
    )

    def _key(self, value: str) -> str:
        if value not in self._keys:
            # Path folds historical "." segments and preserves native volume roots.
            if self.project_reservations:
                self._keys[value] = path_key(Path(value).as_posix())
            else:
                self._keys[value] = self.inputs.assignment_path_key(value)
        return self._keys[value]

    def overlap(self, left: str, right: str) -> tuple[bool, str]:
        left_key, right_key = self._key(left), self._key(right)
        pair = (left_key, right_key)
        if pair not in self._pairs:
            self._pairs[pair] = self._overlap(left_key, right_key)
        return self._pairs[pair]

    def _overlap(self, left: str, right: str) -> tuple[bool, str]:
        matches = (
            native_pattern_matches if self.project_reservations else fnmatch.fnmatch
        )
        left_glob = any(char in left for char in "*?[")
        right_glob = any(char in right for char in "*?[")
        if (
            self.project_reservations
            and Path(left).is_absolute() != Path(right).is_absolute()
        ):
            outside_left = Path(left).is_absolute()
            outside, inside = (left, right) if outside_left else (right, left)
            outside_glob = left_glob if outside_left else right_glob
            inside_name = path_key((self.project_root / inside).as_posix())
            if left_glob and right_glob:
                # The project directory is literal even if its own name contains brackets.
                inside_prefix = (
                    path_key(self.project_root.as_posix()).rstrip("/")
                    + "/"
                    + re.split(r"[*?\[]", inside, maxsplit=1)[0]
                )
                outside_prefix = re.split(r"[*?\[]", outside, maxsplit=1)[0]
                possible = inside_prefix.startswith(
                    outside_prefix
                ) or outside_prefix.startswith(inside_prefix)
                return possible, "possible_glob_overlap" if possible else ""
            if left_glob or right_glob:
                reason = "glob_matches_file" if left_glob else "file_matches_glob"
                return outside_glob and matches(inside_name, outside), reason
            return False, "same_file"
        if not left_glob and not right_glob:
            return left == right, "same_file"
        if left_glob and not right_glob:
            return matches(right, left), "glob_matches_file"
        if right_glob and not left_glob:
            return matches(left, right), "file_matches_glob"
        if left == right:
            return True, "same_glob"
        left_prefix = re.split(r"[*?\[]", left, maxsplit=1)[0]
        right_prefix = re.split(r"[*?\[]", right, maxsplit=1)[0]
        comparable = left_prefix.startswith(right_prefix) or right_prefix.startswith(
            left_prefix
        )
        # Every fnmatch match starts with its literal prefix, even when a later
        # bracket expression is malformed. Incomparable nonempty prefixes
        # cannot share a file or satisfy the conservative prefix fallback.
        if left_prefix and right_prefix and not comparable:
            return False, ""
        # An existing-file witness cannot change the conservative decision
        # below. Scope validation also protects files that do not yet exist.
        if left_prefix and right_prefix and comparable:
            return True, "possible_glob_overlap"
        # Empty prefixes carry no evidence of independence. A common future
        # path may match both masks even when the inventory is empty. Literal
        # tails can still prove disjointness; split on both bracket delimiters
        # so characters inside a class are never mistaken for a literal tail.
        left_suffix = re.split(r"[*?\[\]]", left)[-1]
        right_suffix = re.split(r"[*?\[\]]", right)[-1]
        if not (
            left_suffix.endswith(right_suffix) or right_suffix.endswith(left_suffix)
        ):
            return False, ""
        return True, "possible_glob_overlap"

    def conflicts(
        self,
        current_id: str,
        current_scope: Sequence[str],
        other_id: str,
        other_scope: Sequence[str],
        *,
        reason_prefix: str = "",
    ) -> list[dict[str, str]]:
        conflicts: list[dict[str, str]] = []
        for current_item in current_scope:
            for other_item in other_scope:
                overlaps, reason = self.overlap(current_item, other_item)
                if overlaps:
                    conflicts.append(
                        {
                            "current_assignment": current_id,
                            "current_scope": current_item,
                            "other_assignment": other_id,
                            "other_scope": other_item,
                            "reason": reason_prefix + reason,
                        }
                    )
        return conflicts
