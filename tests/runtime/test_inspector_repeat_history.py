"""Exercise repeated Inspector observations and real persisted capture recovery."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from smoke_runtime_inspector_history import (
    Inspector,
    add_closed_runs,
    capture_worker,
    make_fixture,
    measured_pass,
    pf,
)

pytestmark = pytest.mark.skipif(
    sys.platform not in {"win32", "linux"}, reason="Native worker backend required"
)


def test_native_inspector_repeats_and_recovers(tmp_path: Path) -> None:
    """Repeat native inspection and recover from a transient failure."""
    fixture = make_fixture(tmp_path, active_runs=2)
    work, idle = fixture.works
    protected = capture_worker(fixture, work)
    original = {path: path.read_bytes() for path in protected}
    add_closed_runs(fixture.project, 0, 3)
    if sys.platform == "linux":
        time.sleep(0.075)
    inspector = Inspector(fixture.workplace, fixture.project)

    cold = measured_pass(inspector, fixture.project)
    assert cold["checked_runs"] == 2 and cold["historical_observed"] == 1
    assert cold["closed_run_yaml_reads"] == 3
    assert cold["proof_validations"] == 1
    assert all(cold["proof_reads"].values())
    for _ in range(2):
        warm = measured_pass(inspector, fixture.project)
        assert warm["checked_runs"] == 2 and warm["historical_observed"] == 1
        assert not warm["proof_validations"]
        if sys.platform == "win32":
            assert warm["closed_run_yaml_reads"] == 3
            assert all(warm["proof_reads"].values())
        else:
            assert not warm["closed_run_yaml_reads"]
            assert not any(warm["proof_reads"].values())
    assert {path: path.read_bytes() for path in protected} == original

    # Interrupt durable publication after the receipt. The real collector must
    # restore the missing completion of this same attempt on a warm Inspector.
    completion = next(
        path for path in protected if path.name == "collection-complete.json"
    )
    completion.unlink()
    repaired = inspector.tick()
    assert repaired["collected"] == [work.task]
    assert not repaired["historical_observed"] and not repaired["recovery_required"]
    assert {path: path.read_bytes() for path in protected} == original
    repeated = inspector.tick()
    assert repeated["historical_observed"] == [work.task]
    assert not repeated["collected"]
    restarted = measured_pass(
        Inspector(fixture.workplace, fixture.project), fixture.project
    )
    assert restarted["checked_runs"] == 2 and restarted["historical_observed"] == 1
    assert restarted["closed_run_yaml_reads"] == 3
    assert restarted["proof_validations"] == 1
    assert all(restarted["proof_reads"].values())

    project = ("--project-root", str(fixture.project))
    bare = json.loads(
        pf(
            "runtime-host",
            "tick",
            "--workplace",
            str(fixture.workplace),
            *project,
            "--inspector",
            "--json",
        )
    )
    (item,) = bare["projects"]
    result = item["inspector_result"]
    assert result["start_allowed"] is False
    assert result["historical_observed"] == [work.task]
    assert not result["collected"] and not result["started"] and not result["failed"]
    for command in ("execution-inspector-tick", "supervisor-tick"):
        text = pf(command, *project, "--run", work.run)
        assert "started=0 running=0 observed=1 collected=0" in text
    assert {path: path.read_bytes() for path in protected} == original
    assert not (fixture.project / ".pf/runtime/agent-runs" / idle.run).exists()

    collect = ("worker-run", "collect", *project, "--task", work.task)
    assert "already collected" in pf(*collect)
    receipt = next(path for path in protected if path.name == "collection-receipt.json")
    receipt_id = json.loads(original[receipt])["receipt_id"].encode("ascii")
    altered_digit = b"0" if receipt_id[-1:] != b"0" else b"1"
    corrupted = original[receipt].replace(receipt_id, receipt_id[:-1] + altered_digit)
    receipt.write_bytes(corrupted)
    assert "FAIL: collection blocked: collected_output_changed" in pf(
        *collect, expect=1
    )
    assert {path: path.read_bytes() for path in protected} == original | {
        receipt: corrupted
    }
