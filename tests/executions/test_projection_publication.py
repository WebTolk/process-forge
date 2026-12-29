"""Exercise SQL projection publication through the public worker handlers."""

from __future__ import annotations

import json
import os
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event, current_thread
from unittest.mock import MagicMock, Mock, patch

import pytest

from processforge_core.common.yaml_io import write_yaml_file
from processforge_core.executions.model import ExecutionError, ExecutionRecord
from processforge_core.executions.ports import ExecutionRepository
from processforge_core.executions.projection import ExecutionProjection
from processforge_core.runtime import execution_admission

from .test_lifecycle import sql_cli_fixture as sql_cli_fixture
from .test_repository import isolated_path as isolated_path


def test_status_cannot_overwrite_acknowledged_retry(
    sql_cli_fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late status replace must leave the acknowledged head visible on disk."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    status = core._work_paths.worker_run(root.resolve(), "run", args.task)["status"]

    def published(attempt: int) -> ExecutionRecord:
        head = repository.load_latest("run", args.task)
        assert head is not None and head.key.attempt == attempt
        assert head.projected_revision == head.revision
        assert repository.dirty_heads() == ()
        raw = status.read_bytes()
        assert json.loads(raw)["attempt"] == attempt
        assert raw == (head.payload_json + "\n").encode("utf-8")
        return head

    assert core.command_worker_run_prepare(args) == 0
    assert core.command_worker_run_start(args) == 0
    assert core.command_worker_run_collect(args) == 0
    first = published(1)
    assert first.phase == "absent" and first.outcome == "completed"
    assert first.collection == "collected" and first.launch_token is not None
    assert not repository.current().records

    planner = current_thread()
    staged_or_done = Event()
    resume = Event()
    replaced = Event()
    replace = os.replace
    try_lock = execution_admission._registry_lock_try_os_lock

    def pause_status(src, dst, **kwargs) -> None:
        if dst != status or current_thread() is planner or staged_or_done.is_set():
            replace(src, dst, **kwargs)
            return
        # The real publisher has read the head and closed its fsynced file.
        assert Path(src).read_bytes() == (first.payload_json + "\n").encode("utf-8")
        staged_or_done.set()
        assert resume.wait(60), "status publication was never released"
        replace(src, dst, **kwargs)
        replaced.set()

    def observe_guard(fd: int) -> bool:
        acquired = try_lock(fd)
        # A serialized prepare must be able to wait for the observer to exit.
        if not acquired and current_thread() is planner:
            resume.set()
        return acquired

    with monkeypatch.context() as hooks, ThreadPoolExecutor(max_workers=1) as pool:
        hooks.setattr(os, "replace", pause_status)
        observer = pool.submit(core.command_worker_run_status, copy(args))
        observer.add_done_callback(lambda _: staged_or_done.set())
        try:
            assert staged_or_done.wait(60), "status did not reach publication"
            if observer.done():
                observer.result()
                pytest.fail("status returned without staging the first attempt")
            hooks.setattr(
                execution_admission, "_registry_lock_try_os_lock", observe_guard
            )
            assert core.command_worker_run_prepare(args) == 0
            second = published(2)
            assert second.phase == "prepared" and second.revision == 2
            assert json.loads(second.payload_json)["status"] == "ready"
        finally:
            resume.set()
        assert observer.result(timeout=60) == 0

    # Inspect before another status call could repair the file.
    assert replaced.is_set()
    assert repository.load(first.key) == first
    assert published(2) == second


def test_inspector_publication_timeout_keeps_reservation(sql_cli_fixture) -> None:
    """Retry the same starting attempt after real lifecycle contention."""
    import processforge as core

    root, repository, args, _driver = sql_cli_fixture
    run = core.load_run(root, "run")
    run["tasks"] = [{"id": args.task, "status": "running"}]
    write_yaml_file(core._work_paths.run_document(root, "run"), run)
    assert core.command_worker_run_prepare(args) == 0
    prepared = repository.load_latest("run", args.task)
    reserved = repository.reserve_start(
        prepared.key,
        expected_revision=prepared.revision,
        generation=prepared.generation,
        launch_token="a" * 32,
    )
    assert reserved.phase == "starting" and reserved.collection == "pending"
    assert reserved.projected_revision < reserved.revision
    status = core._work_paths.worker_run(root, "run", args.task)["status"]
    before = status.read_bytes()
    tick = Namespace(project_root=str(root), run="run", start_allowed=False)
    # Hold the OS guard without borrowing the publisher's reentrant lease.
    immediate = partial(core.worker_run_lifecycle_lock, timeout_seconds=0.0)
    with (
        execution_admission.registry_file_lock(status.parent / "lifecycle"),
        patch.object(core, "worker_run_lifecycle_lock", immediate),
        pytest.raises(ExecutionError) as caught,
    ):
        core.supervisor_tick_result(tick)
    assert str(caught.value) == "execution_activity_unknown"
    cause = caught.value.__cause__
    assert isinstance(cause, SystemExit)
    assert getattr(cause, "registry_lock_reason", None) == "contention_timeout"
    assert repository.load_latest("run", args.task) == reserved
    assert repository.dirty_heads() == (("run", args.task),)
    assert status.read_bytes() == before

    result = core.supervisor_tick_result(tick)
    assert result["observed"] == result["running"] == [args.task]
    assert not result["started"] and not result["failed"]
    assert repository.load_latest("run", args.task) == replace(
        reserved, projected_revision=reserved.revision
    )
    assert repository.dirty_heads() == ()
    assert status.read_bytes() == (reserved.payload_json + "\n").encode("utf-8")


@pytest.mark.parametrize(
    ("phase", "reason"),
    [
        ("factory", "contention_timeout"),
        ("enter", None),
        ("enter", "other"),
        ("body", "contention_timeout"),
        ("release", "contention_timeout"),
    ],
)
def test_publish_propagates_unrelated_exits(
    isolated_path: Path, phase: str, reason: str | None
) -> None:
    """Only a classified timeout from the context entry may be translated."""
    failure = SystemExit("unrelated exit")
    if reason is not None:
        failure.__dict__["registry_lock_reason"] = reason
    repository = Mock(spec=ExecutionRepository)
    repository.load_latest.return_value = None
    lock = MagicMock()
    steps = {
        "factory": lock,
        "enter": lock.return_value.__enter__,
        "body": repository.load_latest,
        "release": lock.return_value.__exit__,
    }
    steps[phase].side_effect = failure
    with pytest.raises(SystemExit) as caught:
        ExecutionProjection(repository, lock).publish(
            "run", "task", isolated_path / "status.json"
        )
    assert caught.value is failure
    assert lock.return_value.__exit__.call_count == int(phase in {"body", "release"})
    repository.ack_projection.assert_not_called()
