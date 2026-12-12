#!/usr/bin/env python3
"""Check the release test route through an extracted archive."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from processforge_core.maintenance.release_plan import ReleaseCommandPlanBuilder

ROOT = Path(__file__).resolve().parents[1]


def labels(root: Path) -> set[str]:
    """Collect labels from the extracted archive validation plan."""
    return {
        command.label
        for command in ReleaseCommandPlanBuilder().release_test_commands(
            root, clean_first=True, public=True
        )
    }


def main() -> int:
    """Check the release test route through an extracted archive."""
    with tempfile.TemporaryDirectory(prefix="pf-release-test-source-") as raw:
        source_root = Path(raw)
        (source_root / ".git").mkdir()
        assert "release package" in labels(source_root)

    with tempfile.TemporaryDirectory(prefix="pf-release-test-extracted-") as raw:
        extracted_root = Path(raw)
        extracted_labels = labels(extracted_root)
        assert "clean release artifacts" in extracted_labels
        assert "release package" not in extracted_labels

    print("PASS: extracted release-test skips source-only release packaging")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
