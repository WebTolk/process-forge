#!/usr/bin/env python3
"""Smoke test for explicit installed PF versus runtime instance status fields."""

from __future__ import annotations

import json
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PF = ROOT / "tools" / "processforge.py"
sys.path.insert(0, str(ROOT / "src"))

from processforge_core.common.properties import CoreProperties  # noqa: E402


def main() -> int:
    """Verify offline Runtime status reports its actual source version."""
    with tempfile.TemporaryDirectory(prefix="pf-runtime-truth-") as raw:
        workplace = Path(raw) / "workplace"
        # Initialize the disposable Workplace through the checked source CLI.
        subprocess.run(  # nosec B603
            [
                sys.executable,
                str(PF),
                "workplace-init",
                "--workplace",
                str(workplace),
                "--apply",
            ],
            cwd=ROOT,
            check=True,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=120,
        )
        # Read status through the same fixture CLI.
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                str(PF),
                "runtime",
                "status",
                "--workplace",
                str(workplace),
                "--json",
            ],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        installed = CoreProperties.from_distribution(ROOT).installed()
        if payload.get("installed_pf", {}).get("version") != installed.version:
            raise AssertionError(payload)
        if payload.get("runtime", {}).get("running") is not False:
            raise AssertionError(payload)
        if payload.get("last_runtime_instance", {}).get("status") not in {
            "not_available",
            "historical",
        }:
            raise AssertionError(payload)
    print("PASS: runtime status separates installed PF from runtime instance")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
