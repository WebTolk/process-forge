"""Characterize existing automation projectors and live assignment-event selection."""

from __future__ import annotations

import argparse
import ast
import json
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from processforge_core import process_execution as module
from processforge_core.process_event_journal import ProcessEventJournal
from processforge_core.sqlite_storage import JournalError

ROOT = Path(__file__).resolve().parents[1]


def retained(path: Path):
    """Load the selected historical automation readiness implementation."""
    ns = dict(vars(module))
    ns["__name__"] = "processforge_core._automation_baseline"
    old = types.ModuleType(ns["__name__"])
    old.__dict__.update(ns)
    sys.modules[old.__name__] = old
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "ProcessExecutionService"
    )
    # Load the class from the historical source selected with --baseline.
    exec(  # nosec B102
        "from __future__ import annotations\n" + ast.unparse(cls), old.__dict__
    )
    return old.ProcessExecutionService


def suite(cls, root):
    """Check readiness projections and selection of current journal events."""

    def service(core):
        kwargs = {}
        if "output_checks" in cls.__dataclass_fields__:
            kwargs = {
                "output_checks": vars(core).get("required_output_checks"),
                "verification_fingerprint": vars(core).get(
                    "task_verification_fingerprint"
                ),
            }
        instance = cls(root, None, core, **kwargs)
        object.__setattr__(
            instance, "_event_paths", vars(core).get("event_runtime_paths")
        )
        return instance

    (root / "events.sqlite3").unlink(missing_ok=True)
    assignment = {"id": "task"}
    rows: list[object] = []

    class LazyCore:
        @property
        def required_output_checks(self):
            raise RuntimeError("must not inspect unused optional capability")

        @property
        def task_verification_fingerprint(self):
            raise RuntimeError("must not inspect unused verification capability")

        @property
        def event_runtime_paths(self):
            raise RuntimeError("must not inspect unused journal capability")

    lazy = cls(root, None, LazyCore())
    assert lazy._automation_states({}, {}, assignment) == []
    assert lazy._latest_assignment_event("task", set()) is None
    rows.append("lazy optional capabilities")

    def project(stage, core=SimpleNamespace(), event=None):
        svc = service(core)
        if event is not None:
            object.__setattr__(svc, "_latest_assignment_event", lambda *a: event)
        return svc._automation_states({}, stage, assignment)

    assert project({}) == []
    rows.append([])
    stage = {"technical_obligations": [None, {"id": "u", "projector": "other"}]}
    r = project(stage)
    assert r[0]["status"] == "unsupported"
    rows.append(r)
    binding = {"id": "o", "projector": "required-output-readiness"}
    for levels, expected in [
        ([], "ready"),
        (["WARN"], "ready"),
        (["FAIL"], "blocked"),
        (["FAIL", "FAIL"], "blocked"),
    ]:
        core = SimpleNamespace(
            required_output_checks=lambda *a: [
                SimpleNamespace(level=level, message=level) for level in levels
            ]
        )
        r = project({"automation_bindings": [binding]}, core)
        assert r[0]["status"] == expected
        rows.append(r)
    rows.append(project({"automation_bindings": [binding]}))
    v = {
        "projector": "verification-state",
        "verification": {"passed_event": "passed", "failed_event": "failed"},
    }
    for event, fp, expected in [
        (None, None, "missing"),
        ({"event_type": "passed"}, None, "ready"),
        ({"event_type": "failed"}, None, "blocked"),
        ({"event_type": "unknown"}, None, "missing"),
        (
            {"event_type": "passed", "data": {"verification_fingerprint": "fp"}},
            "fp",
            "ready",
        ),
        ({"event_type": "passed", "data": {}}, "fp", "stale"),
    ]:
        core = SimpleNamespace()
        if fp is not None:
            core.task_verification_fingerprint = lambda *a: fp
        r = project({"automation_bindings": [v]}, core, event)
        assert r[0]["status"] == expected
        rows.append(r)
    r = project({"automation_bindings": [{"projector": "verification-state"}]})
    assert r[0]["status"] == "ready"
    rows.append(r)
    svc = service(SimpleNamespace())
    assert svc._latest_assignment_event("task", {"passed"}) is None
    events = root / "events.sqlite3"
    svc = service(SimpleNamespace(event_runtime_paths=lambda *a: (events, None)))
    assert svc._latest_assignment_event("task", {"passed"}) is None
    event_groups: list[tuple[list[dict[str, Any]], str]] = [
        ([{"event_type": "passed", "assignment": {"id": "task"}}], "passed"),
        (
            [
                {"event_type": "failed", "subject": "task"},
                {"event_type": "passed", "subject": "other"},
            ],
            "failed",
        ),
        (
            [
                {
                    "event_type": "passed",
                    "subject": "task",
                    "data": {"verification_fingerprint": "fp"},
                }
            ],
            "passed",
        ),
    ]
    for index, (data, expected) in enumerate(event_groups):
        for number, event in enumerate(data):
            ProcessEventJournal().append(
                events, dict(event, event_id=f"evt_{index}_{number}"), record=index != 2
            )
        r = svc._latest_assignment_event("task", {"passed", "failed"})
        assert r["event_type"] == expected
        rows.append(r)
    try:
        ProcessEventJournal().append(events, {})
    except JournalError:
        rows.append("invalid identity rejected before commit")
    else:
        raise AssertionError("malformed event accepted")
    error = RuntimeError("required output failure")

    def fail(*args):
        raise error

    svc = service(SimpleNamespace(required_output_checks=fail))
    try:
        svc._automation_states({}, {"automation_bindings": [binding]}, assignment)
    except RuntimeError as e:
        assert e is error
        rows.append("required exception identity")
    else:
        raise AssertionError("required error swallowed")
    return rows


def main():
    """Run automation checks and verify that injected callbacks are frozen."""
    p = argparse.ArgumentParser()
    p.add_argument("--baseline", type=Path)
    p.add_argument("--scratch-root", type=Path)
    a = p.parse_args()
    with tempfile.TemporaryDirectory(dir=a.scratch_root) as tmp:
        root = Path(tmp)
        current = suite(module.ProcessExecutionService, root)
        if a.baseline:
            assert current == suite(retained(a.baseline), root)
        try:
            from processforge_core.work.automation_readiness import (
                AutomationReadinessService,
            )
        except ModuleNotFoundError:
            assert not a.baseline
        else:
            from dataclasses import FrozenInstanceError

            fake = AutomationReadinessService(
                project_root=root,
                has_output_checks=lambda: False,
                output_checks=lambda *a: [],
                has_fingerprint=lambda: False,
                fingerprint=lambda *a: "",
                has_event_paths=lambda: False,
                event_paths=lambda *a: (root / "missing", None),
                latest_event=lambda *a: None,
            )
            assert fake.states({}, {}, {}) == []
            assert fake.latest_assignment_event("x", set()) is None
            output_checks_field = "has_output_checks"
            try:
                setattr(fake, output_checks_field, lambda: True)
            except FrozenInstanceError:
                pass
            else:
                raise AssertionError("mutable dependencies")
        print(
            json.dumps(
                {"status": "pass", "cases": len(current), "results": current},
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main()
