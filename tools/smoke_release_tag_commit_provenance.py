#!/usr/bin/env python3
"""Match the release sidecar source commit to the final Git tag."""

from __future__ import annotations

import argparse
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
from pathlib import Path

from release_metadata_contract import (
    RELEASE_TAG,
    RELEASE_VERSION,
    SIDECAR_NAME,
    load_json,
)


def main() -> int:
    """Check that the public sidecar identifies the tagged source commit."""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    from processforge_core.common.git import git_executable

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(root))
    parser.add_argument("--manifest")
    parser.add_argument("--tag", default=RELEASE_TAG)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    manifest = (
        Path(args.manifest).resolve()
        if args.manifest
        else root / "release" / RELEASE_VERSION / SIDECAR_NAME
    )
    sidecar = load_json(manifest)
    # Git receives the tag after the option terminator.
    tagged = subprocess.run(  # nosec B603
        [git_executable(), "rev-list", "-n", "1", "--end-of-options", args.tag, "--"],
        cwd=root,
        text=True,
        encoding="utf-8",
        errors="strict",
        capture_output=True,
        check=True,
    ).stdout.strip()
    source = sidecar.get("source")
    if not isinstance(source, dict):
        source = {}
    if source.get("commit") != tagged:
        raise AssertionError(
            f"sidecar source commit {source.get('commit')} != {args.tag} commit {tagged}"
        )
    print(f"PASS: release sidecar provenance matches {args.tag} at {tagged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
