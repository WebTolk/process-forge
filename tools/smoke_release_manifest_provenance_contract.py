#!/usr/bin/env python3
"""Smoke release-manifest v1 provenance using a temp archive built from clean Git source."""

from __future__ import annotations

import hashlib
import json
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PF = ROOT / "bin" / "pf.py"
sys.path.insert(0, str(ROOT / "src"))
from processforge_core.common.git import git_executable  # noqa: E402


def run(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the command for this fixture and capture the process result."""
    # The repository CLI receives a fixture-built argument vector.
    return subprocess.run(  # nosec B603
        [sys.executable, str(PF), *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )


def git(*args: str) -> str:
    """Read Git provenance from the fixture's source checkout."""
    # Git receives only the release fixture's argument list.
    result = subprocess.run(  # nosec B603
        [git_executable(), *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def main() -> int:
    """Verify release manifest provenance using an archive built from clean Git source."""
    if not (ROOT / ".git").exists():
        print("SKIP: release manifest provenance smoke requires Git source checkout.")
        return 0
    with tempfile.TemporaryDirectory(prefix="pf-release-manifest-v1-") as raw:
        archive = Path(raw) / "processforge.zip"
        packed = run("release-pack", "--root", str(ROOT), "--output", str(archive))
        assert packed.returncode == 0, packed.stdout + packed.stderr
        manifest_path = archive.with_suffix(".manifest.json")
        manifest_bytes = manifest_path.read_bytes()
        assert b"\r\n" not in manifest_bytes
        data = json.loads(manifest_bytes.decode("utf-8"))
        assert data["schema_version"] == 1
        assert data["name"] == "processforge"
        assert data["version"] == (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        assert data["schema_bundle_version"] == "1.0"
        assert data["release_eligible"] is True
        assert data["build"]["deterministic"] is True
        assert data["source"]["vcs"] == "git"
        assert data["source"]["dirty"] is False
        assert data["source"]["commit"] == git("rev-parse", "HEAD")
        assert data["source"]["tree"] == git("rev-parse", "HEAD^{tree}")
        assert data["archive"]["filename"] == archive.name
        assert data["archive"]["format"] == "zip"
        assert data["archive"]["size"] == archive.stat().st_size
        assert (
            data["archive"]["sha256"]
            == hashlib.sha256(archive.read_bytes()).hexdigest()
        )
        assert data["archive"]["entry_count"] == len(data["files"])
        paths = [item["path"] for item in data["files"]]
        assert paths == sorted(paths)
        assert len(paths) == len(set(paths))
        inspected = run(
            "release-archive-test",
            "--archive",
            str(archive),
            "--root",
            str(ROOT),
            "--extracted-test",
            "skip",
        )
        assert inspected.returncode == 0, inspected.stdout + inspected.stderr
    print("PASS: release manifest v1 provenance contract smoke completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
