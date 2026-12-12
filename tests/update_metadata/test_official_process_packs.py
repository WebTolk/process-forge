"""Exercise optional official pack installation through the real CLI."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PACK_ID = "processforge.official.example-optional"
PROCESS_ID = "example-optional"


class OfficialProcessPacks(unittest.TestCase):
    """Exercise installation and recovery for official process pack updates."""

    def setUp(self) -> None:
        """Prepare a fixture workplace and official pack update source."""
        fixture = self.enterContext(tempfile.TemporaryDirectory(prefix="pf-pack-"))
        self.root = Path(fixture).resolve()
        self.core = self.root / "core"
        self.workplace = self.root / "wp"
        self.project = self.root / "project"
        self.source = self.root / "release.json"
        inventory = ROOT / "checksums/processforge.sha256"
        # A source Core is admitted against its actual checksum inventory.
        for line in inventory.read_text(encoding="utf-8").splitlines():
            path = line.split("  ", 1)[1]
            destination = self.core / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, destination)
        (self.core / "checksums").mkdir(exist_ok=True)
        shutil.copyfile(inventory, self.core / "checksums/processforge.sha256")
        self.command("workplace-init", "--workplace", self.workplace, "--apply")
        self.update_sources = {
            "id": "test-provider",
            "enabled": True,
            "channel": "stable",
            "manifest_url": self.source.as_uri(),
            "changelog_url": self.source.as_uri(),
            "trust": {"require_https": False, "require_sha256": True},
        }
        registry_path = self.workplace / "registries/update-sources.yaml"
        registry = yaml.safe_load(registry_path.read_bytes())
        registry["sources"] = [
            {
                **self.update_sources,
                "subjects": [{"type": "process_package", "ids": [PACK_ID]}],
            }
        ]
        registry_path.write_text(yaml.safe_dump(registry), encoding="utf-8")
        self.destination = self.core / "packs/official/example-optional"

    def command(self, *args: Path | str, expected: int = 0) -> str:
        """Run a pack lifecycle command and check the expected native exit status."""
        result = subprocess.run(
            [sys.executable, str(self.core / "bin/pf.py"), *map(str, args)],
            text=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr if expected else result.stdout

    def publish_release(self, version: str, *, archive_name: str | None = None) -> None:
        """Publish a fixture release manifest for the selected pack version."""
        document = {
            "schema_version": 1,
            "id": PROCESS_ID,
            "name": "Optional Pack Process",
            "description": "Exercise a process from an optional official package.",
            "version": version,
            "status": "active",
            "initial_stage": "prepare",
            "roles": [{"id": "agent", "title": "Agent", "responsibility": "Prepare."}],
            "stages": [
                {
                    "id": "prepare",
                    "title": "Prepare",
                    "required_role": "agent",
                    "required_inputs": [],
                    "produced_artifacts": [],
                    "entry_gates": [],
                    "exit_gates": [],
                }
            ],
        }
        manifest = {
            "schema_version": 1,
            "kind": "processforge.pack",
            "type": "process_package",
            "id": PACK_ID,
            "name": "Optional Pack",
            "version": version,
            "origin": "official",
            "tier": "optional",
            "status": "stable",
            "production_ready": False,
            "bundled_with_distribution": False,
            "core_runtime_dependency": False,
            "activation": {
                "active_by_default": False,
                "available_by_default": True,
                "profiles": [PROCESS_ID],
            },
            "provides": {"processes": [PROCESS_ID]},
            "quality": {"tested": True, "release_smokes": ["native-install"]},
            "update_sites": [self.update_sources],
        }
        archive_path = self.root / (archive_name or f"optional-{version}.zip")
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("package.yaml", yaml.safe_dump(manifest))
            archive.writestr(f"processes/{PROCESS_ID}.yaml", yaml.safe_dump(document))
        release = {
            "version": version,
            "channels": ["stable"],
            "stability": "stable",
            "artifacts": [
                {
                    "type": "process_package",
                    "format": "zip",
                    "url": archive_path.as_uri(),
                    "sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                }
            ],
        }
        self.source.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "product": {"id": PACK_ID},
                    "generated_at": "2026-01-01T00:00:00Z",
                    "subjects": [
                        {
                            "type": "process_package",
                            "id": PACK_ID,
                            "versions": [release],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    def stage_install(self, *options: str) -> str:
        """Plan and stage the selected process pack installation."""
        self.command(
            "update", "candidates", "refresh", "--workplace", self.workplace, *options
        )
        cache = json.loads(
            (self.workplace / "runtime/update/candidates.json").read_bytes()
        )
        (candidate,) = [
            row["id"] for row in cache["candidates"] if row["subject"]["id"] == PACK_ID
        ]
        for action in ("stage", "verify"):
            self.command(
                "update",
                action,
                "--workplace",
                self.workplace,
                "--candidate",
                candidate,
            )
        return candidate

    def apply(self, candidate: str) -> None:
        """Apply the staged update candidate through the fixture CLI."""
        self.command(
            "update",
            "apply",
            "--workplace",
            self.workplace,
            "--candidate",
            candidate,
            "--confirm",
        )

    def install(self, *options: str) -> str:
        """Stage and apply the requested official pack version."""
        candidate = self.stage_install(*options)
        self.apply(candidate)
        return candidate

    def installed_version(self) -> str:
        """Read the installed pack version from the workplace registry."""
        registry = yaml.safe_load(
            (self.workplace / "registries/installed-subjects.yaml").read_bytes()
        )
        (subject,) = [item for item in registry["subjects"] if item["id"] == PACK_ID]
        self.assertEqual(Path(subject["install_path"]), self.destination)
        self.assertEqual(Path(subject["manifest"]), self.destination / "package.yaml")
        return subject["version"]

    def test_install_update_rollback_and_pinned_work(self) -> None:
        """Preserve pinned Work through pack installation, update, and rollback."""
        self.publish_release("1.0.0")
        initial = self.install("--install-pack", PACK_ID)
        self.assertEqual(self.installed_version(), "1.0.0")
        self.command(
            "pack-activate", "--id", PACK_ID, "--workplace", self.workplace, "--apply"
        )
        self.project.mkdir()
        self.command(
            "project-init",
            "--project-root",
            self.project,
            "--workplace",
            self.workplace,
            "--coordination-mode",
            "simple",
            "--process",
            PROCESS_ID,
            "--apply",
        )
        project = ("--project-root", self.project, "--workplace", self.workplace)
        show = self.command("process-show", PROCESS_ID, *project)
        self.assertIn(f"PACK_ID: {PACK_ID}", show)
        start = json.loads(
            self.command(
                "work-start",
                "--objective",
                "Verify optional pack pin",
                "--json",
                *project,
            )
        )
        self.assertEqual(start["action"], "created_new")

        self.publish_release("1.1.0", archive_name="package-download")
        update = self.install()
        self.assertEqual(self.installed_version(), "1.1.0")
        self.assertIn(
            "VERSION: 1.1.0", self.command("process-show", PROCESS_ID, *project)
        )
        self.command(
            "update", "rollback", "--workplace", self.workplace, "--candidate", update
        )
        self.assertEqual(self.installed_version(), "1.0.0")
        self.assertIn(
            "VERSION: 1.0.0", self.command("process-show", PROCESS_ID, *project)
        )

        for damaged in (
            self.destination / "processes" / f"{PROCESS_ID}.yaml",
            self.destination / "package.yaml",
        ):
            original = damaged.read_bytes()
            try:
                if damaged.name == "package.yaml":
                    damaged.unlink()
                else:
                    damaged.write_bytes(original + b"\n")
                failure = self.command("process-show", PROCESS_ID, *project, expected=1)
                self.assertIn(f"process not found: {PROCESS_ID}", failure)
                self.assertIn("Official pack example-optional unavailable", failure)
                bundled = self.command("process-show", "content-production", *project)
                self.assertIn(
                    "PACK_ID: processforge.official.content-workflow", bundled
                )
            finally:
                damaged.write_bytes(original)

        self.command(
            "update", "rollback", "--workplace", self.workplace, "--candidate", initial
        )
        self.assertFalse(self.destination.exists())
        state = json.loads(
            self.command(
                "work-state",
                "--run",
                start["run_id"],
                "--assignment",
                start["assignment_id"],
                "--json",
                *project,
            )
        )
        self.assertEqual(state["process"]["pin_status"], "pinned")
        self.assertEqual(state["process"]["version"], "1.0.0")

    def test_reinstall_from_legacy_workplace_at_same_version(self) -> None:
        """Reinstall the same pack version from a legacy workplace layout."""
        self.publish_release("1.0.0")
        previous = self.workplace / "packages" / "example-optional"
        previous.mkdir(parents=True)
        with zipfile.ZipFile(self.root / "optional-1.0.0.zip") as archive:
            archive.extractall(previous)
        registry_path = self.workplace / "registries/installed-subjects.yaml"
        legacy = {
            "type": "process_package",
            "id": PACK_ID,
            "scope": "global",
            "version": "1.0.0",
            "install_path": previous.as_posix(),
            "manifest": (previous / "package.yaml").as_posix(),
        }
        registry = yaml.safe_load(registry_path.read_bytes())
        registry["subjects"].append(legacy)
        registry_path.write_text(yaml.safe_dump(registry), encoding="utf-8")

        candidate = self.install("--install-pack", PACK_ID)
        self.assertEqual(self.installed_version(), "1.0.0")
        self.command(
            "update",
            "rollback",
            "--workplace",
            self.workplace,
            "--candidate",
            candidate,
        )
        self.assertFalse(self.destination.exists())
        self.assertTrue((previous / "package.yaml").is_file())
        restored = yaml.safe_load(registry_path.read_bytes())
        self.assertEqual(restored["subjects"], [legacy])

    def test_staged_update_respects_current_major_version_policy(self) -> None:
        """Check the current Workplace policy before accepting a staged upgrade."""
        self.publish_release("1.0.0")
        self.install("--install-pack", PACK_ID)
        self.publish_release("2.0.0")
        candidate = self.stage_install()
        overrides = self.workplace / "registries/update-site-overrides.yaml"
        policy = yaml.safe_load(overrides.read_bytes())
        policy["overrides"] = [{"subject_id": PACK_ID, "allow_major": False}]
        overrides.write_text(yaml.safe_dump(policy), encoding="utf-8")

        selection = ("--workplace", self.workplace, "--candidate", candidate)
        for action, options in (("verify", ()), ("apply", ("--confirm",))):
            with self.subTest(action=action):
                result = self.command(
                    "update", action, *selection, *options, expected=1
                )
                self.assertIn("blocked by allow_major=false", result)
        self.assertEqual(self.installed_version(), "1.0.0")

    def test_interrupted_install_can_be_cancelled_and_retried(self) -> None:
        """Cancel an interrupted installation and retry the same update."""
        self.publish_release("1.0.0")
        candidate = self.stage_install("--install-pack", PACK_ID)
        backup = self.workplace / "runtime/update/backups" / candidate
        script = textwrap.dedent("""
            import argparse
            import errno
            import sys
            from pathlib import Path
            from unittest.mock import patch

            core, workplace, candidate, failing_root = sys.argv[1:]
            sys.path[:0] = [str(Path(core) / name) for name in ('tools', 'src')]
            import processforge as cli
            from processforge_core.maintenance import package_activation as activation

            write = activation.atomic_staging
            fail = activation.publication_path(Path(failing_root))

            def failing_publication(path):
                if path == fail:
                    raise OSError(errno.ENOSPC, 'injected publication failure')
                return write(path)

            args = argparse.Namespace(workplace=workplace, candidate=candidate,
                                      confirm=True, dry_run=False,
                                      allow_custom_command=False)
            with patch.object(activation, 'atomic_staging', failing_publication):
                sys.exit(cli.command_update_apply(args))
            """)
        for failing_root in (self.core, self.workplace):
            with self.subTest(failing_root=failing_root.name):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        script,
                        str(self.core),
                        str(self.workplace),
                        candidate,
                        str(failing_root),
                    ],
                    capture_output=True,
                    encoding="utf-8",
                    timeout=90,
                    check=False,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("package_io_error", result.stdout)
                self.assertFalse(self.destination.exists())
                self.assertTrue((backup / "installed-subject.yaml").is_file())
                self.command(
                    "update",
                    "rollback",
                    "--workplace",
                    self.workplace,
                    "--candidate",
                    candidate,
                )
                self.assertFalse(self.destination.exists())
        self.apply(candidate)
        self.assertEqual(self.installed_version(), "1.0.0")
