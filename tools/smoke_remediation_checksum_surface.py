#!/usr/bin/env python3
"""Regression coverage for the shipped checksum surface."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import sys
import tempfile
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Never

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_ROOT_PATHS = {
    ".gitignore",
    ".processforge-releaseignore",
    "AGENTS.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "CONTRIBUTING.ru.md",
    "LICENSE",
    "NOTICE",
    "QUICKSTART.md",
    "QUICKSTART.ru.md",
    "README.md",
    "README.ru.md",
    "VERSION",
    "requirements.txt",
}


def fail(message: str) -> Never:
    """Raise a fixture assertion with its diagnostic."""
    raise AssertionError(message)


def load_validator(root: Path) -> ModuleType:
    """Load the shipped checksum validator for the selected source."""
    path = root / "tools" / "validate-process-forge-checksums.py"
    spec = importlib.util.spec_from_file_location(
        "processforge_checksum_validator", path
    )
    if spec is None or spec.loader is None:
        fail(f"cannot load checksum validator: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_release_module(root: Path) -> ModuleType:
    """Load the release module from the selected checkout."""
    tools_path = str(root / "tools")
    if tools_path not in sys.path:
        sys.path.insert(0, tools_path)
    path = root / "tools" / "processforge.py"
    spec = importlib.util.spec_from_file_location(
        "processforge_checksum_release_contract", path
    )
    if spec is None or spec.loader is None:
        fail(f"cannot load release contract module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def write(path: Path, value: str) -> None:
    """Write a fixture text file and create its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def inventory_paths(inventory: str) -> list[str]:
    """Extract the paths listed in the checksum inventory."""
    return [line.split("  ", 1)[1] for line in inventory.splitlines()]


def build_fixture(root: Path, *, root_agents: bool) -> None:
    """Build a minimal source fixture with representative release paths."""
    for relative_path in sorted(EXPECTED_ROOT_PATHS - {"AGENTS.md"}):
        write(root / relative_path, f"fixture for {relative_path}\n")
    if root_agents:
        write(root / "AGENTS.md", "Follow CONTRIBUTING.md for repository changes.\n")
    write(root / "docs" / "guide.md", "guide\n")
    write(
        root / "examples" / "project" / ".pf" / "process-forge.yaml",
        "schema_version: 1\n",
    )
    write(root / "packs" / "official" / "fixture.yaml", "id: fixture\n")
    write(root / "checksums" / "processforge.sha256", "self-referential\n")
    write(root / "tools" / "__pycache__" / "ignored.pyc", "ignored\n")


def validate_layout(validator: ModuleType, fixture: Path, *, root_agents: bool) -> None:
    """Check which fixture paths belong in the checksum inventory."""
    build_fixture(fixture, root_agents=root_agents)
    inventory = validator.build_inventory(fixture)
    paths = inventory_paths(inventory)

    expected_paths = (
        EXPECTED_ROOT_PATHS if root_agents else EXPECTED_ROOT_PATHS - {"AGENTS.md"}
    )
    missing = sorted(expected_paths - set(paths))
    if missing:
        fail(f"shipped root files missing from checksum inventory: {missing}")
    if "checksums/processforge.sha256" in paths:
        fail("checksum inventory must exclude itself")
    if "tools/__pycache__/ignored.pyc" in paths:
        fail("generated cache file unexpectedly entered checksum inventory")
    if "packs/official/fixture.yaml" not in paths:
        fail("official pack file missing from checksum inventory")
    if "examples/project/.pf/process-forge.yaml" not in paths:
        fail("consumer project example missing from checksum inventory")
    if paths != sorted(paths):
        fail("checksum inventory paths are not deterministic")
    if len(paths) != len(set(paths)):
        fail("checksum inventory contains duplicate archive paths")

    if root_agents:
        agents_line = next(
            line for line in inventory.splitlines() if line.endswith("  AGENTS.md")
        )
        if not agents_line.startswith(validator.sha256(fixture / "AGENTS.md")):
            fail("AGENTS.md checksum does not cover the explicit source root file")
    elif "AGENTS.md" in paths:
        fail("hidden instructions were incorrectly aliased to the missing source root")


