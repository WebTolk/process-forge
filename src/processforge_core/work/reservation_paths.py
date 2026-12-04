"""Project-local coordination paths. Capsule grants use their own portable contract."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import Any

from .context_documents import ContextContractInputs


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


def check_new_reservations(project: Path, metadata: dict[str, Any]) -> None:
    # Validate raw inputs before the portable scope normalizer strips a leading "./".
    for raw in ContextContractInputs().assignment_write_values(metadata):
        if isinstance(raw, str):
            reservation_path(project, raw.replace("\\", "/"))


def declared_paths(project: Path, metadata: dict[str, Any]) -> list[str]:
    # Preserve historical spellings and their foreign keys for audit and replay.
    paths = ContextContractInputs().assignment_write_scope(metadata)
    seen = {path_key(p) for p in paths}
    return [
        *paths,
        *(p for p in explicit_paths(project, metadata) if path_key(p) not in seen),
    ]
