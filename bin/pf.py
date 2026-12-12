#!/usr/bin/env python3
"""Cross-platform ProcessForge launcher."""

from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
from pathlib import Path


def exec_args(args: list[str]) -> list[str]:
    """Quote each argument for the Windows spawn interface."""
    if os.name != "nt":
        return args
    return [subprocess.list2cmdline([arg]) for arg in args]


def exec_processforge(cli: Path, argv: list[str]) -> int:
    """Run the CLI with the interpreter that started this launcher."""
    executable = sys.executable
    if not Path(executable).is_absolute():
        raise OSError("The Python interpreter has no absolute executable path")
    args = exec_args([executable, str(cli), *argv])
    # These calls use the absolute path of the running Python interpreter.
    if os.name == "nt":
        return os.spawnv(os.P_WAIT, executable, args)  # nosec B606
    os.execv(executable, args)  # nosec B606
    return 2


def main(argv: list[str]) -> int:
    """Locate the distribution's CLI and forward the user's arguments."""
    root = Path(__file__).resolve().parents[1]
    cli = root / "tools" / "processforge.py"
    if not cli.is_file():
        print(f"FAIL: ProcessForge CLI not found: {cli}", file=sys.stderr)
        return 1
    try:
        return exec_processforge(cli, argv)
    except OSError as exc:
        print("FAIL: could not exec ProcessForge CLI", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
