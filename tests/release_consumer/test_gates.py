"""Public release gates work from clean source and its packed archive."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load_module(name: str, path: Path):
    """Load a consumer validation module from the selected fixture file."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapter = load_module(
    "release_consumer_adapter", ROOT / "tools/smoke_release_project_validators.py"
)


def source_fixture(source: Path) -> None:
    """Copy current public source and inventory without sealing or Git writes."""
    source.mkdir()
    inventory = load_module(
        "release_gate_inventory", ROOT / "tools/validate-process-forge-checksums.py"
    )
    for name, path in inventory.public_file_entries(ROOT):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(inventory.released_content(path))
    checksums = source / "checksums/processforge.sha256"
    checksums.parent.mkdir(parents=True, exist_ok=True)
    checksums.write_text(inventory.build_inventory(source), encoding="utf-8")
    assert not (source / ".pf").exists()


class ConsumerFailures(unittest.TestCase):
    """Check handling of setup and validation failures in the consumer runner."""

    def test_setup_failure_stops_before_validation(self):
        """Stop the consumer before validation when setup fails."""
        with (
            mock.patch.object(
                adapter,
                "prepare_consumer",
                side_effect=subprocess.CalledProcessError(17, ["fixture"]),
            ),
            mock.patch.object(adapter, "run_step") as run,
        ):
            self.assertEqual(adapter.main(["--check", "doctor-project"]), 17)
            run.assert_not_called()

    def test_validation_failure_is_preserved(self):
        """Preserve the exit result of a failed validation step."""
        with (
            mock.patch.object(
                adapter, "prepare_consumer", return_value=Path("consumer")
            ),
            mock.patch.object(
                adapter,
                "run_step",
                side_effect=subprocess.CalledProcessError(19, ["validator"]),
            ),
        ):
            self.assertEqual(adapter.main(["--check", "events-validate"]), 19)


