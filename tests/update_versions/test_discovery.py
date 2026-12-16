"""Exercise update discovery through the public ProcessForge CLI."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tools.update_smoke_helpers import (
    disable_distribution_updates,
    make_package_zip,
    require_ok,
    run_pf,
    sha256,
    write_json,
    write_yaml,
)

ROOT = Path(__file__).resolve().parents[2]
SUBJECT_ID = "acme.software-processes"
SUBJECT_TYPE = "process_package"
SOURCE_ID = "acme-main"
SITE_ID = f"{SUBJECT_TYPE}:{SUBJECT_ID}:{SOURCE_ID}"
MANIFEST = Path("updates/manifest.json")
CHANGELOG = Path("updates/CHANGELOG.md")
DERIVED_SITES = Path("runtime/update/installed-update-sites.json")
CANDIDATES = Path("runtime/update/candidates.json")
NOTIFICATIONS = Path("runtime/pf-runtime-host/registry.sqlite3")
INBOX_ENTRY = Path("director/inbox/existing.txt")


def _make_workplace(
    workplace: Path,
    *,
    source_policy: Mapping[str, str | bool] | None = None,
    installed_policy: Mapping[str, str | bool] | None = None,
    channel: str = "stable",
) -> None:
    disable_distribution_updates(workplace)
    install_path = f"packages/{SUBJECT_ID}"
    policy = {
        "notify_operator": True,
        "notify_director_inbox": True,
        "install_path": install_path,
        **(source_policy or {}),
    }
    local_policy = {"mode": "manual", **(installed_policy or {})}
    source_settings = "\n".join(
        f"      {key}: {json.dumps(value)}" for key, value in policy.items()
    )
    installed_settings = "\n".join(
        f"      {key}: {json.dumps(value)}" for key, value in local_policy.items()
    )
    write_yaml(
        workplace / install_path / "package.yaml",
        f"""
id: {SUBJECT_ID}
type: {SUBJECT_TYPE}
version: 1.0.0
update_sites:
  - id: {SOURCE_ID}
    enabled: true
    manifest_url: "{(workplace / MANIFEST).as_uri()}"
    changelog_url: "{(workplace / CHANGELOG).as_uri()}"
    channel: {channel}
    trust:
      require_https: false
      require_sha256: true
      allow_unsigned: true
      signature_required: false
    policy:
{source_settings}
""",
    )
    write_yaml(
        workplace / "registries" / "installed-subjects.yaml",
        f"""
