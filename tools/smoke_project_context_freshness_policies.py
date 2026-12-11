#!/usr/bin/env python3
"""Check the configured actions for current and stale project context."""

from __future__ import annotations

import tempfile
from pathlib import Path

from context_lock_smoke_helpers import check_json, make_project, refresh, write_package


def main() -> int:
    """Check the configured actions for current and stale project context."""
    with tempfile.TemporaryDirectory(prefix="pf-context-policy-") as raw:
        simple = make_project(Path(raw) / "simple")
        refresh(simple)
        snapshot_markdown = (
            simple / ".pf" / "contexts" / "project-context.snapshot.md"
        ).read_text(encoding="utf-8")
        assert all(
            not line.rstrip("\r\n").endswith((" ", "\t"))
            for line in snapshot_markdown.splitlines(keepends=True)
        )
        write_package(simple, core_versions=["5.4.5"], articles_generation="B")
        simple_result = check_json(simple)
        assert simple_result["status"] == "stale"
        assert simple_result["policy_action"] == "ask_operator"
        organized = make_project(Path(raw) / "organized", organized=True)
        refresh(organized)
        write_package(organized, core_versions=["5.4.5"], articles_generation="B")
        organized_result = check_json(organized)
        assert organized_result["status"] == "stale"
        assert organized_result["policy_action"] == "notify_director"
        write_package(organized, core_versions=[], articles_generation="B")
        broken = check_json(organized)
        assert broken["status"] == "broken"
        assert broken["policy_action"] == "block"
    print("PASS: project context freshness policies smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
