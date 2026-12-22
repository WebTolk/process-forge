"""Verify pending-only reads, interrupted publication and operator repair."""

from __future__ import annotations

import copy
import json
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from test_start_reliability import PublicationCase

from processforge_core.agents.hook_policy import HookDispatchPolicy
from processforge_core.work.start_access import inspect_publications, start_lock
from processforge_core.work.start_intent import (
    StartIntentError,
    applied_path,
    find_pending,
    fingerprint,
    intent_path,
    pending_reason,
    read_record,
    validate,
)
from processforge_core.work.start_witness import DIRECTORY


@pytest.fixture
def publication(tmp_path, monkeypatch):
    """Use a real isolated event journal without project callbacks."""
    monkeypatch.setattr(HookDispatchPolicy, "selected_hooks", lambda *_: [])
    return PublicationCase(tmp_path / "project")


def copies(case):
    """Locate the two independent replace targets."""
    root = case.flow / "runs" / DIRECTORY
    return root / "start-intent.json", root / "pending.json"


def audit(case, apply=False):
    """Enter the same exclusion used by the admitted operator."""
    if apply:
        with start_lock(case.flow):
            return inspect_publications(case.root, apply=True)
    return inspect_publications(case.root, apply=False)


def interrupted(case):
    """Interrupt after durable event delivery but before the receipt."""
    case.fail_target, case.fail_when = "process-execution-state.json", "before"
    with pytest.raises(OSError, match="injected"):
        case.start()
    return read_record(intent_path(case.run_path))


def add_pair(flow, template, run_id, objective, *, done):
    """Prepare a separate historical Run with its own assignment and digest."""
    item = copy.deepcopy(template)
    task_id = "task-" + run_id
    item["run"]["id"] = item["assignment"]["run_id"] = run_id
    item["assignment"]["id"] = task_id
    item["objective"] = item["assignment"]["objective"] = item["run"]["objective"] = (
        objective
    )
    for part in ("run", "assignment"):
        item[part]["process_execution"]["assignment_capsule"] = (
            f".pf/contexts/assignment-capsules/{task_id}.capsule.yaml"
        )
    del item["checksum"]
    item["checksum"] = fingerprint(item)
    path = flow / "runs" / run_id / "run.yaml"
    path.parent.mkdir(parents=True)
    intent_path(path).write_text(json.dumps(item), encoding="utf-8")
    if done:
        applied_path(path).write_text(
            json.dumps(
                {"schema_version": 1, "checksum": item["checksum"], "status": "applied"}
            ),
            encoding="utf-8",
        )
    return item


def test_adopt_then_skip_history_and_audit_explicitly(
    publication, tmp_path, monkeypatch
):
    """Open exactly two witnesses and no completed intent on an idle lookup."""
    source = interrupted(publication)
    case = PublicationCase(tmp_path / "old")
    legacy = case.flow / "runs/legacy/run.yaml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("id: legacy\n", encoding="utf-8")
    for number in range(25):
        add_pair(case.flow, source, f"done-{number}", "Old", done=True)
    assert audit(case)["status"] == "apply_required"
    first, second = copies(case)
    assert not first.parent.exists()
    assert audit(case, True)["changed"]
    assert pending_reason(legacy, "fixture") == ""
    assert first.read_bytes() == second.read_bytes()
    marker = read_record(first)
    with pytest.raises(StartIntentError):
        validate(marker, first.with_name("run.yaml"), "fixture")
    before = first.read_bytes()
    assert not audit(case, True)["changed"]
    assert first.read_bytes() == before
    opened = []
    real_open = Path.open

    def observe(path, *args, **kwargs):
        opened.append(path)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, "open", observe)
        local.setattr(Path, "iterdir", lambda *_: pytest.fail("history walk"))
        local.setattr(Path, "glob", lambda *_: pytest.fail("history glob"))
        assert find_pending(case.flow, "New", "fixture") is None
        assert opened == [first, second]
    old = case.flow / "runs/done-12/start-applied.json"
    old.write_bytes(b"bad")
    assert find_pending(case.flow, "New", "fixture") is None
    with pytest.raises(StartIntentError):
        audit(case, True)
    assert first.read_bytes() == second.read_bytes() == before