class PublicReleaseGates(unittest.TestCase):
    """Qualify public checks from a source tree and an extracted archive."""

    temporary: tempfile.TemporaryDirectory[str]
    base: Path
    source: Path
    extracted: Path
    env: dict[str, str]

    @classmethod
    def setUpClass(cls):
        """Prepare the source and archive fixtures once for the class."""
        cls.temporary = tempfile.TemporaryDirectory(prefix="pf-release-gates-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.base = Path(cls.temporary.name).resolve()
        cls.source = cls.base / "source"
        source_fixture(cls.source)
        cls.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PF_", "GIT_"))
        }
        cls.env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in (
            "LOCALAPPDATA",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "TEMP",
            "TMP",
            "TMPDIR",
        ):
            target = cls.base / key.lower()
            target.mkdir()
            cls.env[key] = str(target)
        cls.run_cli(
            cls.source,
            "release-test",
            "--root",
            str(cls.source),
            "--public",
            "--no-clean",
            "--list",
        )
        assert not (cls.source / ".pf").exists(), "--list must not initialize or write"
        # The real packer requires committed Git provenance, even for a fixture.
        hooks = cls.base / "empty-hooks"
        hooks.mkdir()
        git = [
            "git",
            "-C",
            str(cls.source),
            "-c",
            f"core.hooksPath={hooks}",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "user.name=Release fixture",
            "-c",
            "user.email=release-fixture@example.invalid",
        ]
        for args in (
            ["init"],
            ["add", "--all"],
            ["commit", "-m", "Public release fixture"],
        ):
            subprocess.run([*git, *args], env=cls.env, check=True, capture_output=True)
        archive = cls.base / "release.zip"
        cls.run_cli(
            cls.source,
            "release-pack",
            "--root",
            str(cls.source),
            "--output",
            str(archive),
        )
        cls.extracted = cls.base / "extracted"
        with zipfile.ZipFile(archive) as package:
            assert not any(name.startswith(".pf/") for name in package.namelist())
            package.extractall(cls.extracted)
        assert not (cls.extracted / ".pf").exists()

    @classmethod
    def run_cli(cls, root: Path, *args: str):
        """Invoke the fixture CLI and verify the outcome."""
        result = subprocess.run(
            [sys.executable, str(root / "bin/pf.py"), *args],
            cwd=cls.base,
            env=cls.env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode:
            raise AssertionError(
                f"{args}: exit {result.returncode}\n{result.stdout}\n{result.stderr}"
            )
        return result

    def test_source_release_package_uses_private_scratch(self) -> None:
        """Check that source packaging uses its private scratch directory."""
        self.run_cli(
            self.source,
            "release-test",
            "--root",
            str(self.source),
            "--public",
            "--only",
            "release package",
        )
        report = json.loads(
            (self.source / ".pf/runtime/release-test/latest-report.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(report["result"], "PASS")
        (package_check,) = report["checks"]
        self.assertEqual(package_check["label"], "release package")
        archive = Path(package_check["command"][-1])
        self.assertEqual(archive.parent, self.source / ".pf/tmp/release-test")
        self.assertTrue(archive.is_file())
        self.assertTrue(archive.with_suffix(".manifest.json").is_file())

    def test_source_and_archive_independent_project_gates(self):
        """Run independent project gates against the source and the archive."""
        for root in (self.source, self.extracted):
            inventory = (root / "checksums/processforge.sha256").read_bytes()
            for check in ("events-validate", "doctor-project"):
                with self.subTest(root=root.name, check=check):
                    result = self.run_cli(
                        root,
                        "release-test",
                        "--root",
                        str(root),
                        "--public",
                        "--no-clean",
                        "--only",
                        check,
                        "--fail-fast",
                    )
                    report = json.loads(
                        (
                            root / ".pf/runtime/release-test/latest-report.json"
                        ).read_text(encoding="utf8")
                    )
                    self.assertEqual(report["result"], "PASS")
                    self.assertTrue(report["public"])
                    self.assertEqual(len(report["checks"]), 1)
                    self.assertEqual(report["checks"][0]["label"], check)
                    self.assertEqual(report["checks"][0]["exit_code"], 0)
                    self.assertTrue(report["checks"][0]["public_gate"])
                    self.assertIn(
                        "smoke_release_project_validators.py",
                        report["checks"][0]["command"][1],
                    )
                    self.assertNotIn("RESULT: FAIL", result.stdout)
                    self.assertFalse((root / ".pf/process-forge.yaml").exists())
                    self.assertEqual(
                        (root / "checksums/processforge.sha256").read_bytes(), inventory
                    )


class SourceConsumerValidation(unittest.TestCase):
    """Exercise the real source consumer validators under fixture changes."""

    def setUp(self):
        """Prepare a disposable source consumer for one validation case."""
        temporary = tempfile.TemporaryDirectory(prefix="pf-source-consumer-")
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name).resolve() / "source"
        source_fixture(self.source)

    def test_real_validators_reject_corrupt_consumer(self):
        """Reject deliberately corrupted input with the shipped validators."""
        original = adapter.prepare_consumer
        original_run = adapter.run_step
        for check in ("events-validate", "doctor-project"):
            prepared = []
            refused = []

            def corrupted(base, env):
                try:
                    project = original(base, env)
                    original_run(base, env, check, "--project-root", str(project))
                except subprocess.CalledProcessError as error:
                    raise AssertionError(
                        "healthy consumer setup/validation failed"
                    ) from error
                self.assertTrue((project / ".pf/data/execution-storage.json").is_file())
                if check == "events-validate":
                    import sqlite3
                    from contextlib import closing

                    database = project / ".pf/data/pf.sqlite3"
                    with closing(sqlite3.connect(database)) as store, store:
                        written = store.execute(
                            "UPDATE history_records SET record=? WHERE kind='chat' AND stream=?",
                            ("{broken", "release-gate"),
                        )
                        self.assertEqual(written.rowcount, 1)
                else:
                    (project / ".gitignore").unlink()
                prepared.append(project)
                return project

            def validate(base, env, *args):
                try:
                    original_run(base, env, *args)
                except subprocess.CalledProcessError:
                    if args[0] == check and prepared:
                        refused.append(args)
                    raise

            with (
                self.subTest(check=check),
                mock.patch.object(adapter, "ROOT", self.source),
                mock.patch.object(adapter, "prepare_consumer", side_effect=corrupted),
                mock.patch.object(adapter, "run_step", side_effect=validate),
            ):
                self.assertEqual(adapter.main(["--check", check]), 1)
                self.assertEqual(len(prepared), 1)
                self.assertEqual(refused, [(check, "--project-root", str(prepared[0]))])


if __name__ == "__main__":
    unittest.main()