schema_version: 1
subjects:
  - id: {SUBJECT_ID}
    type: {SUBJECT_TYPE}
    scope: global
    version: 1.0.0
    install_path: {install_path}
    update_policy:
{installed_settings}
""",
    )
    write_yaml(workplace / CHANGELOG, "# Fixture changelog")
    write_yaml(workplace / INBOX_ENTRY, "Existing director inbox entry.")


def _release(
    workplace: Path, version: str, *, subject_id: str = SUBJECT_ID
) -> dict[str, str]:
    artifact = workplace / "updates" / f"{subject_id}-{version}.zip"
    digest = make_package_zip(
        artifact, subject_id=subject_id, subject_type=SUBJECT_TYPE, version=version
    )
    return {"version": version, "download_url": artifact.as_uri(), "sha256": digest}


def _subject_release(
    workplace: Path, subject_id: str, version: str, channel: str
) -> dict[str, Any]:
    release = _release(workplace, version, subject_id=subject_id)
    return {
        "version": version,
        "channels": [channel],
        "artifacts": [{"url": release["download_url"], "sha256": release["sha256"]}],
    }


def _write_stable_manifest(workplace: Path, *releases: dict[str, Any]) -> None:
    write_json(
        workplace / MANIFEST,
        {
            "schema_version": 1,
            "kind": "processforge.update_manifest",
            "subject": {"id": SUBJECT_ID, "type": SUBJECT_TYPE},
            "channels": {"stable": {"versions": list(releases)}},
        },
    )


def _file_hashes(workplace: Path) -> dict[str, str]:
    return {
        path.relative_to(workplace).as_posix(): sha256(path)
        for path in workplace.rglob("*")
        if path.is_file()
    }


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class UpdateCandidateDiscoveryTests(unittest.TestCase):
    """Exercise discovery with the installed subject's release policy."""

    def _workplace(self) -> Path:
        directory = tempfile.TemporaryDirectory(prefix="pf-update-discovery-")
        self.addCleanup(directory.cleanup)
        return Path(directory.name).resolve()

    def _refresh(self, workplace: Path, *, dry_run: bool) -> str:
        command = [
            sys.executable,
            "-B",
            "bin/pf.py",
            "update",
            "candidates",
            "refresh",
            "--workplace",
            str(workplace),
            "--channel",
            "stable",
        ]
        if dry_run:
            command.append("--dry-run")
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertEqual(result.stderr, "")
        return result.stdout

    def _dry_run(self, workplace: Path) -> dict[str, Any]:
        before = _file_hashes(workplace)
        stdout = self._refresh(workplace, dry_run=True)
        self.assertEqual(_file_hashes(workplace), before)
        payload = json.loads(stdout)
        self.assertEqual(
            set(payload),
            {"schema_version", "generated_at", "channel", "candidates", "conflicts"},
        )
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["channel"], "stable")
        self.assertIsInstance(payload["generated_at"], str)
        return payload

    def _candidate(
        self, payload: dict[str, Any], version: str, *, channel: str = "stable"
    ) -> dict[str, Any]:
        self.assertEqual(payload["conflicts"], [])
        self.assertEqual(len(payload["candidates"]), 1)
        candidate = payload["candidates"][0]
        self.assertEqual(candidate["site_id"], SITE_ID)
        self.assertEqual(candidate["source_id"], SOURCE_ID)
        self.assertEqual(
            candidate["subject"],
            {"id": SUBJECT_ID, "type": SUBJECT_TYPE, "scope": "global"},
        )
        self.assertEqual(candidate["installed_version"], "1.0.0")
        self.assertEqual(candidate["available_version"], version)
        self.assertEqual(candidate["channel"], channel)
        return candidate

    def test_uses_highest_release_allowed_by_policy(self) -> None:
        """Choose the highest release permitted by each source policy."""
        scenarios: tuple[
            tuple[
                str, Mapping[str, str | bool], tuple[str, ...], str | None, str | None
            ],
            ...,
        ] = (
            ("major", {"allow_major": False}, ("1.1.0", "2.0.0"), "1.1.0", None),
            ("pin", {"pin_version": "1.1.0"}, ("1.1.0", "2.0.0"), "1.1.0", None),
            (
                "matching-pin-blocked-by-major",
                {"pin_version": "2.0.0", "allow_major": False},
                ("1.1.0", "2.0.0"),
                None,
                "candidate 2.0.0 blocked by allow_major=false",
            ),
            (
                "pin-conflict-takes-precedence",
                {"pin_version": "1.9.0", "allow_major": False},
                ("1.1.0", "2.0.0"),
                None,
                "candidate 2.0.0 blocked by pin_version 1.9.0",
            ),
            (
                "no-newer-release",
                {"pin_version": "1.9.0", "allow_major": False},
                ("0.9.0", "1.0.0"),
                None,
                None,
            ),
        )
        for label, policy, releases, expected_version, reason in scenarios:
            with self.subTest(scenario=label):
                workplace = self._workplace()
                _make_workplace(workplace, source_policy=policy)
                _write_stable_manifest(
                    workplace, *(_release(workplace, version) for version in releases)
                )
                payload = self._dry_run(workplace)
                if expected_version:
                    self._candidate(payload, expected_version)
                else:
                    self.assertEqual(payload["candidates"], [])
                    expected_conflicts = (
                        [{"site_id": SITE_ID, "reason": reason}] if reason else []
                    )
                    self.assertEqual(payload["conflicts"], expected_conflicts)

    def test_strict_semver_on_mixed_channel_and_legacy_cache(self) -> None:
        """Reject invalid SemVer in mixed feeds and legacy caches."""
        workplace = self._workplace()
        _make_workplace(workplace, source_policy={"allow_major": False})
        _write_stable_manifest(
            workplace, _release(workplace, "rolling-2026"), _release(workplace, "1.1.0")
        )
        self._candidate(self._dry_run(workplace), "1.1.0")
        self._refresh(workplace, dry_run=False)
        cache = _read_json(workplace / CANDIDATES)
        candidate = cache["candidates"][0]
        candidate["available_version"] = "rolling-2026"
        write_json(workplace / CANDIDATES, cache)
        staged = run_pf(
            "update",
            "stage",
            "--candidate",
            candidate["id"],
            "--workplace",
            str(workplace),
        )
        self.assertNotEqual(staged.returncode, 0)
        self.assertIn("SemVer 2.0.0", staged.stdout)
        self.assertFalse(
            (workplace / "runtime/update/staged" / candidate["id"]).exists()
        )

    def test_previously_staged_invalid_release_cannot_verify_or_apply(self) -> None:
        """Refuse verification and apply for an invalid staged version."""
        workplace = self._workplace()
        _make_workplace(workplace)
        _write_stable_manifest(workplace, _release(workplace, "1.1.0"))
        self._refresh(workplace, dry_run=False)
        cache = _read_json(workplace / CANDIDATES)
        candidate = cache["candidates"][0]
        scope = ("--candidate", candidate["id"], "--workplace", str(workplace))
        require_ok(run_pf("update", "stage", *scope))
        candidate["available_version"] = "release-b"
        write_json(workplace / CANDIDATES, cache)
        registry = workplace / "registries/installed-subjects.yaml"
        installed = registry.read_bytes()
        for command in (("verify",), ("apply", "--confirm")):
            result = run_pf("update", *command, *scope)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SemVer 2.0.0", result.stdout)
            self.assertEqual(registry.read_bytes(), installed)

    def test_invalid_installed_version_and_pin_report_a_conflict(self) -> None:
        """Report conflicts for invalid installed versions and pins."""
        for bad_installed in (False, True):
            with self.subTest(bad_installed=bad_installed):
                workplace = self._workplace()
                _make_workplace(
                    workplace,
                    source_policy={} if bad_installed else {"pin_version": "release-b"},
                )
                if bad_installed:
                    registry = workplace / "registries/installed-subjects.yaml"
                    registry.write_text(
                        registry.read_text(encoding="utf-8").replace(
                            "version: 1.0.0", "version: release-a"
                        ),
                        encoding="utf-8",
                    )
                _write_stable_manifest(workplace, _release(workplace, "1.1.0"))
                report = self._dry_run(workplace)
                self.assertEqual(report["candidates"], [])
                expected = "installed version" if bad_installed else "pin_version"
                self.assertIn(expected, report["conflicts"][0]["reason"])

    def test_installed_policy_overrides_source_policy(self) -> None:
        """Prefer installed-subject update policy over source defaults."""
        workplace = self._workplace()
        _make_workplace(
            workplace,
            source_policy={"allow_major": False},
            installed_policy={"allow_major": True},
        )
        _write_stable_manifest(
            workplace, _release(workplace, "1.1.0"), _release(workplace, "2.0.0")
        )
        candidate = self._candidate(self._dry_run(workplace), "2.0.0")
        self.assertIs(candidate["update_policy"]["allow_major"], True)

    def test_source_channel_and_subject_filter_manifest_versions(self) -> None:
        """Filter feed records by subject and the configured channel."""
        workplace = self._workplace()
        _make_workplace(workplace, channel="beta")
        other_id = "acme.other-package"
        write_json(
            workplace / MANIFEST,
            {
                "schema_version": 1,
                "kind": "processforge.update_manifest",
                "subjects": [
                    {
                        "id": other_id,
                        "type": SUBJECT_TYPE,
                        "versions": [
                            _subject_release(workplace, other_id, "3.0.0", "beta")
                        ],
                    },
                    {
                        "id": SUBJECT_ID,
                        "type": SUBJECT_TYPE,
                        "versions": [
                            _subject_release(workplace, SUBJECT_ID, "1.1.0", "beta"),
                            _subject_release(workplace, SUBJECT_ID, "2.0.0", "stable"),
                        ],
                    },
                ],
            },
        )
        self._candidate(self._dry_run(workplace), "1.1.0", channel="beta")

    def test_missing_local_manifest_reports_site_conflict(self) -> None:
        """Expose an absent local manifest as a site conflict."""
        workplace = self._workplace()
        _make_workplace(workplace)
        payload = self._dry_run(workplace)
        self.assertEqual(payload["candidates"], [])
        self.assertEqual(len(payload["conflicts"]), 1)
        conflict = payload["conflicts"][0]
        self.assertEqual(set(conflict), {"site_id", "reason"})
        self.assertEqual(conflict["site_id"], SITE_ID)
        self.assertRegex(conflict["reason"], r"(?i)manifest|no such file|not found")

    def test_missing_required_hash_leaves_candidate_visible(self) -> None:
        """Keep a release visible when its required hash is absent."""
        workplace = self._workplace()
        _make_workplace(workplace)
        release = _release(workplace, "1.1.0")
        del release["sha256"]
        _write_stable_manifest(workplace, release)
        candidate = self._candidate(self._dry_run(workplace), "1.1.0")
        self.assertEqual(candidate["download_url"], release["download_url"])
        self.assertIsNone(candidate["sha256"])
        self.assertIsNone(candidate["artifact_sha256"])
        self.assertEqual(candidate["status"], "missing_required_hash")
        self.assertIs(candidate["installable"], False)
        self.assertEqual(candidate["reason"], "sha256 required before stage/apply")

    def test_refresh_persists_derived_sites_cache_and_notifications(self) -> None:
        """Persist derived sites, candidates and notifications after refresh."""
        workplace = self._workplace()
        _make_workplace(workplace)
        release = {
            **_release(workplace, "1.1.0"),
            "breaking": True,
            "migration_required": True,
        }
        _write_stable_manifest(workplace, release)
        expected = self._dry_run(workplace)
        candidate = self._candidate(expected, "1.1.0")
        self.assertEqual(candidate["status"], "available")
        self.assertIs(candidate["installable"], True)
        self.assertEqual(candidate["sha256"], release["sha256"])

        before = _file_hashes(workplace)
        stdout = self._refresh(workplace, dry_run=False)
        self.assertEqual(
            stdout.splitlines(),
            [
                "CANDIDATES: 1",
                f"TARGET: {CANDIDATES.as_posix()}",
                f"NOTIFICATIONS: {NOTIFICATIONS.as_posix()}",
            ],
        )
        cache = _read_json(workplace / CANDIDATES)
        self.assertIsInstance(cache["generated_at"], str)
        self.assertEqual({**cache, "generated_at": expected["generated_at"]}, expected)

        after = _file_hashes(workplace)
        derived_sites = _read_json(workplace / DERIVED_SITES)["sites"]
        self.assertEqual(len(derived_sites), 2)
        (site,) = [entry for entry in derived_sites if entry["enabled"]]
        self.assertEqual(site["site_id"], SITE_ID)
        self.assertIs(site["enabled"], True)
        self.assertEqual(
            site["source"]["manifest_url"], (workplace / MANIFEST).as_uri()
        )

        self.assertNotIn(NOTIFICATIONS.as_posix(), before)
        self.assertIn(NOTIFICATIONS.as_posix(), after)
        self.assertNotIn("runtime/update/notifications.json", after)
        listed = require_ok(
            run_pf(
                "update",
                "notifications",
                "list",
                "--workplace",
                str(workplace),
                "--json",
            )
        )
        notifications = json.loads(listed)["notifications"]
        self.assertEqual(_file_hashes(workplace), after)
        self.assertEqual(len(notifications), 1)
        notification = notifications[0]
        self.assertEqual(notification["candidate_id"], candidate["id"])
        self.assertEqual(notification["available_version"], "1.1.0")
        self.assertEqual(after[INBOX_ENTRY.as_posix()], before[INBOX_ENTRY.as_posix()])
        director_entries = [
            _read_json(workplace / name)
            for name in (after.keys() - before.keys())
            if name.startswith("director/inbox/")
        ]
        self.assertEqual(director_entries, [notification])
