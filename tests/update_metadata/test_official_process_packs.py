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
from typing import Any
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "src"), *sys.path]):
    from processforge_core.maintenance.notification_store import NotificationStore

PACK_ID = "processforge.official.example-optional"
PROCESS_ID = "example-optional"
STAGED_PACK_ID = "fixture.staged-pack"
BOOTSTRAP_SITE = f"process_package:{PACK_ID}:test-provider"


class OfficialProcessPacks(unittest.TestCase):
    """Exercise installation and recovery for official process pack updates."""

    def setUp(self) -> None:
        """Prepare a fixture workplace and official pack update source."""
        fixture = self.enterContext(tempfile.TemporaryDirectory(prefix="pf-pack-"))
        self.root = Path(fixture).resolve()
        self.core = self.root / "core"
        self.workplace = self.root / "wp"
        self.runtime = self.workplace / "runtime/update"
        self.enterContext(patch.object(sys, "path", [str(ROOT / "src"), *sys.path]))
        self.store = NotificationStore(self.workplace)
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
            },
            {
                **self.update_sources,
                "id": "disabled-core",
                "enabled": False,
                "subjects": [
                    {"type": "processforge_distribution", "ids": ["processforge"]}
                ],
            },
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

    def local_update_site(
        self,
        name: str,
        subject_type: str,
        subject_id: str,
        *,
        source_id: str | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Create a local source and, when available, a verifiable package offer."""
        manifest_path = self.root / f"{name}.json"
        if not offline:
            subject = {"id": subject_id, "type": subject_type}
            archive_path = self.root / f"{name}.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "package.yaml", yaml.safe_dump({**subject, "version": "2.0.0"})
                )
            manifest = {
                "subject": subject,
                "channels": {
                    "stable": {
                        "versions": [
                            {
                                "version": "2.0.0",
                                "download_url": archive_path.as_uri(),
                                "sha256": hashlib.sha256(
                                    archive_path.read_bytes()
                                ).hexdigest(),
                            }
                        ]
                    }
                },
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return {
            **self.update_sources,
            "id": source_id or name,
            "manifest_url": manifest_path.as_uri(),
        }

    def refresh_fixture(
        self, *, legacy_scope: str | None = None
    ) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
        """Use full refresh and stage a pack alongside two kinds of ID collisions."""
        self.publish_release("1.0.0")
        packages = self.workplace / "packages"
        packages.mkdir(exist_ok=True)
        for name, kind, pack, sources in (
            ("staged", "process_package", STAGED_PACK_ID, ["staged"]),
            (
                "legacy",
                "process_package",
                PACK_ID,
                ["bootstrap", "alternate", "alternate-offline"],
            ),
            (
                "knowledge",
                "knowledge_package",
                PACK_ID,
                ["knowledge", "knowledge-offline"],
            ),
        ):
            sites = [
                self.update_sources
                if source == "bootstrap"
                else self.local_update_site(
                    source,
                    kind,
                    pack,
                    source_id="test-provider" if source == "knowledge" else None,
                    offline=source.endswith("-offline"),
                )
                for source in sources
            ]
            (packages / f"{name}.yaml").write_text(
                yaml.safe_dump(
                    {
                        "type": kind,
                        "id": pack,
                        "version": "0.1.0",
                        "update_sites": sites,
                        **(
                            {"scope": legacy_scope}
                            if name == "legacy" and legacy_scope
                            else {}
                        ),
                    }
                ),
                encoding="utf-8",
            )
        self.assertIn("CANDIDATES: 4", self.refresh())
        before = json.loads((self.runtime / "candidates.json").read_bytes())
        (staged,) = [
            row
            for row in before["candidates"]
            if row["subject"]["id"] == STAGED_PACK_ID
        ]
        selection = ("--workplace", self.workplace, "--candidate", staged["id"])
        self.assertIn("SHA256: pass", self.command("update", "stage", *selection))
        self.verify_staged_pack(staged["id"])
        stage = self.runtime / "staged" / staged["id"] / "stage-record.yaml"
        artifact = (
            self.workplace / yaml.safe_load(stage.read_bytes())["artifact"]["path"]
        )
        return before, staged, stage, artifact

    def refresh(self, *options: str, expected: int = 0) -> str:
        """Run refresh against the fixture using the native CLI."""
        return self.command(
            "update",
            "candidates",
            "refresh",
            "--workplace",
            self.workplace,
            *options,
            expected=expected,
        )

    def verify_staged_pack(self, candidate_id: str) -> None:
        """Check the exact candidate ID returned by native verification."""
        self.assertIn(
            f"VERIFIED: {candidate_id}",
            self.command(
                "update",
                "verify",
                "--workplace",
                self.workplace,
                "--candidate",
                candidate_id,
            ),
        )

    def override_site(self, **settings: str) -> None:
        """Replace only the fixture bootstrap override for the selected pack."""
        overrides = self.workplace / "registries/update-site-overrides.yaml"
        policy = yaml.safe_load(overrides.read_bytes())
        policy["overrides"] = [{"site_id": BOOTSTRAP_SITE, **settings}]
        overrides.write_text(yaml.safe_dump(policy), encoding="utf-8")

    def notices(self) -> dict[str, Any]:
        """Read a detached document from the same SQL inbox as the CLI."""
        data = self.store.read().document
        assert data is not None
        return data

    def save_notices(self, data: dict[str, Any]) -> None:
        """Set up an earlier release or a controlled publication boundary."""
        self.assertTrue(self.store.save(self.store.read(), data))

    def acknowledge(self, notice_id: str) -> None:
        """Acknowledge the notification through the same CLI as an operator."""
        self.command(
            "update",
            "notifications",
            "acknowledge",
            "--workplace",
            self.workplace,
            "--notification",
            notice_id,
        )

    def test_targeted_refresh_preserves_staged_pack_and_other_sites(self) -> None:
        """Replace only the selected site and keep unrelated stage and notifications."""
        before, staged, stage, artifact = self.refresh_fixture()
        cache = self.runtime / "candidates.json"
        previous = self.store.read()
        derived = self.runtime / "installed-update-sites.json"
        paths = (cache, stage, artifact, derived)
        snapshots = [path.read_bytes() for path in paths]
        self.publish_release("1.1.0")
        manifest = json.loads(self.source.read_bytes())
        # Channel metadata can coexist with a normalized subject catalog.
        manifest["channels"] = {"stable": {"latest": "1.1.0"}}
        releases = manifest["subjects"][0]["versions"]
        releases.append({**releases[0], "version": "fixture-invalid"})
        self.source.write_text(json.dumps(manifest), encoding="utf-8")
        options = ("--install-pack", PACK_ID)
        preview = json.loads(self.refresh(*options, "--dry-run"))
        (offer,) = preview["candidates"]
        self.assertEqual(offer["available_version"], "1.1.0")
        self.assertIn(
            "manifest contains an invalid SemVer 2.0.0 release", offer["warnings"]
        )
        self.assertEqual(snapshots, [path.read_bytes() for path in paths])
        self.assertEqual(self.store.read(), previous)

        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        inbox_before = {path.name for path in inbox.iterdir()}
        refresh = self.refresh(*options)
        self.assertIn("CANDIDATES: 1", refresh)
        self.assertIn("TARGET: runtime/update/candidates.json", refresh)
        self.assertIn(
            "NOTIFICATIONS: runtime/pf-runtime-host/registry.sqlite3", refresh
        )
        self.assertFalse((self.runtime / "notifications.json").exists())
        self.assertEqual(snapshots[1:3], [stage.read_bytes(), artifact.read_bytes()])
        self.verify_staged_pack(staged["id"])
        after = json.loads(cache.read_bytes())
        unaffected = [
            row for row in before["candidates"] if row["site_id"] != BOOTSTRAP_SITE
        ]
        self.assertCountEqual(after["candidates"], [*unaffected, offer])
        self.assertEqual(after["conflicts"], before["conflicts"])
        self.assertEqual(
            json.loads(
                self.command(
                    "update",
                    "candidates",
                    "list",
                    "--workplace",
                    self.workplace,
                    "--json",
                )
            )["candidates"],
            after["candidates"],
        )
        notice_id = f"notification-{offer['id']}"
        after_notices = self.notices()
        assert previous.document is not None
        previous_notices = previous.document["notifications"]
        self.assertEqual(
            [row for row in after_notices["notifications"] if row["id"] != notice_id],
            previous_notices,
        )
        self.assertEqual(
            {path.name for path in inbox.iterdir()} - inbox_before,
            {f"{notice_id}.json"},
        )
        for row in after_notices["notifications"]:
            if row["id"] == notice_id:
                row["last_notified_at"] = "2026-01-01T00:00:00Z"
        self.save_notices(after_notices)
        saved = self.store.read()
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        self.assertEqual(
            json.loads(cache.read_bytes())["candidates"], after["candidates"]
        )
        self.assertEqual(self.store.read(), saved)
        self.assertEqual(derived.read_bytes(), snapshots[3])

    def test_targeted_refresh_switches_channel_without_a_new_notification(self) -> None:
        """A channel override changes neither offer identity nor acknowledgment."""
        before, staged, stage, archive = self.refresh_fixture()
        (offer,) = [
            row for row in before["candidates"] if row["site_id"] == BOOTSTRAP_SITE
        ]
        notice_id = f"notification-{offer['id']}"
        manifest = json.loads(self.source.read_bytes())
        manifest["subjects"][0]["versions"][0]["channels"] = ["stable", "beta"]
        self.source.write_text(json.dumps(manifest), encoding="utf-8")
        options = ("--install-pack", PACK_ID)
        cache = self.runtime / "candidates.json"
        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        target = inbox / f"{notice_id}.json"
        delivered = target.read_bytes()
        contents = [stage.read_bytes(), archive.read_bytes()]

        def saved_notice() -> dict[str, Any]:
            (notice,) = [
                row for row in self.notices()["notifications"] if row["id"] == notice_id
            ]
            return notice

        for channel, status in (
            ("beta", "notified"),
            ("stable", "acknowledged"),
            ("beta", "acknowledged"),
        ):
            with self.subTest(channel=channel, status=status):
                if channel == "stable":
                    self.acknowledge(notice_id)
                previous = saved_notice()
                self.assertEqual(previous["status"], status)
                self.assertNotEqual(previous["channel"], channel)
                self.override_site(channel=channel)
                for _ in range(2):
                    self.assertIn("CANDIDATES: 1", self.refresh(*options))
                    (current,) = [
                        row
                        for row in json.loads(cache.read_bytes())["candidates"]
                        if row["site_id"] == BOOTSTRAP_SITE
                    ]
                    self.assertEqual(current["id"], offer["id"])
                    self.assertEqual(current["channel"], channel)
                    self.assertEqual(saved_notice(), {**previous, "channel": channel})
                    self.assertEqual(target.read_bytes(), delivered)
                    self.assertEqual(
                        contents, [stage.read_bytes(), archive.read_bytes()]
                    )
        self.verify_staged_pack(staged["id"])

    def check_notice_recovery(
        self,
        candidate_id: str,
        expected: list[dict[str, Any]],
        protected: dict[Path, bytes],
    ) -> None:
        """Fail the notice write, then verify the cache and two native retries."""
        cache = self.runtime / "candidates.json"
        previous = self.store.read()
        self.check_refresh_failure(
            "notifications",
            "candidate cache published, update notifications failed",
        )
        self.assertEqual(self.store.read(), previous)
        (current,) = [
            row
            for row in json.loads(cache.read_bytes())["candidates"]
            if row["id"] == candidate_id
        ]
        notice_id = f"notification-{candidate_id}"
        (saved,) = [row for row in expected if row["id"] == notice_id]
        self.assertEqual(current["subject"]["scope"], saved["subject"]["scope"])
        self.assertEqual(current["channel"], saved["channel"])
        for _ in range(2):
            self.assertIn("CANDIDATES: 1", self.refresh("--install-pack", PACK_ID))
            self.assertEqual(self.notices()["notifications"], expected)
            self.assertEqual({path: path.read_bytes() for path in protected}, protected)

    def test_targeted_refresh_recovers_split_channel_declarations(self) -> None:
        """Recover withdrawn offers and failed notice writes for split releases."""
        before, staged, stage, archive = self.refresh_fixture()
        (offer,) = [
            row for row in before["candidates"] if row["site_id"] == BOOTSTRAP_SITE
        ]
        notice_id = f"notification-{offer['id']}"
        manifest = json.loads(self.source.read_bytes())
        subject = manifest["subjects"][0]
        release = {
            **subject["versions"][0],
            "prerelease": False,
            "yanked": False,
            "source": {"id": offer["source_id"]},
        }
        subject["versions"] = [
            {**release, "channels": [name]} for name in ("stable", "beta")
        ]
        self.source.write_text(json.dumps(manifest), encoding="utf-8")
        options = ("--install-pack", PACK_ID)
        cache = self.runtime / "candidates.json"
        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        target = inbox / f"{notice_id}.json"
        protected = {path: path.read_bytes() for path in (stage, archive, target)}

        for channel, acknowledged in (("beta", False), ("stable", True)):
            with self.subTest(channel=channel, acknowledged=acknowledged):
                if acknowledged:
                    self.acknowledge(notice_id)
                previous = self.store.read()
                expected = self.notices()["notifications"]
                (saved,) = [row for row in expected if row["id"] == notice_id]
                self.assertEqual(saved["status"] == "acknowledged", acknowledged)
                self.assertNotEqual(saved["channel"], channel)
                saved["channel"] = channel

                self.override_site(pin_version="9.0.0")
                self.assertIn("CANDIDATES: 0", self.refresh(*options))
                rows = json.loads(cache.read_bytes())["candidates"]
                self.assertNotIn(offer["id"], {row["id"] for row in rows})
                self.assertEqual(self.store.read(), previous)
                self.override_site(channel=channel)
                self.check_notice_recovery(offer["id"], expected, protected)
        self.verify_staged_pack(staged["id"])

    def split_scope_catalog(self, source_id: str) -> dict[str, Any]:
        """Declare the same release in two scopes with distinct channels."""
        manifest: dict[str, Any] = json.loads(self.source.read_bytes())
        subject = manifest["subjects"][0]
        release = {
            **subject["versions"][0],
            "source": {"id": source_id},
            "prerelease": False,
            "yanked": False,
        }
        manifest["subjects"] = [
            {
                **subject,
                "scope": scope,
                "versions": [{**release, "channels": [channel]}],
            }
            for scope, channel in (("workplace", "stable"), ("global", "beta"))
        ]
        return manifest

    def test_targeted_refresh_adopts_legacy_scope_on_retry(self) -> None:
        """Recover the same offer when a Workplace pack becomes official."""
        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        before, staged, stage, archive = self.refresh_fixture(legacy_scope="workplace")
        (offer,) = [
            row for row in before["candidates"] if row["site_id"] == BOOTSTRAP_SITE
        ]
        notice_id = f"notification-{offer['id']}"
        cache = self.runtime / "candidates.json"
        original = (cache.read_bytes(), self.notices())
        target = inbox / f"{notice_id}.json"
        protected = {path: path.read_bytes() for path in (stage, archive, target)}
        manifest = self.split_scope_catalog(offer["source_id"])
        for acknowledged, channel, withdraw in (
            (False, "stable", False),
            (True, "stable", False),
            (False, "beta", False),
            (True, "beta", True),
        ):
            with self.subTest(acknowledged=acknowledged, channel=channel):
                cache.write_bytes(original[0])
                self.save_notices(original[1])
                if acknowledged:
                    self.acknowledge(notice_id)
                previous = self.store.read()
                expected = self.notices()["notifications"]
                (saved,) = [row for row in expected if row["id"] == notice_id]
                self.assertEqual(saved["status"] == "acknowledged", acknowledged)
                self.assertEqual(saved["subject"]["scope"], "workplace")
                saved["subject"]["scope"] = "global"
                if channel == "beta":
                    self.source.write_text(json.dumps(manifest), encoding="utf-8")
                    if withdraw:
                        self.override_site(pin_version="9.0.0")
                        self.assertIn(
                            "CANDIDATES: 0", self.refresh("--install-pack", PACK_ID)
                        )
                    self.assertEqual(self.store.read(), previous)
                    self.override_site(channel=channel)
                    saved["channel"] = channel
                self.check_notice_recovery(offer["id"], expected, protected)
        self.verify_staged_pack(staged["id"])

    def test_targeted_refresh_remembers_a_replaced_or_withdrawn_channel(self) -> None:
        """Recover after an earlier scope change or a vanished release channel."""
        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        before, staged, stage, archive = self.refresh_fixture(legacy_scope="workplace")
        (offer,) = [
            row for row in before["candidates"] if row["site_id"] == BOOTSTRAP_SITE
        ]
        notice_id = f"notification-{offer['id']}"
        cache = self.runtime / "candidates.json"
        target = inbox / f"{notice_id}.json"
        protected = {path: path.read_bytes() for path in (stage, archive, target)}
        manifest = self.split_scope_catalog(offer["source_id"])
        release = manifest["subjects"][1]["versions"][0]
        artifact = release["artifacts"][0]
        compact = {
            "version": release["version"],
            "download_url": artifact["url"],
            "sha256": artifact["sha256"],
        }
        catalogs = {
            "withdraw": manifest,
            "normalized": {**manifest, "subjects": manifest["subjects"][1:]},
            "compact": {"channels": {"beta": {"versions": [compact]}}},
        }
        self.source.write_text(json.dumps(manifest), encoding="utf-8")
        options = ("--install-pack", PACK_ID)
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        original = (cache.read_bytes(), self.notices())
        for kind, catalog in catalogs.items():
            for acknowledged in (False, True):
                with self.subTest(catalog=kind, acknowledged=acknowledged):
                    cache.write_bytes(original[0])
                    self.save_notices(original[1])
                    if acknowledged:
                        self.acknowledge(notice_id)
                    expected = self.notices()["notifications"]
                    (saved,) = [row for row in expected if row["id"] == notice_id]
                    self.assertEqual(saved["subject"]["scope"], "global")
                    self.assertEqual(saved["channel"], "stable")
                    self.assertEqual(saved["status"] == "acknowledged", acknowledged)
                    saved["channel"] = "beta"
                    self.source.write_text(json.dumps(catalog), encoding="utf-8")
                    if kind == "withdraw":
                        self.override_site(pin_version="9.0.0")
                        self.assertIn("CANDIDATES: 0", self.refresh(*options))
                    self.override_site(channel="beta")
                    self.check_notice_recovery(offer["id"], expected, protected)
        self.verify_staged_pack(staged["id"])

    def test_targeted_refresh_retains_named_http_endpoints_on_stage(self) -> None:
        """Stage a cached and a refreshed HTTP offer using an in-memory response."""
        _, staged, _, _ = self.refresh_fixture()
        url = "https://updates.example.test/pack.zip/"
        manifest = json.loads(self.source.read_bytes())
        manifest["subjects"][0]["versions"][0]["artifacts"][0]["url"] = url
        self.source.write_text(json.dumps(manifest), encoding="utf-8")
        cache = self.runtime / "candidates.json"
        source = self.root / "optional-1.0.0.zip"
        script = textwrap.dedent("""
            import argparse
            import io
            import sys
            from pathlib import Path
            from unittest.mock import patch

            core, workplace, candidate, source, url = sys.argv[1:]
            sys.path[:0] = [str(Path(core) / name) for name in ("tools", "src")]
            import processforge as cli
            from processforge_core.maintenance import transfer

            args = argparse.Namespace(workplace=workplace, candidate=candidate, dry_run=False)
            with patch.object(transfer, "build_opener") as opener:
                fetch = opener.return_value.open
                fetch.return_value = io.BytesIO(Path(source).read_bytes())
                status = cli.command_update_stage(args)
                fetch.assert_called_once_with(url, timeout=30)
                sys.exit(status)
            """)
        for options in ((), ("--install-pack", PACK_ID)):
            with self.subTest(options=options):
                self.refresh(*options)
                data = json.loads(cache.read_bytes())
                (offer,) = [
                    row
                    for row in data["candidates"]
                    if row["site_id"] == BOOTSTRAP_SITE
                ]
                self.assertEqual(offer["download_url"], url)
                key = offer["id"]
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        script,
                        str(self.core),
                        str(self.workplace),
                        key,
                        str(source),
                        url,
                    ],
                    capture_output=True,
                    encoding="utf-8",
                    timeout=90,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SHA256: pass", result.stdout)
                directory = self.runtime / "staged" / key
                self.assertEqual(
                    (directory / "pack.zip").read_bytes(), source.read_bytes()
                )
                self.verify_staged_pack(key)
        files = [directory / name for name in ("pack.zip", "stage-record.yaml")]
        protected = {path: path.read_bytes() for path in files}
        for bad in ("https://updates.example.test/", "https://:443/pack.zip"):
            with self.subTest(url=bad):
                offer["download_url"] = bad
                cache.write_text(json.dumps(data), encoding="utf-8")
                output = self.command(
                    "update",
                    "stage",
                    "--workplace",
                    self.workplace,
                    "--candidate",
                    key,
                    expected=1,
                )
                self.assertIn("invalid remote artifact URL", output)
                self.assertEqual({path: path.read_bytes() for path in files}, protected)
        self.verify_staged_pack(staged["id"])

    def test_acknowledgement_survives_both_orders_of_publication(self) -> None:
        """Force a competing CLI commit between a real inbox read and save."""
        _, staged, stage, artifact = self.refresh_fixture()
        original = self.notices()
        notice_id = f"notification-{staged['id']}"
        by_id = {row["id"]: row for row in original["notifications"]}
        self.assertEqual(by_id[notice_id]["status"], "notified")
        self.publish_release("1.1.0")
        ack = ["notifications", "acknowledge", "--notification", notice_id]
        refresh = ["candidates", "refresh"]
        barrier = textwrap.dedent("""
            import json
            import subprocess
            import sys
            from pathlib import Path
            from unittest.mock import patch

            core, workplace, outer, nested, notice_id = sys.argv[1:]
            sys.path[:0] = [str(Path(core) / name) for name in ("tools", "src")]
            import processforge as cli
            from processforge_core.maintenance.notification_store import NotificationStore

            def command(encoded):
                return ["update", *json.loads(encoded), "--workplace", workplace]

            outcomes = []
            save = NotificationStore.save

            def paused(store, expected, document, **options):
                if not outcomes:
                    child = subprocess.run(
                        [sys.executable, str(Path(core) / "bin/pf.py"), *command(nested)],
                        capture_output=True, encoding="utf-8", timeout=90, check=True,
                    )
                    print(child.stdout)
                    state = store.read()
                    assert state.revision == expected.revision + 1
                    if "acknowledge" in command(nested):
                        notice, = [item for item in state.document["notifications"]
                                   if item["id"] == notice_id]
                        assert notice["status"] == "acknowledged"
                        assert notice["acknowledged_at"]
                        print("CONFIRMED:", notice["acknowledged_at"])
                won = save(store, expected, document, **options)
                outcomes.append(won)
                return won

            with patch.object(NotificationStore, "save", paused):
                code = cli.main(command(outer))
            print("COMMITS:", outcomes)
            sys.exit(code)
            """)
        for publish in (
            [*refresh, "--install-pack", PACK_ID],
            refresh,
            ["notifications", "create"],
        ):
            for outer, nested in ((publish, ack), (ack, publish)):
                with self.subTest(publish=publish, paused=outer):
                    # Restore the same pre-acknowledgement inbox for each ordering.
                    # The cache contains the new offer before standalone create.
                    self.save_notices(original)
                    saved = stage.read_bytes(), artifact.read_bytes()
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            barrier,
                            str(self.core),
                            str(self.workplace),
                            json.dumps(outer),
                            json.dumps(nested),
                            notice_id,
                        ],
                        capture_output=True,
                        encoding="utf-8",
                        timeout=150,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode, 0, result.stdout + result.stderr
                    )
                    self.assertIn("COMMITS: [False, True]", result.stdout)
                    self.assertIn(f"ACKNOWLEDGED: {notice_id}", result.stdout)
                    notices = self.notices()["notifications"]
                    (confirmed,) = [row for row in notices if row["id"] == notice_id]
                    self.assertEqual(confirmed["status"], "acknowledged")
                    self.assertTrue(confirmed["acknowledged_at"])
                    if nested == ack:
                        self.assertIn(
                            f"CONFIRMED: {confirmed['acknowledged_at']}", result.stdout
                        )
                    cache = json.loads((self.runtime / "candidates.json").read_bytes())
                    (offer,) = [
                        row
                        for row in cache["candidates"]
                        if row["site_id"] == BOOTSTRAP_SITE
                    ]
                    self.assertEqual(offer["available_version"], "1.1.0")
                    self.assertEqual(
                        sum(row["candidate_id"] == offer["id"] for row in notices), 1
                    )
                    self.assertEqual(saved, (stage.read_bytes(), artifact.read_bytes()))
                    self.verify_staged_pack(staged["id"])

    def test_notifications_create_preserves_acknowledged_targeted_offer(self) -> None:
        """An explicit rebuild must keep the acknowledged offer and candidate cache."""
        self.publish_release("1.1.0")
        self.assertIn("CANDIDATES: 1", self.refresh("--install-pack", PACK_ID))
        cache = self.runtime / "candidates.json"
        before = cache.read_bytes()
        (notice,) = self.notices()["notifications"]
        self.acknowledge(notice["id"])
        (saved,) = self.notices()["notifications"]
        self.assertEqual(saved["status"], "acknowledged")
        self.assertIn(
            "NOTIFICATIONS: 1",
            self.command(
                "update", "notifications", "create", "--workplace", self.workplace
            ),
        )
        self.assertEqual(self.notices()["notifications"], [saved])
        self.assertEqual(cache.read_bytes(), before)

    def test_targeted_refresh_reports_unavailable_or_rejected_manifest(self) -> None:
        """Keep the saved cache when a selected source or manifest fails."""
        _, staged, stage, artifact = self.refresh_fixture()
        paths = (
            self.runtime / "candidates.json",
            stage,
            artifact,
        )
        snapshots = [path.read_bytes() for path in paths]
        original = self.store.read()
        valid = json.loads(self.source.read_bytes())
        invalid_url = json.loads(self.source.read_bytes())
        invalid_url["subjects"][0]["versions"][0]["artifacts"][0]["url"] = {"bad": 1}
        relative = json.loads(self.source.read_bytes())
        replacement = relative["subjects"][0]["versions"][0]
        replacement["version"] = "1.0.1"
        replacement["artifacts"][0]["url"] = "."
        bad_path = {
            "version": "1.0.1",
            "sha256": replacement["artifacts"][0]["sha256"],
            "download_url": ". ",
        }
        compact = {"channels": {"stable": {"versions": [bad_path]}}}
        decoded = json.loads(self.source.read_bytes())
        decoded_release = decoded["subjects"][0]["versions"][0]
        decoded_release["version"] = "1.0.1"
        decoded_release["artifacts"][0]["url"] = "file:///folder/%2e%2e"
        bad_remote = []
        for url in (
            "https://:443/pack.zip",
            "https://updates.example.test:65536/pack.zip",
            "https://updates.example.test:bad/pack.zip",
            "https://updates.example.test/",
        ):
            remote = json.loads(self.source.read_bytes())
            remote_release = remote["subjects"][0]["versions"][0]
            remote_release["version"] = "1.0.1"
            remote_release["artifacts"][0]["url"] = url
            entry = {**bad_path, "download_url": url}
            channel = {"channels": {"stable": {"versions": [entry]}}}
            for catalog in (remote, channel):
                bad_remote.append((json.dumps(catalog), "invalid artifact URL"))
        invalid_channels = json.loads(self.source.read_bytes())
        invalid_channels["subjects"][0]["versions"][0]["channels"] = [None]
        missing_version = json.loads(self.source.read_bytes())
        release = missing_version["subjects"][0]["versions"][0]
        release["channels"] = ["beta"]
        del release["version"]
        invalid_hash = json.loads(self.source.read_bytes())
        invalid_hash["subjects"][0]["versions"][0]["artifacts"][0]["sha256"] = "invalid"
        empty = {**valid, "subjects": [{**valid["subjects"][0], "versions": []}]}
        for payload, reason in (
            (None, "manifest fetch failed"),
            ("{}", "manifest empty"),
            ("{invalid", "manifest rejected"),
            (json.dumps({"unrelated": True}), "manifest rejected"),
            ('{"channels": {}}', "invalid release catalog"),
            ('{"channels": {"beta": false}}', "invalid release catalog"),
            (json.dumps(invalid_url), "invalid release list"),
            (json.dumps(relative), "invalid artifact URL"),
            (json.dumps(compact), "invalid artifact URL"),
            (json.dumps(decoded), "invalid artifact URL"),
            *bad_remote,
            (json.dumps(invalid_channels), "invalid release list"),
            (json.dumps(missing_version), "invalid release list"),
            (json.dumps(invalid_hash), "SHA-256 must be 64 hex characters"),
            (json.dumps({**empty, "schema_version": "invalid"}), "manifest rejected"),
            (json.dumps({**valid, "schema_version": 2}), "manifest rejected"),
            (json.dumps({**empty, "schema_version": True}), "manifest rejected"),
            (json.dumps({**empty, "product": {}}), "manifest rejected"),
            (json.dumps({**empty, "generated_at": ""}), "manifest rejected"),
            (json.dumps({"subjects": empty["subjects"]}), "manifest rejected"),
            (
                '{"schema_version": 2, "channels": {"stable": {"versions": []}}}',
                "unsupported schema version",
            ),
            (
                json.dumps(
                    {
                        **valid,
                        "subjects": [
                            {**valid["subjects"][0], "type": "knowledge_package"}
                        ],
                    }
                ),
                "subject mismatch",
            ),
        ):
            with self.subTest(reason=reason):
                if payload is None:
                    self.source.unlink()
                else:
                    self.source.write_text(payload, encoding="utf-8")
                output = self.refresh("--install-pack", PACK_ID, expected=1)
                self.assertIn("FAIL: official process pack:", output)
                self.assertIn(reason, output)
                self.assertEqual(snapshots, [path.read_bytes() for path in paths])
                self.assertEqual(self.store.read(), original)
        registry_path = self.workplace / "registries/update-sources.yaml"
        registry = yaml.safe_load(registry_path.read_bytes())
        registry["sources"][0]["enabled"] = False
        registry_path.write_text(yaml.safe_dump(registry), encoding="utf-8")
        self.assertIn(
            "official_pack_requires_one_enabled_bootstrap_source",
            self.refresh("--install-pack", PACK_ID, expected=1),
        )
        self.assertEqual(snapshots, [path.read_bytes() for path in paths])
        self.assertEqual(self.store.read(), original)
        self.verify_staged_pack(staged["id"])

    def test_targeted_refresh_accepts_empty_catalog_and_channel_format(self) -> None:
        """A valid empty response may retire the selected pack's old offer."""
        self.publish_release("1.0.0")
        manifest = json.loads(self.source.read_bytes())
        cache = self.runtime / "candidates.json"
        manifest["subjects"][0]["versions"] = []
        channel: dict[str, Any] = {"channels": {"stable": {"versions": []}}}
        for empty in (manifest, channel):
            with self.subTest(layout=sorted(empty)):
                self.publish_release("1.0.0")
                self.assertIn("CANDIDATES: 1", self.refresh("--install-pack", PACK_ID))
                self.source.write_text(json.dumps(empty), encoding="utf-8")
                self.assertIn("CANDIDATES: 0", self.refresh("--install-pack", PACK_ID))
                self.assertEqual(json.loads(cache.read_bytes())["candidates"], [])

    def local_channel_catalog(self) -> dict[str, Any]:
        """Publish the same local release on two independently editable channels."""
        self.publish_release("1.0.0", archive_name="pack.zip")
        archive = self.workplace / "pack.zip"
        shutil.copyfile(self.root / "pack.zip", archive)
        release = {
            "version": "1.0.0",
            "download_url": archive.name,
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        }
        catalog = {
            "channels": {
                key: {"versions": [release.copy()]} for key in ("stable", "beta")
            }
        }
        self.source.write_text(json.dumps(catalog), encoding="utf-8")
        return catalog

    def test_targeted_refresh_allows_local_archive_in_channel_catalog(self) -> None:
        """A recorded offer survives removal of its old channel version."""
        catalog = self.local_channel_catalog()
        self.assertIn("CANDIDATES: 1", self.refresh("--install-pack", PACK_ID))
        cache = json.loads((self.runtime / "candidates.json").read_bytes())
        (offer,) = cache["candidates"]
        self.assertEqual(offer["download_url"], "pack.zip")
        output = self.command(
            "update", "stage", "--workplace", self.workplace, "--candidate", offer["id"]
        )
        self.assertIn("SHA256: pass", output)
        self.verify_staged_pack(offer["id"])

        # Model a completed cache switch followed by a notification write failure.
        original = self.notices()
        (notice,) = original["notifications"]
        self.override_site(channel="beta")
        options = ("--install-pack", PACK_ID)
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        switched = json.loads((self.runtime / "candidates.json").read_bytes())
        self.assertIn(BOOTSTRAP_SITE, switched["notification_origins"])
        for version in ("1.0.0", "2.0.0"):
            with self.subTest(stable_version=version):
                self.save_notices(original)
                catalog["channels"]["stable"]["versions"][0]["version"] = version
                self.source.write_text(json.dumps(catalog), encoding="utf-8")
                self.assertIn("CANDIDATES: 1", self.refresh(*options))
                self.assertEqual(
                    self.notices()["notifications"],
                    [{**notice, "channel": "beta"}],
                )
                self.verify_staged_pack(offer["id"])

    def test_legacy_channel_catalog_requires_the_exact_release(self) -> None:
        """A cache with no origin needs proof from the same catalog version."""
        catalog = self.local_channel_catalog()
        self.override_site(channel="beta")
        options = ("--install-pack", PACK_ID)
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        cache = json.loads((self.runtime / "candidates.json").read_bytes())
        self.assertNotIn("notification_origins", cache)
        (offer,) = cache["candidates"]
        self.assertEqual(offer["channel"], "beta")

        document = self.notices()
        (notice,) = document["notifications"]
        document["notifications"] = [{**notice, "channel": "stable"}]
        self.save_notices(document)
        original = self.store.read()
        inbox = self.workplace / "director/inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        target = inbox / f"{notice['id']}.json"
        target.unlink(missing_ok=True)

        stable = catalog["channels"]["stable"]["versions"][0]
        stable["version"] = "2.0.0"
        self.source.write_text(json.dumps(catalog), encoding="utf-8")
        self.assertIn("notifications are invalid", self.refresh(*options, expected=1))
        self.assertEqual(self.store.read(), original)
        self.assertFalse(target.exists())

        stable["version"] = "1.0.0"
        self.source.write_text(json.dumps(catalog), encoding="utf-8")
        self.assertIn("CANDIDATES: 1", self.refresh(*options))
        self.assertEqual(self.notices()["notifications"], [notice])
        self.assertEqual(json.loads(target.read_bytes()), notice)

    def test_targeted_refresh_distinguishes_no_offer_and_damaged_cache(self) -> None:
        """Withdraw only the selected site's offer after a valid empty result."""
        before, staged, stage, artifact = self.refresh_fixture()
        cache = self.runtime / "candidates.json"
        original = self.store.read()
        protected = (stage, artifact)
        snapshots = [path.read_bytes() for path in protected]
        options = ("--install-pack", PACK_ID)
        for damaged in (
            b"{broken",
            b'{"schema_version": 1, "candidates": null}',
            json.dumps({**before, "candidates": [{"id": staged["id"]}]}).encode(),
        ):
            with self.subTest(damaged=damaged):
                cache.write_bytes(damaged)
                self.assertIn(
                    "candidate cache is invalid", self.refresh(*options, expected=1)
                )
                self.assertEqual(cache.read_bytes(), damaged)
                self.assertEqual(snapshots, [path.read_bytes() for path in protected])
                self.assertEqual(self.store.read(), original)
        cache.write_text(json.dumps(before), encoding="utf-8")
        overrides = self.workplace / "registries/update-site-overrides.yaml"
        original_overrides = overrides.read_bytes()
        self.override_site(pin_version="9.0.0")
        self.assertIn("CANDIDATES: 0", self.refresh(*options))
        self.assertEqual(
            json.loads(cache.read_bytes())["conflicts"],
            [
                *before["conflicts"],
                {
                    "site_id": BOOTSTRAP_SITE,
                    "reason": "candidate 1.0.0 blocked by pin_version 9.0.0",
                },
            ],
        )
        overrides.write_bytes(original_overrides)
        release = json.loads(self.source.read_bytes())
        release["subjects"][0]["versions"][0]["channels"] = ["beta"]
        self.source.write_text(json.dumps(release), encoding="utf-8")
        self.assertIn("CANDIDATES: 0", self.refresh(*options))
        after = json.loads(cache.read_bytes())
        self.assertEqual(
            after["candidates"],
            [row for row in before["candidates"] if row["site_id"] != BOOTSTRAP_SITE],
        )
        self.assertEqual(after["conflicts"], before["conflicts"])
        self.assertEqual(snapshots, [path.read_bytes() for path in protected])
        self.assertEqual(self.store.read(), original)
        self.verify_staged_pack(staged["id"])

        (self.workplace / "packages/knowledge.yaml").unlink()
        self.assertIn("CANDIDATES: 2", self.refresh())
        rebuilt = json.loads(cache.read_bytes())
        self.assertEqual(
            {row["subject"]["type"] for row in rebuilt["candidates"]},
            {"process_package"},
        )
        self.assertEqual(len(rebuilt["conflicts"]), 1)

    def check_refresh_failure(self, name: str, reason: str) -> None:
        """Check the refresh CLI when a specific publication operation fails."""
        script = textwrap.dedent("""
            import argparse
            import errno
            import os
            import sys
            import time
            from contextlib import ExitStack
            from pathlib import Path
            from unittest.mock import patch

            core, workplace, pack, failing_name = sys.argv[1:]
            sys.path[:0] = [str(Path(core) / name) for name in ('tools', 'src')]
            import processforge as cli
            from processforge_core.maintenance.notification_store import NotificationStore
            from processforge_core.runtime import execution_admission

            replace = os.replace
            wait_lock = execution_admission.wait_registry_file_lock

            def failing_replace(source, target):
                if Path(target).name == failing_name:
                    print("INJECTED: replace")
                    raise OSError(errno.ENOSPC, "fixture full disk")
                return replace(source, target)

            def fail_inbox(*args, **kwargs):
                print("INJECTED: notification SQL write")
                raise OSError(errno.ENOSPC, "fixture full disk")

            def short_wait(path, *, deadline):
                return wait_lock(path, deadline=min(deadline, time.monotonic() + 0.1))

            args = argparse.Namespace(workplace=workplace, install_pack=pack,
                                      channel="stable", dry_run=False)
            with ExitStack() as stack:
                if failing_name == "lock":
                    cache = Path(workplace) / "runtime/update/candidates.json"
                    stack.enter_context(execution_admission.registry_file_lock(cache))
                    stack.enter_context(
                        patch.object(execution_admission, "wait_registry_file_lock", short_wait)
                    )
                    print("INJECTED: cache guard contention")
                elif failing_name == "notifications":
                    stack.enter_context(patch.object(NotificationStore, "save", fail_inbox))
                else:
                    stack.enter_context(patch.object(os, "replace", failing_replace))
                sys.exit(cli.command_update_candidates_refresh(args))
            """)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(self.core),
                str(self.workplace),
                PACK_ID,
                name,
            ],
            capture_output=True,
            encoding="utf-8",
            timeout=90,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stdout)
        self.assertEqual(result.stdout.count("INJECTED:"), 1)
        self.assertEqual(list(self.runtime.glob(".*.tmp")), [])

    def test_targeted_refresh_reports_publication_and_notification_failures(
        self,
    ) -> None:
        """Distinguish lock, cache switch and notification failures."""
        _, staged, stage, artifact = self.refresh_fixture()
        self.publish_release("1.1.0")
        cache = self.runtime / "candidates.json"
        before = cache.read_bytes()
        original = self.store.read()
        protected = (stage, artifact)
        snapshots = [path.read_bytes() for path in protected]
        if sys.platform == "win32":
            # A native Python reader holds the old file without FILE_SHARE_DELETE.
            with cache.open("rb") as held:
                output = self.refresh("--install-pack", PACK_ID, expected=1)
                self.assertIn("candidate cache publication failed", output)
                self.assertEqual(held.read(), before)
            self.assertEqual(cache.read_bytes(), before)
            self.assertEqual(snapshots, [path.read_bytes() for path in protected])
            self.assertEqual(self.store.read(), original)
        for name, reason in (
            ("lock", "candidate cache lock: registry_lock_timeout"),
            (cache.name, "candidate cache publication failed"),
            (
                "notifications",
                "candidate cache published, update notifications failed",
            ),
        ):
            with self.subTest(name=name):
                self.check_refresh_failure(name, reason)
                self.assertEqual(snapshots, [path.read_bytes() for path in protected])
                self.assertEqual(self.store.read(), original)
                if name != "notifications":
                    self.assertEqual(cache.read_bytes(), before)
        (updated,) = [
            row
            for row in json.loads(cache.read_bytes())["candidates"]
            if row["site_id"] == BOOTSTRAP_SITE
        ]
        self.assertEqual(updated["available_version"], "1.1.0")
        self.verify_staged_pack(staged["id"])
        self.refresh("--install-pack", PACK_ID)
        self.assertEqual(
            sum(
                row["candidate_id"] == updated["id"]
                for row in self.notices()["notifications"]
            ),
            1,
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
