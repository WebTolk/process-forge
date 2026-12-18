#!/usr/bin/env python3
"""Read model capabilities from the configured Google Antigravity CLI (`agy`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_EFFORTS = ["none", "low", "medium", "high", "xhigh", "max"]
DEFAULT_TIMEOUT_SECONDS = 10.0


def resolve_agy_executable(
    environment: Mapping[str, str], cwd: Path | None = None
) -> str | None:
    """Resolve the Antigravity CLI executable from configuration or PATH."""
    explicit = environment.get("PF_AGY_EXECUTABLE") or environment.get("AGY_EXECUTABLE")
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return str(candidate)
        found_explicit = shutil.which(explicit, path=environment.get("PATH"))
        return found_explicit or explicit

    search_path = environment.get("PATH", os.defpath)
    if cwd is not None and search_path:
        entries: list[str] = []
        for folder in search_path.split(os.pathsep):
            if not folder:
                continue
            p = Path(folder)
            entries.append(str(p if p.is_absolute() else (cwd / p)))
        search_path = os.pathsep.join(entries)

    for name in ("agy", "agy.cmd", "antigravity", "antigravity.cmd"):
        found = shutil.which(name, path=search_path)
        if found:
            return found
    return None


def parse_agy_models_output(stdout_text: str) -> list[dict[str, Any]]:
    """Parse tab-separated model lines emitted by `agy models`."""
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in stdout_text.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        model_id, display_name = line.split("\t", 1)
        model_id = model_id.strip()
        display_name = display_name.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append(
            {
                "id": model_id,
                "model": model_id,
                "display_name": display_name or model_id,
                "reasoning_efforts": list(DEFAULT_EFFORTS),
            }
        )
    return models


def read_agy_catalog(
    cwd: Path,
    environment: Mapping[str, str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    executable: str | None = None,
) -> dict[str, Any]:
    """Read the installed Antigravity model catalog via `agy models`."""
    resolved = executable or resolve_agy_executable(environment, cwd)
    if not resolved:
        return {"status": "unknown", "reason": "agy_executable_unavailable"}
    try:
        completed = subprocess.run(  # nosec B603
            [resolved, "models"],
            cwd=str(cwd),
            env=dict(environment),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "unknown", "reason": "agy_catalog_timeout"}
    except OSError:
        return {"status": "unknown", "reason": "agy_catalog_unavailable"}

    if completed.returncode != 0:
        return {"status": "unknown", "reason": "agy_catalog_request_failed"}

    models = parse_agy_models_output(completed.stdout.decode("utf-8", errors="replace"))
    if not models:
        return {"status": "unknown", "reason": "agy_catalog_empty"}
    return {
        "status": "ready",
        "models": models,
        "configured_defaults": {
            "status": "unknown",
            "reason": "agy_defaults_not_exposed",
        },
    }


def main() -> int:
    """Print the detected Antigravity model catalog as JSON."""
    payload = read_agy_catalog(Path.cwd(), os.environ)
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
