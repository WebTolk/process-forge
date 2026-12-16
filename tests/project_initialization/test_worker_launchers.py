"""Check both standalone entry points before worker dispatch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from processforge_core.project.runtime_launchers import ProjectRuntimeLauncherBuilder

SOURCE = Path(__file__).resolve().parents[2]

# A stand-in for the CLI, before the worker takes ownership of its own streams.
CLI = """
import json, sys

if sys.platform == "win32":
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.GetConsoleWindow.restype = ctypes.c_void_p
    hwnd = kernel.GetConsoleWindow()
    if hwnd and ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
        raise SystemExit("CLI opened a visible console")

print(json.dumps([sys.argv[1:], sys.stdin.buffer.read().hex()]))
print("diagnostic", file=sys.stderr)
raise SystemExit(17)
"""


@pytest.mark.parametrize("project_local", [False, True])
def test_worker_launcher_preserves_pipes_and_arguments(
    tmp_path: Path, project_local: bool
) -> None:
    """Forward a worker request from a caller with redirected standard streams."""
    dist = tmp_path / "test distribution"
    cli = dist / "tools/processforge.py"
    cli.parent.mkdir(parents=True)
    cli.write_text(CLI, encoding="utf-8")
    if project_local:
        flow = tmp_path / ".pf"
        launcher = flow / "runtime/bin/pf.py"
        launcher.parent.mkdir(parents=True)
        files = ProjectRuntimeLauncherBuilder().project_runtime_launcher_files(flow)
        launcher.write_text(files[launcher], encoding="utf-8")
        (flow / "process-forge.local.yaml").write_text(
            "distribution_override: ../test distribution\n", encoding="utf-8"
        )
    else:
        launcher = dist / "bin/pf.py"
        launcher.parent.mkdir()
        shutil.copyfile(SOURCE / "bin/pf.py", launcher)

    args = ["worker-run", "start", "", 'путь с "кавычками"', "a b\\", "&|<>%"]
    # A virtualenv redirector can allocate a console before the launcher runs.
    python = sys.executable
    if os.name == "nt":
        python = getattr(sys, "_base_executable", python)
    result = subprocess.run(
        [python, "-B", str(launcher), *args],
        cwd=tmp_path,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        input=b"X",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 17, result.stderr
    assert json.loads(result.stdout) == [args, "58"]
    assert result.stderr.strip() == b"diagnostic"
