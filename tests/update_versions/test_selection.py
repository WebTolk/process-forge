"""Regressions for update precedence through the existing public policy."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from processforge_core.common.release_identity import release_key  # noqa: E402
from processforge_core.maintenance.versions import UpdateVersionSelectionPolicy  # noqa: E402
from processforge_core.resources.versioning import ResourceVersionPolicy  # noqa: E402


@pytest.mark.parametrize(
    ("available", "installed", "expected"),
    [
        ("1.3.0-alpha1", "1.2.0", True),
        ("1.3.0-alpha2", "1.3.0-alpha1", True),
        ("1.3.0", "1.3.0-alpha1", True),
        ("1.3.0-alpha1", "1.3.0", False),
        ("1.3.0-alpha.10", "1.3.0-alpha.2", True),
        ("1.3.0-alpha.beta", "1.3.0-alpha.10", True),
        ("1.3.0-alpha.1", "1.3.0-alpha", True),
        ("1.3.0-alpha10", "1.3.0-alpha2", False),
        ("1.3.0+build2", "1.3.0+build1", False),
        ("1.3.0-alpha1+build2", "1.3.0-alpha1+build1", False),
        ("1.3.0-alpha2+build", "1.3.0-alpha1", True),
        ("1.3.0--", "1.2.0", True),
        ("1.3.0-alpha1", None, True),
    ],
)
def test_selects_only_newer_precedence(
    available: str, installed: str | None, expected: bool
) -> None:
    """Select candidates with precedence above the installed version."""
    record: dict[str, Any] = {"version": available, "download_url": "unchanged"}
    selected, warnings = UpdateVersionSelectionPolicy().select([record], installed)
    assert (selected is record) is expected
    assert warnings == []


def test_greatest_precedence_is_independent_of_manifest_order() -> None:
    """Select the greatest version regardless of manifest order."""
    records = [
        {"version": "1.3.0"},
        {"version": "1.3.0-alpha2"},
        {"version": "1.3.0-alpha1"},
    ]
    policy = UpdateVersionSelectionPolicy()
    for versions in (records, list(reversed(records))):
        selected, warnings = policy.select(versions, "1.2.0")
        assert selected is records[0]
        assert warnings == []


def test_semver_precedence_sequence() -> None:
    """Check the order of SemVer prereleases and final releases."""
    sequence = [
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
    ]
    policy = UpdateVersionSelectionPolicy()
    for installed, available in zip(sequence, sequence[1:]):
        selected, warnings = policy.select([{"version": available}], installed)
        assert selected == {"version": available}
        assert warnings == []


def test_resource_constraints_keep_their_own_version_rules() -> None:
    """Preserve resource version equivalence for prerelease labels."""
    resources = ResourceVersionPolicy()
    assert resources.key("1.3.0-alpha1") == resources.key("1.3.0-alpha2")
    assert resources.is_newer("1.3.0", "1.3.0-alpha1") == (False, None)


def test_channel_filter_still_precedes_version_selection() -> None:
    """Apply channel admission before comparing release versions."""
    policy = UpdateVersionSelectionPolicy()
    manifest: dict[str, Any] = {
        "subjects": [
            {
                "id": "processforge",
                "versions": [
                    {"version": "1.3.0-alpha2", "channels": ["alpha"]},
                    {"version": "1.2.0", "channels": ["stable"]},
                ],
            }
        ]
    }
    site: dict[str, Any] = {
        "subject": {"id": "processforge", "type": "core"},
        "source": {"id": "file-test", "provider": "file"},
    }
    assert policy.select(policy.normalize(manifest, site, "stable"), "1.2.0") == (
        None,
        [],
    )
    selected, warnings = policy.select(
        policy.normalize(manifest, site, "alpha"), "1.3.0-alpha1"
    )
    assert selected is not None and selected["version"] == "1.3.0-alpha2"
    assert warnings == []


@pytest.mark.parametrize(
    ("pin_version", "allow_major", "expected_version", "expected_conflict"),
    [
        (None, True, "2.0.0", None),
        (None, False, "1.1.0", None),
        ("1.1.0", True, "1.1.0", None),
        ("1.1.0", False, "1.1.0", None),
        ("", True, "2.0.0", None),
        (" \t ", True, None, "pin_version is not valid SemVer 2.0.0"),
        (" 1.1.0 ", True, None, "pin_version is not valid SemVer 2.0.0"),
        ("2.0.0", False, None, "candidate 2.0.0 blocked by allow_major=false"),
        ("1.9.0", False, None, "candidate 2.0.0 blocked by pin_version 1.9.0"),
    ],
)
def test_select_admissible_applies_policy_to_newer_releases(
    pin_version: str | None,
    allow_major: bool,
    expected_version: str | None,
    expected_conflict: str | None,
) -> None:
    """Apply major-version policy to otherwise newer releases."""
    records = [{"version": "2.0.0"}, {"version": "1.1.0"}]
    selected, warnings, conflict = UpdateVersionSelectionPolicy().select_admissible(
        records, "1.0.0", pin_version=pin_version, allow_major=allow_major
    )
    assert (selected["version"] if selected is not None else None) == expected_version
    assert warnings == []
    assert conflict == expected_conflict


@pytest.mark.parametrize("installed", ["1.0.0", "1.0.0-rc.1+build.1"])
def test_major_policy_uses_the_same_prerelease_key_as_selection(installed: str) -> None:
    """Use the same prerelease ordering for major policy and selection."""
    major = {"version": "2.0.0-rc.1+build.7"}
    minor = {"version": "1.1.0-rc.2+build.3"}
    policy = UpdateVersionSelectionPolicy()
    assert policy.select_admissible([major, minor], installed, allow_major=False) == (
        minor,
        [],
        None,
    )
    assert policy.select_admissible([major], installed, allow_major=False) == (
        None,
        [],
        "candidate 2.0.0-rc.1+build.7 blocked by allow_major=false",
    )


def test_select_admissible_reports_no_conflict_without_newer_releases() -> None:
    """Report no policy conflict when the feed has no newer versions."""
    records = [{"version": "1.0.0+other"}, {"version": "0.9.0"}]
    assert UpdateVersionSelectionPolicy().select_admissible(
        records, "1.0.0", pin_version="2.0.0", allow_major=False
    ) == (None, [], None)


def test_select_admissible_allows_any_major_without_installed_version() -> None:
    """Allow a first installation across major versions."""
    record = {"version": "2.0.0"}
    assert UpdateVersionSelectionPolicy().select_admissible(
        [record], None, allow_major=False
    ) == (record, [], None)


@pytest.mark.parametrize(
    "version",
    [
        "release-b",
        "v1.2.3",
        "1.2",
        "1",
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "1.2.3-01",
        "1.2.3-alpha.01",
        "1.2.3+",
        "1.2.3-alpha..1",
        "1.2.3+build_1",
        "١.2.3",
        " 1.2.3",
        "1.2.3\n",
        "",
    ],
)
def test_rejects_non_semver_on_first_install_and_updates(version: str) -> None:
    """Reject invalid SemVer during installation and update selection."""
    policy = UpdateVersionSelectionPolicy()
    for installed in (None, "1.0.0"):
        for allow_major in (False, True):
            record, warnings, reason = policy.select_admissible(
                [{"version": version}], installed, allow_major=allow_major
            )
            assert record is None
            assert warnings == [reason]
            assert reason == "manifest contains an invalid SemVer 2.0.0 release"


def test_invalid_installed_and_pin_each_block_selection() -> None:
    """Reject selection when the installed version or pin is invalid."""
    policy = UpdateVersionSelectionPolicy()
    records = [{"version": "2.0.0"}, {"version": "release-b"}]
    for allow_major in (False, True):
        assert policy.select_admissible(
            records, "release-a", allow_major=allow_major
        ) == (None, [], "installed version is not valid SemVer 2.0.0")
        assert policy.select_admissible(
            records, None, pin_version="release-b", allow_major=allow_major
        ) == (None, [], "pin_version is not valid SemVer 2.0.0")


def test_literal_build_pin_and_unbounded_numeric_order() -> None:
    """Honor a literal build pin and unbounded numeric ordering."""
    policy = UpdateVersionSelectionPolicy()
    records = [{"version": "1.2.3-01a+001"}, {"version": "1.2.3-01a+002"}]
    assert policy.select_admissible(records, "1.0.0", pin_version="1.2.3-01a+001") == (
        records[0],
        [],
        None,
    )
    large = {"version": "1.2.3-" + "9" * 4500}
    assert policy.select([large], "1.2.3-10") == (large, [])


def test_select_admissible_keeps_last_record_with_equal_precedence() -> None:
    """Favor the last manifest record when precedence is equal."""
    first = {"version": "1.1.0+first", "download_url": "https://example.test/first"}
    last = {"version": "1.1.0+last", "download_url": "https://example.test/last"}
    records = [first, last]
    policy = UpdateVersionSelectionPolicy()
    selected, warnings, conflict = policy.select_admissible(
        records, "1.0.0", allow_major=False
    )
    assert selected is last
    assert warnings == []
    assert conflict is None
    unrestricted, warnings = policy.select(records, "1.0.0")
    assert unrestricted is last
    assert warnings == []


@pytest.mark.parametrize(
    "version, valid",
    [
        ("1.2.3+002", True),
        ("1.2.3-00a.0+build-7", True),
        ("1.2.3--", True),
        ("01.2.3", False),
        ("1.2.3-00", False),
        ("1.2.3\n", False),
        ("v1.2.3", False),
        ("1.2", False),
        ("release-a", False),
    ],
)
def test_release_schemas_agree_with_core(version: str, valid: bool) -> None:
    """Keep schema validation and Core SemVer selection consistent."""
    root = Path(__file__).resolve().parents[2] / "schemas"
    paths = {
        "release-manifest": ("properties", "version"),
        "normalized-update-manifest": ("$defs", "version", "properties", "version"),
        "processforge-update-index": (
            "properties",
            "versions",
            "items",
            "properties",
            "version",
        ),
        "update-site-overrides": ("$defs", "override", "properties", "pin_version"),
        "package-manifest": ("properties", "version"),
        "process-pack-manifest": ("properties", "version"),
        "update-candidates": ("$defs", "candidate", "properties", "available_version"),
    }
    assert (release_key(version) is not None) == valid
    for name, keys in paths.items():
        field = json.loads((root / (name + ".schema.json")).read_bytes())
        for key in keys:
            field = field[key]
        assert bool(re.search(field["pattern"], version)) == valid, name
