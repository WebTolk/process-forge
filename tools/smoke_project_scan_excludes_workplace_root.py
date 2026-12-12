#!/usr/bin/env python3
"""Check that project discovery excludes the Workplace root."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from core_boundary_smoke_helpers import write_project, write_workplace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main() -> int:
    """Check that project discovery excludes the Workplace root."""
    with tempfile.TemporaryDirectory(prefix="pf-scan-workplace-") as raw:
        root = Path(raw) / "agents"
        write_project(root, project_type="agent-workspace")
        workplace_manifest = write_workplace(root / "processforge")
        (root / "project-materials").mkdir()
        (root / "project-materials" / "notes.md").write_text(
            "project notes\n", encoding="utf-8"
        )
        from processforge_core.project.scan_policy import ProjectScanPolicy

        inventory = ProjectScanPolicy().collect_project_source_inventory(
            root,
            workplace_manifest=workplace_manifest,
            manifest_data={"project": {"type": "agent-workspace"}},
        )
        included = {item["path"] for item in inventory["included"]}
        excluded = {item["path"]: item for item in inventory["excluded"]}
        assert "project-materials/notes.md" in included, inventory
        assert excluded["processforge/workplace.yaml"]["role"] == "workplace_root", (
            excluded
        )
        assert (
            excluded["processforge/registries/platforms.yaml"]["role"]
            == "workplace_root"
        ), excluded
    print("PASS: project scan excludes workplace root")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
