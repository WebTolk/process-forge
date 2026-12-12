#!/usr/bin/env python3
"""Smoke explicit session specialization switch is recorded."""

from __future__ import annotations

import tempfile
from pathlib import Path

from smoke_hook_sqlite_support import event_path, history_records
from specialization_smoke_helpers import (
    require_ok,
    run_pf,
    write_project,
    write_workspace,
)


def main() -> None:
    """Exercise explicit session specialization switch is recorded."""
    with tempfile.TemporaryDirectory(prefix="pf-spec-garage-") as tmp:
        root = Path(tmp)
        workplace = write_workspace(root)
        project = write_project(root, workplace)
        require_ok(
            run_pf(
                "project-context-refresh",
                "--project-root",
                str(project),
                "--workplace",
                str(workplace),
            )
        )
        output = require_ok(
            run_pf(
                "session-start",
                "--project-root",
                str(project),
                "--mode",
                "resume",
                "--specialization",
                "fixture.specialization.dev",
                "--report-only",
            )
        )
        if "SESSION:" not in output:
            raise AssertionError(output)
        events = history_records(event_path(project), "telemetry")
        if not any(row["event"] == "specialization_switch" for row in events):
            raise AssertionError("specialization switch telemetry missing")
    print("PASS: smoke_specialization_garage_mode_switch")


if __name__ == "__main__":
    main()
