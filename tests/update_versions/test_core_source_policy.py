"""A staged Core release remains subject to current operator choices."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from processforge_core.maintenance.update import CORE_MANIFEST_NAME, make_core_manifest
from tools.update_smoke_helpers import require_ok, run_pf, write_json


class StagedCorePolicyTest(unittest.TestCase):
    """Check repository policy on staged Core updates."""

    def test_current_policy_is_checked_before_verification_or_installation(
        self,
    ) -> None:
        """Apply the current source policy before verification or installation."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workplace = root / "workplace"
            target = root / "core"
            installed = make_core_manifest(version="1.3.1", source={}, files=[])
            write_json(target / CORE_MANIFEST_NAME, installed)
            archive = root / "release.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("notes.txt", "policy fixture")
            feed = root / "feed.json"
            write_json(
                feed,
                {
                    "subject": {"type": "processforge_core", "id": "processforge"},
                    "channels": {
                        "stable": {
                            "versions": [
                                {
                                    "version": "2.0.0",
                                    "download_url": archive.as_uri(),
                                    "sha256": hashlib.sha256(
                                        archive.read_bytes()
                                    ).hexdigest(),
                                }
                            ]
                        }
                    },
                },
            )
            source = {
                "id": "mirror",
                "manifest_url": feed.as_uri(),
                "changelog_url": feed.as_uri(),
                "channel": "stable",
                "subjects": [
                    {"type": "processforge_distribution", "ids": ["processforge"]}
                ],
            }
            registry = workplace / "registries/update-sources.yaml"
            initial = {
                "schema_version": 1,
                "product": "processforge",
                "sources": [source],
            }
            write_json(registry, initial)
            scope = ("--workplace", str(workplace))
            core = ("--core-root", str(target))
            require_ok(run_pf("update", "candidates", "refresh", *scope, *core))
            cache = json.loads(
                (workplace / "runtime/update/candidates.json").read_bytes()
            )
            (candidate,) = cache["candidates"]
            selection = (*scope, "--candidate", candidate["id"])
            require_ok(run_pf("update", "stage", *selection))
            settings = (
                ({"policy": {"pin_version": "1.3.2"}}, "pin_version"),
                ({"policy": {"allow_major": False}}, "allow_major"),
                ({"channel": "beta"}, "channel"),
                ({"trust": {"require_signature_for_install": True}}, "signature"),
            )
            for change, reason in settings:
                with self.subTest(change=change):
                    write_json(registry, {**initial, "sources": [{**source, **change}]})
                    for command in (("verify",), ("apply", "--confirm", "--dry-run")):
                        result = run_pf("update", *command, *selection, *core)
                        self.assertEqual(result.returncode, 1, result.stdout)
                        self.assertIn(reason, result.stdout.lower())
            self.assertEqual(
                json.loads((target / CORE_MANIFEST_NAME).read_bytes()), installed
            )
