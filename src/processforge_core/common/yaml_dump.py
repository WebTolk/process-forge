"""Existing standalone YAML scalar formatting and recursive serialization."""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any


@cache
def _implicit_patterns() -> dict[str, tuple[re.Pattern[str], ...]]:
    """Reuse PyYAML's compiled scalar rules without loading any values."""
    try:
        from yaml import SafeLoader
    except ModuleNotFoundError as exc:
        if exc.name != "yaml":
            raise
        return {}
    return {
        first: tuple(pattern for _, pattern in rules)
        for first, rules in SafeLoader.yaml_implicit_resolvers.items()
        if first is not None
    }


def _has_implicit_type(text: str, *, mapping_key: bool = False) -> bool:
    patterns = _implicit_patterns()
    if not patterns:
        # The standalone reader keeps keys verbatim and coerces decimal values.
        return not mapping_key and text.removeprefix("-").isdecimal()
    for pattern in patterns.get(text[:1], ()):
        if pattern.match(text):
            return True
    return False


def _single_quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def format_scalar(value: Any) -> str:
    """Render a standalone YAML scalar, quoting special text as needed."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "":
        return '""'
    if any(
        ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F or char in "\u2028\u2029"
        for char in text
    ):
        # JSON escapes preserve ASCII controls, quotes and backslashes in YAML.
        # Keep non-BMP characters intact; YAML does not combine surrogate pairs.
        quoted = json.dumps(text, ensure_ascii=False)
        return "".join(
            f"\\u{ord(char):04x}"
            if 0x7F <= ord(char) <= 0x9F or char in "\u2028\u2029"
            else char
            for char in quoted
        )
    yaml_literals = {"*", "null", "true", "false", "yes", "no", "on", "off", "~"}
    special_start = ("-", "?", "&", "*", "!", "%", "@", "`", ">", "|", "'", '"', ",")
    if (
        text.lower() in yaml_literals
        or text == "..."
        or text.startswith(special_start)
        or any(char in text for char in [":", "#", "{", "}", "[", "]", "\\"])
        or text.strip() != text
        or (isinstance(value, str) and _has_implicit_type(text))
    ):
        return _single_quoted(text)
    return text


def dump_yaml(data: Any, indent: int = 0) -> str:
    """Render nested mappings and sequences starting at the requested indentation."""
    lines: list[str] = []
    prefix = " " * indent
    if isinstance(data, dict):
        if not data:
            lines.append(f"{prefix}{{}}")
        for key, value in data.items():
            if isinstance(key, str) and _has_implicit_type(key, mapping_key=True):
                key = _single_quoted(key)
            if isinstance(value, (dict, list)):
                lines.append(f"{prefix}{key}:")
                lines.append(dump_yaml(value, indent + 2))
            else:
                lines.append(f"{prefix}{key}: {format_scalar(value)}")
    elif isinstance(data, list):
        if not data:
            lines.append(f"{prefix}[]")
        for item in data:
            if isinstance(item, dict):
                lines.append(f"{prefix}-")
                lines.append(dump_yaml(item, indent + 2))
            elif isinstance(item, list):
                lines.append(f"{prefix}-")
                lines.append(dump_yaml(item, indent + 2))
            else:
                lines.append(f"{prefix}- {format_scalar(item)}")
    else:
        lines.append(f"{prefix}{format_scalar(data)}")
    return "\n".join(lines)
