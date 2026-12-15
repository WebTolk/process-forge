"""Live YAML reads with bounded safe parsing reuse and legacy error semantics."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..common.request_scope import safe_load, safe_load_fields
from ..common.yaml_io import yaml_error


@dataclass(frozen=True)
class YamlDocumentReader:
    """Load YAML through the configured parser and fallback."""

    fallback: Callable[[str], dict[str, Any]]

    def load(self, path: Path) -> dict[str, Any]:
        """Read a full YAML document and report decoder errors."""
        return self._load(path, None)

    def load_fields(self, path: Path, fields: tuple[str, ...]) -> dict[str, Any]:
        """Read only the requested fields from a YAML document."""
        return self._load(path, fields)

    def _load(self, path: Path, fields: tuple[str, ...] | None) -> dict[str, Any]:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8", errors="replace")
        return self.load_text(text, fields)

    def load_bytes(self, content: bytes) -> dict[str, Any]:
        """Parse captured bytes with the same decoding as the file reader."""
        text = content.decode("utf-8", errors="replace")
        # Match the universal newline handling of Path.read_text.
        return self.load_text(text.replace("\r\n", "\n").replace("\r", "\n"))

    def load_text(
        self, text: str, fields: tuple[str, ...] | None = None
    ) -> dict[str, Any]:
        """Parse YAML text using the configured parser policy."""
        try:
            data = safe_load(text) if fields is None else safe_load_fields(text, fields)
            return data if isinstance(data, dict) else {}
        except ModuleNotFoundError:
            data = self.fallback(text)
            return (
                data
                if fields is None
                else {key: data[key] for key in fields if key in data}
            )
        except Exception as exc:
            return {"__yaml_error__": f"{exc.__class__.__name__}: {exc}"}

    def read(self, path: Path) -> dict[str, Any]:
        """Read and validate a YAML document at its supplied path."""
        data = self.load(path)
        error = data.get("__yaml_error__")
        if isinstance(error, str) and error:
            raise SystemExit(f"FAIL: {path} is invalid YAML: {error}")
        return data

    def policy(
        self, name: str, root: Path | None = None, *, distribution_root: Path
    ) -> dict[str, Any]:
        """Resolve the YAML parsing policy for the selected distribution."""
        path = (root or distribution_root) / "policies" / name
        if not path.is_file():
            return {}
        data = self.load(path)
        return data if isinstance(data, dict) and not yaml_error(data) else {}
