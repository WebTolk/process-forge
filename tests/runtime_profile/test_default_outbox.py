"""Check the generated wildcard target with and without event history."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import processforge as core
from pf_runtime import host
from smoke_hook_outbox_delivery import verify
from smoke_hook_sqlite_support import event_path
from smoke_runtime_inspector_history import make_fixture

from processforge_core.agents.hook_outbox import delivery_key
from processforge_core.runtime.inspector import InspectorObservations

from .profile_ticks import EVENT, isolated_device, last_admission


def default_delivery(
    project: Path, cursor: int, expected: dict[str, Any], history: bool
) -> dict[str, int]:
    """Match the actual envelope to a new admission without relying on history."""
    database = event_path(project)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as sql:
        rows = sql.execute(
            "SELECT a.event_id, a.payload_hash, e.record, d.event_id "
            "FROM admissions a LEFT JOIN events e USING(seq, event_id) "
            "LEFT JOIN pending_dispatch d ON a.event_id = d.event_id WHERE a.seq > ?",
            (cursor,),
        ).fetchall()
    target = "wtaicc-outbox"
    hooks = project / ".pf/runtime/hooks"
    matches = []
    for event_id, digest, record, pending in rows:
        key = delivery_key(event_id, target)
        receipt = hooks / "results" / f"{key}.json"
        if not receipt.is_file():
            continue
        payload = verify(project, receipt, target)
        event = payload["event"]
        if event["event_type"] != EVENT:
            continue
        assert payload["target"] == "wtaicc" and event["event_id"] == event_id
        assert event["data"] == expected and pending is None
        raw = json.dumps(event, sort_keys=True, ensure_ascii=False, allow_nan=False)
        assert hashlib.sha256(raw.encode()).hexdigest() == digest
        assert (record is not None) == history
        assert not history or json.loads(record) == event
        envelope = hooks / "outbox" / "wtaicc" / f"{key}.outbox.json"
        assert project / json.loads(receipt.read_bytes())["outbox"] == envelope
        matches.append(
            {
                "event_rows": int(record is not None),
                "outbox_bytes": envelope.stat().st_size,
                "receipt_bytes": receipt.stat().st_size,
            }
        )
    assert len(matches) == 1
    return matches[0]


def test_default_outbox(tmp_path: Path) -> None:
    """Retain the generated hooks and disable only optional history halfway."""
    with isolated_device(tmp_path):
        fixture = make_fixture(tmp_path, 0)
        database = event_path(fixture.project)
        assert database == fixture.project / ".pf/data/pf.sqlite3"
        observer = InspectorObservations()
        for history in (True, False):
            if not history:
                config = fixture.workplace / "configuration.yaml"
                core.configuration_service(config).update({"logging.events": False})
            for _ in range(2):
                cursor = last_admission(database)
                result, status = host.tick_payload(
                    fixture.workplace,
                    [fixture.project],
                    core,
                    inspector=True,
                    projection=False,
                    presence=False,
                    inspector_observations=observer,
                )
                assert status == 0 and result["scheduler_status"] == "ok"
                expected = result["projects"][0]["inspector_result"]
                sizes = default_delivery(fixture.project, cursor, expected, history)
                print(json.dumps({"history": history, **sizes}, sort_keys=True))
