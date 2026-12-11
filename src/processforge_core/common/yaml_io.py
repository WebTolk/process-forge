"""Load and write YAML documents and report structured read failures."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .text import ensure_trailing_newline
from .yaml_dump import dump_yaml


def _parse_scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value in {"true", "True"}:
        return True
    if value in {"false", "False"}:
        return False
    if value in {"null", "Null", "NULL", "~"}:
        return None
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    if re.fullmatch(r"-?\d+", value):
        try:
            return int(value)
        except ValueError:
            return value
    return value


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if stripped.startswith("- "):
            continue
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1] if stack else root
        if value.strip() == "":
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_scalar(value)
    return root


def load_yaml_document(path: Path) -> dict[str, Any]:
    """Return a YAML mapping or record a parse error in the result."""
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        import yaml

        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except ModuleNotFoundError:
        return _parse_simple_yaml(text)
    except Exception as exc:
        return {"__yaml_error__": f"{exc.__class__.__name__}: {exc}"}


def yaml_error(data: Any) -> str | None:
    """Return the parse error recorded by the YAML loader, if present."""
    if isinstance(data, dict) and isinstance(data.get("__yaml_error__"), str):
        return str(data["__yaml_error__"])
    return None


def read_yaml_file(path: Path) -> dict[str, Any]:
    """Read a YAML mapping and exit with a diagnostic on a parse error."""
    data = load_yaml_document(path)
    error = yaml_error(data)
    if error:
        raise SystemExit(f"FAIL: {path} is invalid YAML: {error}")
    return data


def write_yaml_file(path: Path, data: dict[str, Any]) -> None:
    """Write a UTF-8 YAML mapping with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ensure_trailing_newline(dump_yaml(data)), encoding="utf-8")
