"""Format filesystem paths, match globs and check resolved containment."""

from __future__ import annotations

import fnmatch
from pathlib import Path


def rel(path: Path, root: Path) -> str:
    """Format the relative path when available and preserve other paths."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def path_matches_pattern(path: str, pattern: str) -> bool:
    """Match the slash-normalized path or its filename against a shell pattern."""
    normalized = path.replace("\\", "/")
    name = Path(normalized).name
    return fnmatch.fnmatch(normalized, pattern) or fnmatch.fnmatch(name, pattern)


def path_is_relative_to(path: Path, root: Path) -> bool:
    """Check containment after resolving both filesystem paths."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False