def test_adoption_selects_by_objective_and_rejects_ambiguity(publication, tmp_path):
    """Check all pending pairs even when an earlier match looks usable."""
    source = interrupted(publication)
    case = PublicationCase(tmp_path / "old")
    first = add_pair(case.flow, source, "one", "First", done=False)
    add_pair(case.flow, source, "two", "Second", done=False)
    assert find_pending(case.flow, "First", "fixture") == first
    assert audit(case, True)["pending"] == 2
    assert find_pending(case.flow, "First", "fixture") == first
    with pytest.raises(StartIntentError, match="work_start_publication_pending"):
        find_pending(case.flow, "Different", "fixture")
    add_pair(case.flow, source, "three", "First", done=False)
    assert audit(case, True)["pending"] == 3
    with pytest.raises(StartIntentError, match="work_start_ambiguous"):
        find_pending(case.flow, "First", "fixture")


@pytest.mark.parametrize("cut", range(1, 7))
def test_interrupted_copy_replacement(publication, cut):
    """Recover every replace boundary, including the first adoption."""
    case = publication
    first, second = copies(case)
    original = Path.replace
    count = 0

    def replace(path, target):
        nonlocal count
        published = original(path, target)
        if target in (first, second):
            count += 1
            if count == cut:
                raise OSError("interrupted replacement")
        return published

    with (
        patch.object(Path, "replace", replace),
        pytest.raises(OSError, match="interrupted replacement"),
    ):
        case.start()
    if cut == 1:
        with pytest.raises(StartIntentError, match="work_start_index_invalid"):
            case.start()
        assert audit(case, True)["changed"]
    if cut <= 2:
        assert not intent_path(case.run_path).exists()
        case.start()
    elif cut <= 4:
        assert not case.capsule.exists()
        assert case.recover()["run_id"] == "run"
    else:
        assert pending_reason(case.run_path, "fixture") == ""
        assert find_pending(case.flow, case.run["objective"], "fixture") is None
        before = case.event_ids()
        audit(case, True)
        with pytest.raises(StartIntentError, match="work_start_already_applied"):
            case.service().replay(
                read_record(intent_path(case.run_path)), session_id=""
            )
        assert before == case.event_ids()
    assert len(set(case.event_ids())) == len(case.event_ids()) == 4
    assert read_record(first)["entries"] == []
    assert first.read_bytes() == second.read_bytes()


@pytest.mark.parametrize("position", [0, 1])
def test_one_old_empty_copy_cannot_hide_a_lost_intent(publication, position):
    """Preserve both witnesses when a primary is missing during repair."""
    case = publication
    audit(case, True)
    files = copies(case)
    old = files[position].read_bytes()
    intent = interrupted(case)
    files[position].write_bytes(old)
    with pytest.raises(StartIntentError, match="work_start_index_invalid"):
        find_pending(case.flow, case.run["objective"], "fixture")
    path = intent_path(case.run_path)
    raw = path.read_bytes()
    path.unlink()
    before = [file.read_bytes() for file in files]
    for apply in (False, True):
        with pytest.raises(StartIntentError, match="work_start_intent_missing"):
            audit(case, apply)
        assert before == [file.read_bytes() for file in files]
    path.write_bytes(raw)
    assert audit(case, True)["pending"] == 1
    assert find_pending(case.flow, case.run["objective"], "fixture") == intent
    case.recover()
    assert len(case.event_ids()) == 4


def test_repair_uses_the_surviving_copy_and_refuses_unreadable_data(
    publication, monkeypatch
):
    """Distinguish a missing replica, bad JSON, wrong owner and access errors."""
    case = publication
    interrupted(case)
    first, second = copies(case)
    second.unlink()
    assert audit(case)["status"] == "apply_required"
    assert not second.exists()
    assert audit(case, True)["pending"] == 1
    first.write_bytes(b"broken")
    assert audit(case, True)["pending"] == 1
    original = Path.open

    def denied(path, *args, **kwargs):
        if path == first:
            raise PermissionError("test denial")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, "open", denied)
        with pytest.raises(StartIntentError):
            audit(case, True)
    assert first.read_bytes() == second.read_bytes()
    foreign = read_record(first)
    foreign["project_id"] = "elsewhere"
    first.write_bytes(json.dumps(foreign).encode())
    with pytest.raises(StartIntentError, match="work_start_index_project_mismatch"):
        audit(case, True)
    first.write_bytes(b"?")
    second.write_bytes(b"?")
    with pytest.raises(StartIntentError, match="work_start_index_invalid"):
        audit(case, True)
    assert first.read_bytes() == second.read_bytes() == b"?"


