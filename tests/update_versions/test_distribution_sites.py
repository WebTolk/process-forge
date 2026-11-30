"""Distribution source selection uses the installed release and the Workplace registry."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from processforge_core.maintenance.registries import UpdateRegistryReader
from processforge_core.maintenance.update import (
    CORE_MANIFEST_NAME,
    make_core_manifest,
    sha256_bytes,
)


class DistributionSitesTest(unittest.TestCase):
    def setUp(self) -> None:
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
            json.dumps(
                {
                    "product": {"id": "processforge", "current_version": "0.9.0"},
                    "update_sites": [self.source],
                }
            ),
            encoding="utf-8",
        )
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
        self.reader = UpdateRegistryReader(self.core)

    def test_clean_workplace_uses_installed_manifest_and_distribution_source(
        self,
    ) -> None:
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["version"], "1.3.1")
        self.assertEqual(record["manifest_path"], self.index)
        self.assertEqual(record["data"]["update_sites"], [self.source])

    def test_explicit_disabled_mirror_replaces_distribution_source(self) -> None:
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
        other = UpdateRegistryReader(self.core.parent / "another-core")
        (record,) = other.entities(self.workplace, core_root=self.core)
        self.assertEqual(record["manifest_path"], self.index)
        (self.core / CORE_MANIFEST_NAME).unlink()
        with self.assertRaisesRegex(ValueError, "no installed manifest"):
            other.entities(self.workplace, core_root=self.core)

    def test_separately_selected_core_refuses_changed_index(self) -> None:
        other = UpdateRegistryReader(self.core.parent / "another-core")
        original = self.index.read_bytes()
        for contents in (original.replace(b"feed.json", b"test.json"), original + b" "):
            with self.subTest(size=len(contents)):
                self.index.write_bytes(contents)
                with self.assertRaisesRegex(ValueError, "differs from its manifest"):
                    other.entities(self.workplace, core_root=self.core)

    def test_separately_selected_core_requires_owned_index(self) -> None:
        manifest = make_core_manifest(version="1.3.1", source={}, files=[])
        (self.core / CORE_MANIFEST_NAME).write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "does not own its update index"):
            self.reader.entities(self.workplace, core_root=self.core)

    def test_matching_hash_requires_matching_recorded_size(self) -> None:
        manifest_path = self.core / CORE_MANIFEST_NAME
        manifest = json.loads(manifest_path.read_bytes())
        manifest["files"][0]["size"] += 1
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from its manifest"):
            self.reader.entities(self.workplace, core_root=self.core)

    def test_source_checkout_without_manifest_reads_its_index(self) -> None:
        (self.core / CORE_MANIFEST_NAME).unlink()
        (self.core / "VERSION").write_text("1.3.1", encoding="utf-8")
        (record,) = self.reader.entities(self.workplace)
        self.assertEqual(record["version"], "1.3.1")
        self.assertEqual(record["data"]["update_sites"], [self.source])
