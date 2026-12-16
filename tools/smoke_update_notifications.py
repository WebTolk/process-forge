#!/usr/bin/env python3
"""Smoke-test update notification create/list/acknowledge."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from update_smoke_helpers import make_update_fixture, require_ok, run_pf


def main() -> int:
    """Exercise update notification create/list/acknowledge."""
    with tempfile.TemporaryDirectory(prefix="pf-update-notifications-") as raw:
        workplace = Path(raw)
        (workplace / "director" / "inbox").mkdir(parents=True)
        make_update_fixture(workplace)
        inbox = workplace / "director" / "inbox"
        legacy = workplace / "runtime/update/notifications.json"
        database = workplace / "runtime/pf-runtime-host/registry.sqlite3"

        def listed() -> dict:
            return json.loads(
                require_ok(
                    run_pf(
                        "update",
                        "notifications",
                        "list",
                        "--workplace",
                        str(workplace),
                        "--json",
                    )
                )
            )

        assert listed() == {"schema_version": 1, "notifications": []}
        assert not database.exists() and not legacy.exists()
        require_ok(
            run_pf("update", "candidates", "refresh", "--workplace", str(workplace))
        )
        require_ok(
            run_pf("update", "notifications", "create", "--workplace", str(workplace))
        )
        data = listed()
        assert database.is_file() and not legacy.exists()
        notification = data["notifications"][0]
        assert notification["candidate_id"]
        assert notification["status"] == "notified"
        delivery = list(inbox.glob("*.json"))
        assert len(delivery) == 1
        original = delivery[0].read_bytes()
        require_ok(
            run_pf(
                "update",
                "notifications",
                "acknowledge",
                "--workplace",
                str(workplace),
                "--notification",
                notification["id"],
            )
        )
        updated = listed()
        (confirmed,) = updated["notifications"]
        assert confirmed["status"] == "acknowledged" and confirmed["acknowledged_at"]
        require_ok(
            run_pf("update", "notifications", "create", "--workplace", str(workplace))
        )
        assert listed() == updated
        assert list(inbox.glob("*.json")) == delivery
        assert delivery[0].read_bytes() == original
        require_ok(run_pf("update", "doctor", "--workplace", str(workplace)))
        require_ok(
            run_pf("update", "candidates", "clear", "--workplace", str(workplace))
        )
        assert listed() == {"schema_version": 1, "notifications": []}
        assert database.is_file() and not legacy.exists()
    print("PASS: update notifications smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