@pytest.mark.parametrize(
    ("field", "value"), [("kind", "other.publications"), ("schema_version", 2)]
)
def test_repair_never_overwrites_an_incompatible_declaration(publication, field, value):
    """Keep both files when one declares a different kind or newer format."""
    case = publication
    interrupted(case)
    first, second = copies(case)
    raw = read_record(first)
    raw.pop("checksum")
    raw[field] = value
    raw["checksum"] = fingerprint(raw)
    first.write_bytes(json.dumps(raw).encode())
    before = first.read_bytes(), second.read_bytes(), case.event_ids()
    for action in (
        lambda: find_pending(case.flow, case.run["objective"], "fixture"),
        lambda: audit(case),
        lambda: audit(case, True),
    ):
        with pytest.raises(StartIntentError, match="work_start_index_incompatible"):
            action()
        assert before == (first.read_bytes(), second.read_bytes(), case.event_ids())


def test_direct_publish_and_replay_cannot_borrow_a_reservation(publication):
    """Guard the direct null-admission path and preserve all primary bytes."""
    case = publication
    stored = interrupted(case)
    paths = (
        case.run_path,
        case.assignment_path,
        case.capsule,
        intent_path(case.run_path),
        *copies(case),
    )
    before = [path.read_bytes() for path in paths]
    altered = copy.deepcopy(stored)
    altered["request"] = {"unapproved": True}
    altered["checksum"] = fingerprint(
        {k: v for k, v in altered.items() if k != "checksum"}
    )
    with pytest.raises(StartIntentError, match="work_start_concurrent_change"):
        case.service().replay(altered, session_id="")
    with pytest.raises(StartIntentError):
        case.service().replay(dict(stored, project_id="other"), session_id="")
    with pytest.raises(StartIntentError):
        case.service().publish(
            run_id="different",
            assignment_id="task",
            run=case.run,
            assignment=case.assignment,
            stage_id="prepare",
            objective=case.run["objective"],
            stages=[{"id": "prepare"}],
            stage_override="",
            session_id="",
            project_id="fixture",
            capsule_text=case.capsule_text,
            request={},
        )
    assert before == [path.read_bytes() for path in paths]
    case.recover()
    assert len(case.event_ids()) == 4


def test_only_current_start_lease_is_reusable(publication):
    """A copied context cannot retain permission after release."""
    with start_lock(publication.flow) as held:
        copied = copy_context()
        with start_lock(publication.flow, timeout=0) as inner:
            assert held is inner
        with pytest.raises(StartIntentError, match="work_start_busy"):
            audit(publication)

    def reacquire():
        with start_lock(publication.flow, timeout=0) as new:
            assert new is not held

    copied.run(reacquire)


def test_operator_requires_exact_project_workplace_and_boolean(publication, tmp_path):
    """Reject alternate bindings and non-operator options before the audit."""
    import processforge as core
    from pf_runtime import host, mcp_server

    case = publication
    owner = tmp_path / "one"
    owner.mkdir()
    (owner / "workplace.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    (case.flow / "process-forge.local.yaml").write_text(
        f'workplace:\n  manifest: "{owner.as_posix()}/workplace.yaml"\n',
        encoding="utf-8",
    )
    runtime = SimpleNamespace(core=core, host=host)
    arguments = {"project_root": str(case.root), "apply": True}
    invoke = mcp_server.operator_start_publications
    for payload in (dict(arguments, apply=1), dict(arguments, run="other")):
        assert invoke(payload, owner, runtime)["reason"] == "invalid_arguments"
    assert (
        invoke(arguments, tmp_path / "two", runtime)["reason"]
        == "configuration_scope_invalid"
    )
    assert not copies(case)[0].parent.exists()
