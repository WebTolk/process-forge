"""Exercise the actual Windows entrypoints with a selected Python environment."""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from venv import EnvBuilder

from processforge_core.project.runtime_launchers import ProjectRuntimeLauncherBuilder

_ROOT = Path(__file__).resolve().parents[2]
_PROBE = """import json
import sys

print(json.dumps([sys.executable, sys.argv[1:]]))
raise SystemExit(23)
"""


@unittest.skipUnless(os.name == "nt", "native Windows required")
class WindowsBatchLauncherTests(unittest.TestCase):
    """Check that the Windows entrypoints use the configured Python."""

    def setUp(self) -> None:
        """Create isolated copies of the launchers and a real Python environment."""
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Path(temporary.name)
        python_root = self.fixture / "selected Python"
        EnvBuilder(with_pip=False).create(python_root)
        self.interpreter = python_root / "Scripts" / "python.exe"

        distribution = self.fixture / "distribution with spaces"
        distribution.mkdir()
        packaged = [distribution / name for name in ("pf.bat", "pf-server.bat")]
        for launcher in packaged:
            shutil.copyfile(_ROOT / "bin" / launcher.name, launcher)

        flow = self.fixture / "project with spaces" / ".pf"
        generated = flow / "runtime" / "bin" / "pf.bat"
        generated.parent.mkdir(parents=True)
        files = ProjectRuntimeLauncherBuilder().project_runtime_launcher_files(flow)
        generated.write_text(files[generated], encoding="utf-8")
        self.launchers = (*packaged, generated)
        for launcher in self.launchers:
            launcher.with_suffix(".py").write_text(_PROBE, encoding="utf-8")

    def test_batch_launchers_use_python_from_path(self) -> None:
        """Preserve the selected interpreter, arguments and exit status."""
        self._check_launchers(self.interpreter.parent, self.interpreter)

    def test_batch_launchers_use_python_cmd_from_path(self) -> None:
        """Run the user command after probing a Python batch wrapper."""
        shim = self.fixture / "python shim"
        shim.mkdir()
        (shim / "python.cmd").write_text(
            f'@"{self.interpreter}" %*\n', encoding="utf-8"
        )
        self._check_launchers(shim, self.interpreter)

    def test_batch_launchers_use_real_exit_code(self) -> None:
        """Use the interpreter's result when ERRORLEVEL is inherited."""
        self._check_launchers(self.interpreter.parent, self.interpreter, ERRORLEVEL="1")

    def test_batch_launchers_fall_back_for_broken_python_cmd(self) -> None:
        """Use the installed launcher when probing a Python batch wrapper fails."""
        registered_launcher = shutil.which("py.exe")
        if registered_launcher is None:
            self.skipTest("registered Windows Python launcher required")
        # Use ASCII JSON even when Windows encodes the pipe in a local code page.
        probe = "import json, sys; print(json.dumps(sys.executable, ensure_ascii=True))"
        interpreter_json = subprocess.check_output(  # nosec B603
            [registered_launcher, "-3", "-c", probe],
            cwd=self.fixture,
            encoding="ascii",
            timeout=30,
        )
        shim = self.fixture / "broken Python shim"
        shim.mkdir()
        (shim / "python.cmd").write_text("@exit /b 103\n", encoding="utf-8")
        self._check_launchers(shim, Path(json.loads(interpreter_json)), ERRORLEVEL="0")

    def _check_launchers(
        self, python_path: Path, expected_python: Path, **overrides: str
    ) -> None:
        environment = {
            **os.environ,
            "PATH": os.pathsep.join(
                (str(python_path), os.environ.get("PATH", os.defpath))
            ),
            **overrides,
        }
        arguments = ["argument with spaces", "--flag", "", "!bang!"]
        for launcher in self.launchers:
            with self.subTest(launcher=launcher):
                # Each command uses a launcher copied from the tested source.
                result = subprocess.run(  # nosec B603
                    [str(launcher), *arguments],
                    cwd=launcher.parent,
                    env=environment,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, 23, result.stderr)
                executable, received = json.loads(result.stdout)
                self.assertEqual(Path(executable).resolve(), expected_python.resolve())
                self.assertEqual(received, arguments)
