"""Distribution source selection uses the installed release and the Workplace registry."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from processforge_core.maintenance.registries import UpdateRegistryReader
from processforge_core.maintenance.update import (
    CORE_MANIFEST_NAME,
    make_core_manifest,
    sha256_bytes,
)


class DistributionSitesTest(unittest.TestCase):
    """Check how installed Core supplies its own update sources."""

    def setUp(self) -> None:
        """Build a Core installation with a pinned distribution index."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.workplace = root / "workplace"
        self.core = root / "core"
        self.registry = self.workplace / "registries" / "update-sources.yaml"
        self.registry.parent.mkdir(parents=True)
        self.index = self.core / "updates" / "processforge-update-index.yaml"
        self.index.parent.mkdir(parents=True)
        self.source = {
            "id": "distribution",
            "manifest_url": (root / "feed.json").as_uri(),
            "changelog_url": (root / "notes.md").as_uri(),
        }
        self.index.write_text(
            "product:\n"
            "  id: processforge\n"
            '  current_version: "0.9.0"\n'
            "update_sites:\n"
            f"  - {json.dumps(self.source)}\n",
            encoding="utf-8",
        )
        self._write_index_manifest()
        self.reader = UpdateRegistryReader(self.core)

    def _write_index_manifest(self) -> None:
        contents = self.index.read_bytes()
        manifest = make_core_manifest(
            version="1.3.1",
            source={},
            files=[
                {
                    "relative_path": self.index.relative_to(self.core).as_posix(),
                    "size": len(contents),
                    "sha256": sha256_bytes(contents),
                }
            ],
        )
        (self.core / CORE_MANIFEST_NAME).write_text(
            json.dumps(manifest), encoding="utf-8"
        )

    def _refresh(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "bin/pf.py",
                "update",
                "candidates",
                "refresh",
                "--core-root",
                str(self.core),
                "--workplace",
                str(self.workplace),
                "--dry-run",
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_clean_workplace_uses_installed_manifest_and_distribution_source(
        self,
    ) -> None:
        """Discover shipped sources from the clean Workplace's Core."""
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["version"], "1.3.1")
        self.assertEqual(record["manifest_path"], self.index)
        self.assertEqual(record["data"]["update_sites"], [self.source])

    def test_installed_shipped_index_preserves_its_declared_sites(self) -> None:
        """Preserve the shipped index's declared distribution sites."""
        checkout = Path(__file__).resolve().parents[2]
        shipped = checkout / self.index.relative_to(self.core)
        self.index.write_bytes(shipped.read_bytes())
        self._write_index_manifest()

        (record,) = self.reader.entities(self.workplace, core_root=self.core)
        declared_sites = self.reader.documents.yaml(shipped)["update_sites"]
        self.assertTrue(declared_sites)
        self.assertEqual(record["data"]["update_sites"], declared_sites)

    def test_cli_refresh_reads_the_feed_declared_by_the_selected_core(self) -> None:
        """Read the feed selected by the installed Core through the CLI."""
        feed = self.core.parent / "feed.json"
        release = {
            "version": "1.3.2",
            "download_url": feed.with_suffix(".zip").as_uri(),
        }
        feed.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": "processforge.update_manifest",
                    "subject": {
                        "type": "processforge_distribution",
                        "id": "processforge",
                    },
                    "channels": {"stable": {"versions": [release]}},
                }
            ),
            encoding="utf-8",
        )
        result = self._refresh()
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        (candidate,) = json.loads(result.stdout)["candidates"]
        self.assertEqual(candidate["source_id"], self.source["id"])
        self.assertEqual(candidate["installed_version"], "1.3.1")
        self.assertEqual(candidate["available_version"], release["version"])
        self.assertEqual(candidate["download_url"], release["download_url"])

    def test_cli_refresh_refuses_a_changed_url(self) -> None:
        """Reject a feed URL changed in the installed distribution index."""
        changed = self.index.read_bytes().replace(b"feed.json", b"next.json")
        self.index.write_bytes(changed)
        result = self._refresh()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs from its manifest", result.stdout + result.stderr)

    def test_installed_index_parses_the_bytes_that_were_hashed(self) -> None:
        """Parse exactly the index bytes whose digest was verified."""

        def change_index_after_hash(contents: bytes) -> str:
            digest = sha256_bytes(contents)
            self.index.write_bytes(contents.replace(b"feed.json", b"next.json"))
            return digest

        with patch(
            "processforge_core.maintenance.registries.sha256_bytes",
            side_effect=change_index_after_hash,
        ):
            (record,) = self.reader.entities(self.workplace)

        self.assertEqual(record["data"]["update_sites"], [self.source])
        with self.assertRaisesRegex(ValueError, "differs from its manifest"):
            self.reader.entities(self.workplace)

    def test_explicit_disabled_mirror_replaces_distribution_source(self) -> None:
        """Honor an explicitly disabled mirror for the same source."""
        self.index.write_text("modified index", encoding="utf-8")
        mirror = {
            **self.source,
            "id": "operator-mirror",
            "enabled": False,
            "subjects": [
                {"type": "processforge_distribution", "ids": ["processforge"]}
            ],
        }
        self.registry.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "product": "processforge",
                    "sources": [mirror],
                }
            ),
            encoding="utf-8",
        )
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["manifest_path"], self.registry)
        self.assertEqual(record["data"]["update_sites"], [mirror])

    def test_wildcard_bootstrap_leaves_distribution_source_in_place(self) -> None:
        """Keep the shipped source when bootstrap uses a wildcard."""
        source = {**self.source, "subjects": [{"type": "*", "ids": ["*"]}]}
        self.registry.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "product": "processforge",
                    "sources": [source],
                }
            ),
            encoding="utf-8",
        )
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["data"]["update_sites"], [self.source])

    def test_distribution_source_inherits_workplace_trust_defaults(self) -> None:
        """Inherit Workplace trust defaults for distribution sources."""
        registry = {
            "schema_version": 1,
            "product": "processforge",
            "defaults": {"require_signature_for_install": True},
            "sources": [],
        }
        self.registry.write_text(json.dumps(registry), encoding="utf-8")
        (record,) = self.reader.entities(self.workplace)
        self.assertIs(
            record["data"]["update_sites"][0]["trust"]["require_signature_for_install"],
            True,
        )

    def test_explicit_target_uses_its_distribution_and_requires_manifest(self) -> None:
        """Read the selected Core's owned distribution and manifest."""
        other = UpdateRegistryReader(self.core.parent / "another-core")
        (record,) = other.entities(self.workplace, core_root=self.core)
        self.assertEqual(record["manifest_path"], self.index)
        (self.core / CORE_MANIFEST_NAME).unlink()
        with self.assertRaisesRegex(ValueError, "no installed manifest"):
            other.entities(self.workplace, core_root=self.core)

    def test_separately_selected_core_refuses_changed_index(self) -> None:
        """Reject changes to the separately selected Core's index."""
        other = UpdateRegistryReader(self.core.parent / "another-core")
        original = self.index.read_bytes()
        for contents in (original.replace(b"feed.json", b"test.json"), original + b" "):
            with self.subTest(size=len(contents)):
                self.index.write_bytes(contents)
                with self.assertRaisesRegex(ValueError, "differs from its manifest"):
                    other.entities(self.workplace, core_root=self.core)

    def test_separately_selected_core_requires_owned_index(self) -> None:
        """Require the selected Core to own the distribution index."""
        manifest = make_core_manifest(version="1.3.1", source={}, files=[])
        (self.core / CORE_MANIFEST_NAME).write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "does not own its update index"):
            self.reader.entities(self.workplace, core_root=self.core)

    def test_missing_owned_index_fails_discovery(self) -> None:
        """Reject discovery if the owned index is missing."""
        self.index.unlink()
        with self.assertRaisesRegex(
            ValueError, "cannot read installed Core update index"
        ):
            self.reader.entities(self.workplace)

    def test_matching_hash_requires_matching_recorded_size(self) -> None:
        """Require the index size as well as its matching digest."""
        manifest_path = self.core / CORE_MANIFEST_NAME
        manifest = json.loads(manifest_path.read_bytes())
        actual_size = manifest["files"][0]["size"]
        for size in (actual_size - 1, actual_size + 1, sys.maxsize):
            with self.subTest(recorded_size=size):
                manifest["files"][0]["size"] = size
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "differs from its manifest"):
                    self.reader.entities(self.workplace, core_root=self.core)

    def test_installed_index_must_resolve_inside_its_core(self) -> None:
        """Keep the installed index within the owning Core directory."""
        outside = self.core.parent / "other-updates"
        self.index.parent.rename(outside)
        if os.name == "nt":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/j", "updates", r"..\other-updates"],
                cwd=self.core,
                check=True,
                capture_output=True,
            )
        else:
            self.index.parent.symlink_to(outside, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "outside its root"):
            self.reader.entities(self.workplace)

    def test_source_checkout_without_manifest_reads_its_index(self) -> None:
        """Allow source checkout discovery before a manifest is present."""
        (self.core / CORE_MANIFEST_NAME).unlink()
        (self.core / "VERSION").write_text("1.3.1", encoding="utf-8")
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["version"], "1.3.1")
        self.assertEqual(record["data"]["update_sites"], [self.source])
