"""Shared JSON document reads with native decoding and filesystem errors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def json_read(path: Path) -> dict[str, Any]:
    """Decode a UTF-8 document and return an empty mapping for a missing file."""
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def json_write(path: Path, data: dict[str, Any]) -> None:
    """Create missing parent directories and write an indented UTF-8 document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
