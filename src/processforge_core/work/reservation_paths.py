"""Project-local coordination paths. Capsule grants use their own portable contract."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any

from .context_documents import ContextContractInputs
from .permissions import ARTIFACT_ROOT


def path_key(path: str) -> str:
    return path.lower() if os.name == "nt" else path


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
    tokens = re.findall(r"\[(?:!?(?:\])?[^\]]+)\]|\*+|.", pattern, re.DOTALL)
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
    scope = inputs.assignment_write_scope(metadata)
    paths = list(
        dict.fromkeys(
            p for value in scope for p in _implicit_paths(inputs, metadata, value)
        )
    )
    seen = {path_key(p) for p in paths}
    return [
        *paths,
        *(p for p in explicit_paths(project, metadata) if path_key(p) not in seen),
    ]
