"""Verify the safe Windows binding of the published registry liveness query."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

import pytest

from processforge_core.common.windows_system import windows_system_directory
from processforge_core.runtime import execution_admission, windows_admission


def test_registry_binding_uses_absolute_tasklist(tmp_path: Path) -> None:
    """Replace only the selected module's command runner with a safe query adapter."""
    fixture = ModuleType("published_registry_fixture")
    vars(fixture)["subprocess"] = subprocess
    launcher = Mock(return_value=subprocess.CompletedProcess([], 0, "test"))
    with (
        patch.object(
            windows_admission, "windows_system_directory", return_value=tmp_path
        ),
        patch.object(subprocess, "run", launcher),
    ):
        windows_admission.bind_registry_tasklist(fixture)
        bound = vars(fixture)["subprocess"]
        assert bound is not subprocess
        original = ["tasklist", "/FI", "PID eq 123", "/FO", "CSV", "/NH"]
        result = bound.run(
            original,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            shell=False,
            timeout=5,
        )
    assert result.stdout == "test"
    assert original[0] == "tasklist"
    launcher.assert_called_once_with(
        [str(tmp_path / "tasklist.exe"), *original[1:]],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        shell=False,
        timeout=5,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows admission fallback")
def test_published_registry_uses_safe_windows_fallback() -> None:
    """Retain the v2 liveness answer when the native process query is unavailable."""
    system_directory = windows_system_directory()
    assert (system_directory / "tasklist.exe").is_file()
    launcher = Mock(
        return_value=subprocess.CompletedProcess(
            [],
            0,
            "INFO: No tasks are running which match the specified criteria.",
        )
    )
    with (
        patch.object(ctypes, "WinDLL", side_effect=OSError("unavailable")),
        patch.object(
            windows_admission, "windows_system_directory", return_value=system_directory
        ),
        patch.object(subprocess, "run", launcher),
    ):
        assert execution_admission._registry_lock_owner_alive({"pid": 123}) is False
    assert launcher.call_args.args[0][0] == str(system_directory / "tasklist.exe")


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows admission binding")
def test_other_platforms_keep_the_published_probe() -> None:
    """Keep the original process probe on platforms without the Windows fallback."""
    assert execution_admission.subprocess is subprocess
