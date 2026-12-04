"""Project-local coordination paths. Capsule grants use their own portable contract."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any

from .context_documents import ContextContractInputs
from .permissions import ARTIFACT_ROOT


def _glob_tokens(pattern: str) -> list[str]:
    """Split shell patterns using the same bracket rules as fnmatch."""
    tokens: list[str] = []
    index = 0
    while index < len(pattern):
        end = index + 1
        if pattern[index] == "[":
            start = end + int(pattern[end : end + 1] == "!")
            start += int(pattern[start : start + 1] == "]")
            closing = pattern.find("]", start)
            if closing >= 0:
                end = closing + 1
        if pattern[index] != "*" or not tokens or tokens[-1] != "*":
            tokens.append(pattern[index:end])
        index = end
    return tokens


def _character_key(char: str) -> str:
    # Shell '?' and bracket classes consume one Unicode character. Full lowercase
    # mappings can expand a single character (e.g. U+0130), or depend on its neighbours.
    lower = char.lower()
    return lower if len(lower) == 1 else char


def path_key(path: str) -> str:
    if os.name != "nt":
        return path
    if "[" not in path:
        return path.lower() if path.isascii() else "".join(map(_character_key, path))
    return "".join(t if len(t) > 1 else _character_key(t) for t in _glob_tokens(path))


def _native_token_matches(token: str, char: str) -> bool:
    if len(token) == 1:
        return token == "?" or token == char
    if not (char.isascii() and token.isascii()):
        # Unicode case aliases vary by volume. Keep the reservation conservative.
        return True
    return any(fnmatch.fnmatchcase(c, token) for c in (char.lower(), char.upper()))


def native_pattern_matches(name: str, pattern: str) -> bool:
    # The caller already supplied native keys. fnmatch() would fold the whole
    # string again on Windows and change the number of characters seen by '?'.
    if os.name != "nt" or "[" not in pattern:
        return fnmatch.fnmatchcase(name, pattern)
    # A portable capsule may authorize either spelling of one device file.
    # Folding the pattern itself changes negated classes and character ranges.
    positions = {0}
    for token in _glob_tokens(pattern):
        if not positions:
            return False
        if token == "*":
            positions = set(range(min(positions), len(name) + 1))
            continue
        positions = {
            i + 1
            for i in positions
            if i < len(name) and _native_token_matches(token, name[i])
        }
    return len(name) in positions


def reservation_path(project: Path, raw: str) -> str:
    from .context import ContextContractError

    value = raw.replace("\\", "/") if os.name == "nt" else raw
    parts = value.split("/")
    if os.name != "nt" and value.startswith("/"):
        value = "/" + value.lstrip("/")
    native = Path(value)
    windows = PureWindowsPath(value)
    if (
        not value.strip()
        or len(value) > 1024
        or "\x00" in value
        or "." in parts
        or ".." in parts
        or value.startswith(("//?/", "//./"))
        or (bool(windows.drive) and not native.is_absolute())
        or (native.anchor and not native.is_absolute())
        or (os.name == "nt" and ":" in value[len(windows.drive) :])
        or (os.name == "nt" and any(p.endswith((" ", ".")) for p in parts))
    ):
        raise ContextContractError("reservation_path_invalid")
    if native.is_absolute() and native.is_relative_to(project):
        native = native.relative_to(project)
    if native == Path(".") or native == Path(native.anchor):
        raise ContextContractError("reservation_path_invalid")
    return native.as_posix()


def explicit_paths(project: Path, metadata: dict[str, Any]) -> list[str]:
    from .context import ContextContractError

    items = metadata.get("reservation_paths", [])
    if (
        not isinstance(items, list)
        or len(items) > 256
        or any(not isinstance(p, str) for p in items)
    ):
        raise ContextContractError("reservation_path_invalid")
    return sorted({path_key(reservation_path(project, p)) for p in items})


def _artifact_paths(pattern: str) -> list[str]:
    """Restrict a shell pattern to the artifact tree without walking the filesystem."""
    if pattern.startswith(ARTIFACT_ROOT):
        return [pattern]
    prefix = re.split(r"[*?\[]", pattern, maxsplit=1)[0]
    if not ARTIFACT_ROOT.startswith(prefix):
        return []
    # Consume the fixed prefix with fnmatch tokens. A star can consume a
    # character or leave it to the next token, including across path separators.
    tokens = _glob_tokens(pattern)
    positions = {0}
    for char in ARTIFACT_ROOT:
        following = set()
        for index in sorted(positions):
            while index < len(tokens) and tokens[index].startswith("*"):
                following.add(index)
                index += 1
            if index < len(tokens) and fnmatch.fnmatchcase(char, tokens[index]):
                following.add(index + 1)
        positions = following
    return [
        ARTIFACT_ROOT + "".join(tokens[i:])
        for i in sorted(positions)
        if i < len(tokens)
    ]


def _implicit_paths(
    inputs: ContextContractInputs, metadata: dict[str, Any], value: str
) -> list[str]:
    normalized = inputs.normalize_assignment_path(value)
    if not normalized:
        return []
    # Standalone assignments predate capsule modes and explicitly declare their write scope.
    if (
        "execution_mode" not in metadata
        and "allowed_actions" not in metadata
        and not metadata.get("start_storage")
    ):
        return [normalized]
    actions = inputs.write_actions(metadata)
    if "write_product" in actions:
        return [normalized]
    return _artifact_paths(normalized) if "write_artifact" in actions else []


def check_new_reservations(project: Path, metadata: dict[str, Any]) -> None:
    # Validate raw inputs before the portable scope normalizer strips a leading "./".
    inputs = ContextContractInputs()
    for raw in inputs.assignment_write_values(metadata):
        if isinstance(raw, str) and _implicit_paths(inputs, metadata, raw):
            reservation_path(project, raw.replace("\\", "/"))


def declared_paths(project: Path, metadata: dict[str, Any]) -> list[str]:
    # Preserve historical spellings and their foreign keys for audit and replay.
    inputs = ContextContractInputs()
    paths: dict[str, str] = {}
    for value in inputs.assignment_write_values(metadata):
        for path in _implicit_paths(inputs, metadata, value):
            paths.setdefault(path_key(path), path)
    for path in explicit_paths(project, metadata):
        paths.setdefault(path_key(path), path)
    return list(paths.values())
