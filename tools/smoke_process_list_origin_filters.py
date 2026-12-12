#!/usr/bin/env python3
"""Smoke test process-list origin output and filters."""

from __future__ import annotations

import subprocess  # nosec B404
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Check source and user filters in the real process catalogue."""
    command = [
        sys.executable,
        str(ROOT / "bin" / "pf.py"),
        "process-list",
        "--project-root",
        str(ROOT),
        "--origin",
        "core",
    ]
    # Run the checked process catalogue command with fixed source and filters.
    result = subprocess.run(  # nosec B603
        command, cwd=ROOT, text=True, capture_output=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "origin" in result.stdout.splitlines()[0], result.stdout
    assert "task-batch-execution" in result.stdout, result.stdout
    assert "\tkernel\t" in result.stdout, result.stdout
    assert "\tcore\t" not in result.stdout, result.stdout
    # Query the same catalogue with the fixed user filter.
    user = subprocess.run(  # nosec B603
        command[:-1] + ["user", "--all"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert user.returncode == 0, user.stdout + user.stderr
    assert "No processes found." in user.stdout or "\tworkspace\t" in user.stdout
    print("PASS: process-list origin filters")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