def validate_private_project_exclusion(validator: ModuleType, fixture: Path) -> None:
    """Keep private project state outside the public checksum inventory."""
    from processforge_core.maintenance.release_sources import ReleaseSourcePolicy

    build_fixture(fixture, root_agents=True)
    policy = ReleaseSourcePolicy()
    before_inventory = validator.build_inventory(fixture)
    before_sources = policy.release_source_files(fixture)
    for name in (
        "AGENTS.md",
        "process-forge.yaml",
        "hooks.yaml",
        "processes/custom/private.yaml",
    ):
        write(fixture / ".pf" / name, "private local state\n")
        if not policy.release_path_is_forbidden(f".pf/{name}"):
            fail(f"root private project path is allowed in releases: .pf/{name}")
    if validator.build_inventory(fixture) != before_inventory:
        fail("local project state changed the public checksum inventory")
    if policy.release_source_files(fixture) != before_sources:
        fail("local project state changed release source selection")
    if policy.release_path_is_forbidden("examples/project/.pf/process-forge.yaml"):
        fail("consumer project example was treated as private repository state")


def validate_stale_detection(validator: ModuleType, fixture: Path) -> None:
    """Detect an inventory invalidated by a source file change."""
    build_fixture(fixture, root_agents=False)
    inventory_path = fixture / "checksums" / "processforge.sha256"
    inventory_path.write_text(validator.build_inventory(fixture), encoding="utf-8")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        fresh_status = validator.check_inventory(fixture, inventory_path)
    if fresh_status != 0:
        fail("fresh checksum inventory was rejected")
    write(fixture / "README.ru.md", "tampered\n")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        stale_status = validator.check_inventory(fixture, inventory_path)
    if stale_status == 0:
        fail("changed shipped root file did not invalidate checksum inventory")


def validate_line_ending_canonicalization(
    validator: ModuleType, release: ModuleType, fixture: Path
) -> None:
    """Compare checksum results for LF and CRLF source copies."""
    fixture.mkdir(parents=True, exist_ok=True)
    lf = fixture / "lf.md"
    crlf = fixture / "crlf.md"
    lf.write_bytes(b"one\ntwo\n")
    crlf.write_bytes(b"one\r\ntwo\r\n")
    if validator.sha256(lf) != validator.sha256(crlf):
        fail("checksum inventory differs for LF and CRLF text")

    archive_path = fixture / "line-endings.zip"
    manifest = release.write_release_zip(archive_path, [("guide.md", crlf)], 315532800)
    with zipfile.ZipFile(archive_path) as archive:
        archived = archive.read("guide.md")
    if archived != lf.read_bytes():
        fail("release-pack did not canonicalize CRLF text to LF")
    if manifest[0]["sha256"] != hashlib.sha256(archived).hexdigest():
        fail("release manifest does not hash canonicalized text")


def validate_current_release_parity(root: Path, validator: ModuleType) -> None:
    """Compare the checkout checksum surface with the release inventory."""
    load_release_module(root)
    from processforge_core.maintenance.release_sources import ReleaseSourcePolicy

    patterns = ReleaseSourcePolicy().release_ignore_patterns(root)
    shipped_paths = {
        archive_path
        for archive_path, _source_path in ReleaseSourcePolicy().release_source_files(
            root
        )
        if not ReleaseSourcePolicy().release_ignore_match(archive_path, patterns)
        and not ReleaseSourcePolicy().release_path_is_forbidden(archive_path)
    }
    shipped_paths.discard(validator.PUBLIC_INVENTORY.as_posix())
    checksum_paths = {
        archive_path
        for archive_path, _source_path in validator.public_file_entries(root)
    }
    missing = sorted(shipped_paths - checksum_paths)
    extra = sorted(checksum_paths - shipped_paths)
    if missing or extra:
        fail(f"checksum/release surface drift: missing={missing}, extra={extra}")
    print(
        f"PASS: checksum selection matches {len(shipped_paths)} release-pack entries "
        "excluding the inventory itself"
    )


def main() -> int:
    """Check the checksum inventory against isolated release fixtures."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--root", default=str(DEFAULT_ROOT), help="ProcessForge root path."
    )
    args = parser.parse_args()
    root = Path(args.root).expanduser().resolve()
    validator = load_validator(root)
    release = load_release_module(root)
    validate_current_release_parity(root, validator)

    with tempfile.TemporaryDirectory(prefix="processforge-checksum-smoke-") as temp_dir:
        temp_root = Path(temp_dir)
        validate_layout(validator, temp_root / "source-layout", root_agents=False)
        validate_layout(validator, temp_root / "archive-layout", root_agents=True)
        validate_private_project_exclusion(validator, temp_root / "private-project")
        validate_stale_detection(validator, temp_root / "stale-detection")
        validate_line_ending_canonicalization(
            validator, release, temp_root / "line-endings"
        )

    print(
        "PASS: shipped checksum surface covers contributor files, consumer examples, private-state exclusion, and stale-file detection."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
