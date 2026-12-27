"""Check host evidence and isolated file inputs for offline imports."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import yaml

from .contracts import JsonObject, MaintenanceError, MigrationSafety
from .journal_scan import _check_links, _stat_signature


def proven_safety(proof: MigrationSafety) -> bool:
    """Check that the host supplied a generation and positive evidence."""
    return (
        proof.state == "proven"
        and isinstance(proof.generation, str)
        and bool(proof.generation.strip())
        and type(proof.evidence) is tuple
        and bool(proof.evidence)
        and all(isinstance(item, str) and item.strip() for item in proof.evidence)
    )


def optional_stat(path: Path) -> os.stat_result | None:
    """Distinguish a missing entry from an unreadable one."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error


def isolated_file(path: Path) -> os.stat_result | None:
    """Check an optional file without following redirects or accepting aliases."""
    _check_links(path, "migration_source_symlink")
    info = optional_stat(path)
    if info is not None and (
        not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
    ):
        raise MaintenanceError("workplace_import_file_invalid")
    return info


def isolated_bytes(path: Path, limit: int) -> bytes | None:
    """Read one optional bounded file with a single identity check on each side."""
    before = isolated_file(path)
    if before is None:
        return None
    if before.st_size > limit:
        raise MaintenanceError("execution_source_too_large")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            opened.st_nlink != 1
            or _stat_signature(opened)[:4] != _stat_signature(before)[:4]
        ):
            raise MaintenanceError("migration_source_changed")
        raw = stream.read(limit + 1)
    after = isolated_file(path)
    if (
        after is None
        or _stat_signature(after) != _stat_signature(before)
        or len(raw) != before.st_size
    ):
        raise MaintenanceError("migration_source_changed")
    return raw


def independent_roots(*roots: Path) -> None:
    """Reject ambiguous, linked, nested or aliased roots before opening inputs."""
    for directory in roots:
        if not directory.is_absolute() or ".." in directory.parts:
            raise MaintenanceError("workplace_import_path_invalid")
        _check_links(directory, "migration_source_symlink")
    try:
        if any(not directory.stat().st_ino for directory in roots):
            raise MaintenanceError("workplace_import_identity_unknown")
        overlap = any(
            left.samefile(parent)
            for i, left in enumerate(roots)
            for j, right in enumerate(roots)
            if i != j
            for parent in (right, *right.parents)
        )
    except OSError as error:
        raise MaintenanceError("migration_source_unavailable") from error
    if overlap:
        raise MaintenanceError("workplace_import_overlap")


def mapping(
    raw: bytes, *, number_text: dict[tuple[str, ...], str] | None = None
) -> JsonObject:
    """Reject ambiguous YAML and optionally retain plain numeric scalar spellings.

    A sequence index occupies one path component, as does each exact mapping
    key. Keep this side information separate from the checked, typed document.
    """
    loader = yaml.SafeLoader(raw.decode("utf-8-sig"))
    try:
        root = loader.get_single_node()
        if not isinstance(root, yaml.MappingNode):
            raise ValueError("expected a mapping")
        pending: list[tuple[yaml.Node, tuple[str, ...]]] = [(root, ())]
        seen: set[int] = set()
        while pending:
            node, path = pending.pop()
            if id(node) in seen:
                raise ValueError("unexpected alias")
            seen.add(id(node))
            if isinstance(node, yaml.MappingNode):
                names: set[str] = set()
                for key, value in node.value:
                    if (
                        key.tag != "tag:yaml.org,2002:str"
                        or key.value in names
                        or key.value == "<<"
                    ):
                        raise ValueError("ambiguous key")
                    names.add(key.value)
                    child = (*path, key.value) if number_text is not None else ()
                    pending.extend(((key, ()), (value, child)))
            elif isinstance(node, yaml.SequenceNode):
                for index, value in enumerate(node.value):
                    child = (*path, str(index)) if number_text is not None else ()
                    pending.append((value, child))
            elif (
                number_text is not None
                and isinstance(node, yaml.ScalarNode)
                and node.style is None
                and node.tag in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
            ):
                number_text[path] = node.value
        data = loader.construct_document(root)
        if not isinstance(data, dict):
            raise ValueError("expected a dictionary")
        return data
    finally:
        loader.dispose()
