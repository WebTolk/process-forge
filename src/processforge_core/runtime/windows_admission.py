"""Windows compatibility binding for the published project-event admission code."""

from __future__ import annotations

import subprocess  # nosec B404
from types import ModuleType

from processforge_platforms.windows_system import windows_system_directory


class _RegistryTasklist:
    """Provide the subprocess interface used by the frozen Windows PID probe."""

    PIPE = subprocess.PIPE
    DEVNULL = subprocess.DEVNULL
    SubprocessError = subprocess.SubprocessError

    @staticmethod
    def run(
        argv: list[str],
        *,
        stdout: int,
        stderr: int,
        text: bool,
        shell: bool,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        """Run the legacy query using the executable in the Windows system directory."""
        if shell or not text or not argv or argv[0] != "tasklist":
            raise OSError("Unsupported registry liveness query")
        tasklist = windows_system_directory() / "tasklist.exe"
        # The frozen caller supplies a PID filter. Use its arguments with the
        # verified system-directory executable and explicit shell-free execution.
        return subprocess.run(  # nosec B603
            [str(tasklist), *argv[1:]],
            stdout=stdout,
            stderr=stderr,
            text=True,
            shell=False,
            timeout=timeout,
        )


def bind_registry_tasklist(admission: ModuleType) -> None:
    """Bind the Windows probe in the published module without rewriting its source."""
    vars(admission)["subprocess"] = _RegistryTasklist()
