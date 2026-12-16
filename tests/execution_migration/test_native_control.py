"""Real no-model Windows process-tree qualification at the native boundary."""

from __future__ import annotations

import importlib.util
import json
import marshal
import os
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any
from uuid import uuid4

import pf_native_control as p
import pytest
from pf_native_control import NativeControlError, reopen_job, spawn_owned

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job qualification")


@pytest.fixture
def native_root() -> Path:
    """Provide a test-owned root for isolated native control fixtures."""
    root = Path(os.environ["W3_FIXTURE_ROOT"]) / uuid4().hex
    root.mkdir(parents=True)
    return root


def _wait_file(path: Path) -> None:
    deadline = time.monotonic() + 5
    while not path.is_file():
        if time.monotonic() >= deadline:
            raise AssertionError("fixture child did not publish")
        time.sleep(0.01)


def test_runtime_idle_releases_lease_and_stale_finalizer_writes_nothing() -> None:
    """Release the idle Runtime lease and fence a stale finalizer."""
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from pf_runtime import service

    held = 0
    stale = False
    writes: list[str] = []

    @contextmanager
    def operation(**kwargs):
        nonlocal held
        if stale:
            raise NativeControlError()
        held += 1
        try:
            yield
        finally:
            held -= 1

    def write(*args, **kwargs):
        assert held == 1
        writes.append("write")

    def idle(**kwargs):
        nonlocal stale
        assert held == 0
        stale = True

    runtime = object.__new__(service.RuntimeProcess)
    runtime.workplace_root = Path("unused-runtime-fixture")
    runtime.core = SimpleNamespace()
    runtime.instance_id = "fixture-instance"
    runtime.token = "fixture-token"
    runtime.stop_event = threading.Event()
    runtime.state_lock = threading.RLock()
    server = SimpleNamespace(server_address=("127.0.0.1", 0), serve_forever=idle)
    with (
        patch.object(runtime, "save", write),
        patch.object(
            p, "current_entry", return_value=SimpleNamespace(operation=operation)
        ),
        patch.object(service, "acquire_singleton", side_effect=write),
        patch.object(
            service, "release_singleton", side_effect=AssertionError("stale cleanup")
        ),
        patch.object(service, "base_state", return_value={}),
        patch.object(service, "append_operator_log", side_effect=write),
        patch.object(service, "ThreadingHTTPServer", return_value=server),
        patch.object(threading.Thread, "start"),
    ):
        with pytest.raises(NativeControlError):
            runtime.serve(0)
    assert held == 0
    assert len(writes) == 4  # singleton, two saves, startup log; no terminal writes.
    assert runtime.stop_event.is_set()


def test_runtime_metrics_error_persistence_stays_within_live_cycle() -> None:
    """Keep Runtime metric error persistence inside the active cycle."""
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from pf_runtime import service

    held = 0
    persisted: list[int] = []

    @contextmanager
    def operation(**kwargs):
        nonlocal held
        held += 1
        try:
            yield
        finally:
            held -= 1

    def fail(*args, **kwargs):
        assert held == 1
        raise OSError("unrelated_metrics_storage_fault")

    def save():
        assert held == 1
        persisted.append(held)

    def wait(delay):
        assert held == 0
        return True

    runtime = object.__new__(service.RuntimeProcess)
    runtime.workplace_root = Path("unused-runtime-fixture")
    runtime.state_lock = threading.RLock()
    runtime.state = {"scheduler": {"jobs": {}}}
    runtime.configuration = SimpleNamespace(
        config=SimpleNamespace(
            runtime=SimpleNamespace(metrics=SimpleNamespace(interval_seconds=1.0))
        )
    )
    with (
        patch.object(
            runtime,
            "stop_event",
            SimpleNamespace(is_set=lambda: False, wait=wait),
            create=True,
        ),
        patch.object(runtime, "reload_configuration", lambda: None),
        patch.object(runtime, "save", save),
        patch.object(
            p, "current_entry", return_value=SimpleNamespace(operation=operation)
        ),
        patch.object(
            service,
            "metrics_core",
            return_value=SimpleNamespace(registered_projects=fail),
        ),
    ):
        runtime.metrics_loop()
    assert persisted == [1]
    assert runtime.state["scheduler"]["jobs"]["metrics"]["last_result"] == "failed"


def test_native_acquire_refusal_does_not_relabel_body_oserror(
    native_root: Path,
) -> None:
    """Keep a body I/O error distinct from native acquisition refusal."""
    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    control = p.NativeControl(guard, epoch, "accepted")
    failure = OSError("unrelated_domain_fault")
    with pytest.raises(OSError) as caught:
        with control.operation():
            raise failure
    assert caught.value is failure
    epoch.write_bytes(b"\xff")
    with pytest.raises(NativeControlError):
        with control.operation():
            pytest.fail("invalid epoch admitted")
    epoch.unlink()
    with pytest.raises(NativeControlError):
        with control.operation():
            pytest.fail("missing epoch admitted")


def test_stale_runtime_closes_idle_transport_without_core_writes() -> None:
    """Close stale Runtime transport without performing Core writes."""
    import threading
    from types import SimpleNamespace
    from unittest.mock import patch

    from pf_runtime import service

    runtime = object.__new__(service.RuntimeProcess)
    runtime.stop_event = threading.Event()
    closed = threading.Event()
    with patch.object(
        runtime, "httpd", SimpleNamespace(shutdown=closed.set), create=True
    ):
        runtime._stop_stale()
        assert runtime.stop_event.is_set()
        assert closed.wait(1)


def test_copied_context_cannot_reuse_released_or_foreign_thread_lease(
    native_root: Path,
) -> None:
    """Reject ownership copied after release or into a different thread."""
    import threading
    from contextvars import copy_context

    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    entry = p.NativeEntry(
        native_root, None, None, p.NativeControl(guard, epoch, "accepted")
    )
    refused: list[bool] = []

    def use():
        with pytest.raises(NativeControlError):
            with entry.operation():
                pytest.fail("copied lifetime admitted")
        refused.append(True)

    with entry.operation():
        copied = copy_context()
        other = copied.copy()
        thread = threading.Thread(target=lambda: other.run(use))
        thread.start()
        thread.join(1)
        assert not thread.is_alive() and refused == [True]
    copied.run(use)
    assert refused == [True, True]


def test_raw_iterator_retains_lease_until_close() -> None:
    """Keep the lease while a raw iterator is open."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from pf_runtime.raw_ingress_kernel import RawIngressKernel

    held = 0

    @contextmanager
    def operation(**kwargs):
        nonlocal held
        held += 1
        try:
            yield
        finally:
            held -= 1

    def records(*args, **kwargs):
        assert held == 1
        yield {"event_id": "one"}
        assert held == 1

    kernel = object.__new__(RawIngressKernel)
    kernel.database = Path("unused-fixture.sqlite")
    with (
        patch.object(
            kernel, "_operation", lambda: (SimpleNamespace(records=records), True)
        ),
        patch.object(
            p, "current_entry", return_value=SimpleNamespace(operation=operation)
        ),
    ):
        iterator = kernel.records()
        assert held == 0
        assert next(iterator) == {"event_id": "one"}
        assert held == 1
        iterator.close()
        assert held == 0


@pytest.mark.parametrize("adapter", ["codex_hooks", "kimi_hooks"])
def test_stale_hook_returns_neutral_without_diagnostics(adapter, capsys) -> None:
    """Return a neutral result from a stale hook without diagnostic writes."""
    import importlib
    import io
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from processforge_core import diagnostics

    module = importlib.import_module("pf_runtime." + adapter)

    @contextmanager
    def refuse(**kwargs):
        raise NativeControlError()
        yield

    with (
        patch.object(
            p, "current_entry", return_value=SimpleNamespace(operation=refuse)
        ),
        patch.object(sys, "stdin", io.StringIO('{"hook_event_name":"Stop"}')),
        patch.object(
            diagnostics, "for_project", side_effect=AssertionError("stale diagnostics")
        ),
    ):
        assert module.main() == 0
    assert capsys.readouterr().out == "{}\n"


def test_stale_executor_and_storage_script_keep_existing_failure_shapes(capsys) -> None:
    """Preserve failure responses from a stale executor and migration script."""
    import argparse
    import runpy
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import patch

    from prepared_executor import run_target

    @contextmanager
    def refuse(**kwargs):
        raise NativeControlError()
        yield

    with patch.object(
        p, "current_entry", return_value=SimpleNamespace(operation=refuse)
    ):
        assert run_target(argparse.Namespace(), []) == 125
        main = runpy.run_path(
            str(Path(__file__).absolute().parents[2] / "tools/migrate-storage.py")
        )["main"]
        assert main(["--inspect", "--project-root", str(Path.cwd())]) == 1
    captured = capsys.readouterr()
    assert captured.err == "FAIL: execution_activity_unknown\n"
    assert len(captured.out.splitlines()) == 1
    assert json.loads(captured.out)["blocked"] is True


def _chain(root: Path, *, root_exits: bool = False) -> list[str]:
    child = root / "child.py"
    child.write_text(
        "import os,pathlib,time; p=pathlib.Path(__file__).with_suffix('.pid'); "
        "p.write_text(str(os.getpid())); time.sleep(60)",
        encoding="utf-8",
    )
    controller = root / "controller.py"
    controller.write_text(
        "import os,subprocess,sys,time; "
        "env=dict(os.environ); env['PYTHONDONTWRITEBYTECODE']='1'; "
        "subprocess.Popen(['cmd.exe','/d','/c',sys.executable,'-B',"
        + repr(str(child))
        + "],env=env); "
        + ("time.sleep(0.3)" if root_exits else "time.sleep(60)"),
        encoding="utf-8",
    )
    return [sys.executable, "-B", str(controller)]


@pytest.mark.parametrize("flag", ["CREATE_NO_WINDOW", "DETACHED_PROCESS"])
def test_worker_console_rejects_conflicting_flags(flag: str) -> None:
    """Reject flags that would override or conflict with the hidden console."""
    with pytest.raises(NativeControlError):
        spawn_owned(
            ["must-not-execute"],
            isolate_worker_terminal=True,
            creationflags=getattr(subprocess, flag),
        )


@pytest.mark.parametrize("worker", [False, True])
def test_timeout_waits_for_cmd_native_grandchild(
    native_root: Path, worker: bool
) -> None:
    """Wait for the retained native grandchild when the command times out."""
    process = spawn_owned(
        _chain(native_root),
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        isolate_worker_terminal=worker,
    )
    job = getattr(process, "native_job")
    try:
        _wait_file(native_root / "child.pid")
        assert job.active() >= 3
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.01)
        assert job.stop(deadline=time.monotonic() + 5)
        assert process.wait(timeout=5) == 130
        assert job.active() == 0
    finally:
        job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


def test_terminal_root_does_not_hide_live_tree(native_root: Path) -> None:
    """Keep the process tree observable after its root exits."""
    identity = {"run_id": "run", "task_id": "task", "attempt": 7}
    receipt = native_root / "native-tree.json"
    process = spawn_owned(
        _chain(native_root, root_exits=True), receipt_path=receipt, identity=identity
    )
    job = getattr(process, "native_job")
    try:
        _wait_file(native_root / "child.pid")
        assert process.wait(timeout=5) == 0
        assert job.active() >= 1
        reopened = reopen_job(
            json.loads(receipt.read_bytes()), pid=process.pid, identity=identity
        )
        assert reopened is not None
        try:
            assert reopened.active() >= 1
            assert reopened.stop(deadline=time.monotonic() + 5)
        finally:
            reopened.close()
        assert job.active() == 0
    finally:
        job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


def test_root_death_last_job_close_cannot_leak_child(native_root: Path) -> None:
    """Clean managed children when the root and last job handle close."""
    process = spawn_owned(_chain(native_root))
    job = getattr(process, "native_job")
    try:
        _wait_file(native_root / "child.pid")
        # Reproduce wrapper-only kill, while retaining kernel ownership for proof.
        process.kill()
        process.wait(timeout=5)
        assert job.active() > 0
        assert job.stop(deadline=time.monotonic() + 5)
        assert job.active() == 0
    finally:
        job.stop(deadline=time.monotonic() + 5)
        job.close()


def test_reused_pid_or_wrong_attempt_never_signals(native_root: Path) -> None:
    """Refuse PID reuse or a mismatched attempt without sending a signal."""
    identity = {"run_id": "run", "task_id": "task", "attempt": 1}
    process = spawn_owned(
        [sys.executable, "-B", "-c", "import time;time.sleep(60)"], identity=identity
    )
    job = getattr(process, "native_job")
    facts = getattr(process, "native_facts")
    try:
        with pytest.raises(NativeControlError):
            reopen_job(facts, pid=process.pid, identity={**identity, "attempt": 2})
        with pytest.raises(NativeControlError):
            reopen_job({**facts, "birth_id": "1"}, pid=process.pid, identity=identity)
        assert process.poll() is None
    finally:
        job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


def test_controller_death_fence_is_inherited_before_execution(
    native_root: Path,
) -> None:
    """Inherit the ownership fence before starting the target."""
    tools = Path(__file__).resolve().parents[2] / "tools"
    controller = native_root / "outer.py"
    controller.write_text(
        "import os,sys,time;sys.path.insert(0," + repr(str(tools)) + ");"
        "from pf_native_control import spawn_owned;"
        "p=spawn_owned([sys.executable,'-B','-c',"
        + repr(
            "import pathlib,time;pathlib.Path("
            + repr(str(native_root / "started"))
            + ").write_text('yes');time.sleep(60)"
        )
        + "],receipt_path=__import__('pathlib').Path("
        + repr(str(native_root / "owner.json"))
        + "),identity={'attempt':1});"
        "time.sleep(60)",
        encoding="utf-8",
    )
    outer = spawn_owned([sys.executable, "-B", str(controller)])
    outer_job = getattr(outer, "native_job")
    try:
        _wait_file(native_root / "started")
        facts = json.loads((native_root / "owner.json").read_bytes())
        child_job = reopen_job(facts, pid=facts["pid"], identity={"attempt": 1})
        assert child_job is not None
        try:
            # Outer controller death closes its handle; inner inherited handle
            # still fences the exact child until the enclosing Job removes it.
            assert outer_job.stop(deadline=time.monotonic() + 5)
            outer.wait(timeout=5)
            assert child_job.active() == 0
        finally:
            child_job.stop(deadline=time.monotonic() + 5)
            child_job.close()
    finally:
        outer_job.stop(deadline=time.monotonic() + 5)
        outer.wait(timeout=5)
        outer_job.close()


def test_image_rejects_drift_and_requires_external_expected_pins(
    native_root: Path,
) -> None:
    """Reject image drift and require an independently expected source pin."""
    import hashlib

    from pf_native_control import NativeImage

    source = native_root / "entry.py"
    source.write_bytes(b"value = 7\n")
    expected = {"entry.py": hashlib.sha256(b"value = 7\n").hexdigest()}
    image = NativeImage(native_root, expected)
    source.write_bytes(b"value = 99\n")
    assert image.read("entry.py") == b"value = 7\n"
    with pytest.raises(NativeControlError):
        NativeImage(native_root, expected)
    with pytest.raises(NativeControlError):
        NativeImage(native_root, {"../escape.py": expected["entry.py"]})


def test_image_direct_alias_lazy_import_resource_and_pyc(native_root: Path) -> None:
    """Read captured aliases, lazy imports and resources from the image."""
    import hashlib

    payload = {
        "src/captured_pkg/__init__.py": b"from .lazy import value\n",
        "src/captured_pkg/lazy.py": b"value = 7\n",
        "tools/entry.py": b"value = 8\n",
        "resource.txt": b"accepted resource\n",
    }
    for name, raw in payload.items():
        target = native_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    pins = {name: hashlib.sha256(raw).hexdigest() for name, raw in payload.items()}
    script = r"""
import importlib.util,json,pathlib,sys
from pf_native_control import NativeImage,NativeControlError
root=pathlib.Path(sys.argv[1]); pins=json.loads(sys.argv[2]); image=NativeImage(root,pins)
(root/'src/captured_pkg/lazy.py').write_text('value=99')
(root/'tools/entry.py').write_text('value=99')
(root/'resource.txt').write_text('changed')
(root/'tools/injected.py').write_text('raise AssertionError(\"uncaptured code ran\")')
(root/'tools/__pycache__').mkdir()
(root/'tools/__pycache__/entry.cpython-314.pyc').write_bytes(b'untrusted')
sys.path.insert(0,str(root/'src'));sys.path.insert(0,str(root/'tools'))
image.activate()
import captured_pkg
assert captured_pkg.value==7
spec=importlib.util.spec_from_file_location('direct_alias',root/'tools/entry.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
assert module.value==8
assert (root/'resource.txt').read_text()=='accepted resource\n'
try: import injected
except NativeControlError: pass
else: raise AssertionError('uncaptured module admitted')
try: (root/'resource.txt').write_text('old Core write')
except NativeControlError: pass
else: raise AssertionError('payload mutation admitted')
print('image verified')
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(native_root), json.dumps(pins)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "image verified"


def test_operation_lease_releases_at_idle_and_refuses_epoch_drift(
    native_root: Path,
) -> None:
    """Release idle operation ownership and refuse a changed epoch."""
    from pf_native_control import NativeControl

    guard, epoch = native_root / "guard", native_root / "epoch"
    control = NativeControl(guard, epoch, "accepted-epoch")
    assert not guard.exists() and not epoch.exists()
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted-epoch")
    with control.operation():
        with pytest.raises(NativeControlError):
            with control.exclusive(deadline=time.monotonic() + 0.1):
                raise AssertionError("lock upgrade")
    # Idle releases all request leases; update can acquire immediately.
    with control.exclusive(deadline=time.monotonic() + 0.1):
        epoch.write_bytes(b"next-epoch")
    with pytest.raises(NativeControlError):
        with control.operation(deadline=time.monotonic() + 0.1):
            raise AssertionError("stale operation admitted")


@pytest.mark.parametrize("mode", ["unadopted", "acquired", "nested"])
@pytest.mark.parametrize("boundary", ["entry", "service"])
def test_native_entry_preserves_frozen_error_and_releases_lease(
    native_root: Path,
    mode: str,
    boundary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve a frozen error and release the native entry lease."""
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class FrozenError(Exception):
        code: str

    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    control = p.NativeControl(guard, epoch, "accepted")
    entry = p.NativeEntry(
        native_root, None, None, None if mode == "unadopted" else control
    )
    monkeypatch.setattr(p, "_ENTRY", entry)
    operation = entry.operation if boundary == "entry" else p.operation_lease
    error = FrozenError("snapshot_not_fresh")
    life = None
    try:
        with operation() as held:
            assert held is (entry if boundary == "entry" else None)
            life = p._OPERATION_LIFETIME.get()
            if mode == "unadopted":
                assert p._CONTROL_LEASE.get() is None
                assert life is None
            else:
                assert p._CONTROL_LEASE.get() is control
                assert life is not None and life.active
            if mode == "nested":
                try:
                    with operation():
                        raise error
                except FrozenError as caught:
                    assert caught is error
                    assert p._CONTROL_LEASE.get() is control
                    assert life is not None and life.active
                    raise
            raise error
    except FrozenError as caught:
        assert caught is error
        assert caught.code == "snapshot_not_fresh"
    else:
        raise AssertionError("domain error suppressed")
    assert p._CONTROL_LEASE.get() is None
    assert p._OPERATION_LIFETIME.get() is None
    if life is not None:
        assert not life.active
    with control.exclusive(deadline=time.monotonic() + 0.1):
        pass


def test_shared_requests_exclude_update_within_deadline(native_root: Path) -> None:
    """Hold shared requests until the independently timed update is refused."""
    import threading

    from pf_native_control import NativeControl

    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    control = NativeControl(guard, epoch, "accepted")
    outcomes: list[str | float] = []

    def contend() -> None:
        with control.operation(deadline=time.monotonic() + 0.1):
            outcomes.append("shared")
        before = time.monotonic()
        with pytest.raises(NativeControlError):
            with control.exclusive(deadline=before + 0.05):
                outcomes.append("bad exclusive")
        outcomes.append(time.monotonic() - before)

    with control.operation():
        thread = threading.Thread(target=contend)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert outcomes[0] == "shared"
    elapsed = outcomes[1]
    assert isinstance(elapsed, float) and 0.04 <= elapsed < 0.2


def test_operation_lease_excludes_independent_update_process(native_root: Path) -> None:
    """Exclude an independent updater during a retained operation lease."""
    from pf_native_control import NativeControl

    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    control = NativeControl(guard, epoch, "accepted")
    script = """
import pathlib,sys,time
from pf_native_control import NativeControl,NativeControlError
c=NativeControl(pathlib.Path(sys.argv[1]),pathlib.Path(sys.argv[2]),'accepted')
try:
    with c.exclusive(deadline=time.monotonic()+0.1): pass
except NativeControlError: sys.exit(42)
"""
    command = [sys.executable, "-B", "-c", script, str(guard), str(epoch)]
    with control.operation():
        child = subprocess.run(
            command,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            timeout=5,
        )
        assert child.returncode == 42, child.stderr
    child = subprocess.run(
        command,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        timeout=5,
    )
    assert child.returncode == 0, child.stderr


def test_storage_context_reselects_owners_and_rejects_stale_selection(
    native_root: Path,
) -> None:
    """Select the current owners and reject stale storage context."""
    from processforge_core.composition import (
        build_configuration_provider,
        build_storage_migration_host,
    )
    from processforge_core.maintenance.contracts import MaintenanceError
    from processforge_core.runtime.execution_admission import ExecutionAdmission

    project, workplace = native_root / "project", native_root / "workplace"
    (project / ".pf").mkdir(parents=True)
    (project / ".pf/process-forge.yaml").write_text("project:\n  id: stable-project\n")
    workplace.mkdir()
    (workplace / "workplace.yaml").write_text("id: stable-workplace\n")
    device = native_root / "device.yaml"
    host = build_storage_migration_host(
        project_root=project,
        workplace_root=workplace,
        device_config_path=device,
        configuration=build_configuration_provider(
            project_root=project, workplace_root=workplace, device_config_path=device
        ),
        offline_confirmed=True,
    )
    before = host.context
    identity = workplace / "data/accounting/identity.json"
    identity.parent.mkdir(parents=True)
    identity.write_text('{"origin_id": "accounting-owner"}')
    after = host.context
    assert before != after
    assert any(kind == "accounting" for kind, _path in before.unqualified_targets)
    assert not after.unqualified_targets
    with ExecutionAdmission().maintenance(project, workplace):
        assert host.service._proof(after).state == "proven"
        with pytest.raises(MaintenanceError, match="storage_safety_unavailable"):
            host.service._proof(before)
        (workplace / "workplace.yaml").write_text("id: other-workplace\n")
        with pytest.raises(MaintenanceError, match="storage_safety_unavailable"):
            host.service._proof(after)


def test_selected_cmd_round_trips_literal_argv_without_injection(
    native_root: Path,
) -> None:
    """Pass literal command arguments through the selected Windows boundary."""
    fake = native_root / "fake executable.py"
    received = native_root / "received.json"
    fake.write_text(
        "import json,pathlib,sys;"
        "pathlib.Path(__file__).with_name('received.json').write_text("
        "json.dumps(sys.argv[1:]),encoding='utf-8')",
        encoding="utf-8",
    )
    selected = native_root / "selected shim.cmd"
    selected.write_text(
        f'@echo off\n"{sys.executable}" -B "{fake}" %*\n', encoding="utf-8"
    )
    arguments = [
        "with spaces",
        'embedded"quote',
        "",
        "trailing\\",
        "space and trailing\\\\",
        'slashes\\\\"quote\\',
        "%!^&|<>()",
        "%W272_LITERAL%",
        "!W272_LITERAL!",
        'space %W272_LITERAL% !W272_LITERAL! ^&|<>() "quote" \\',
        "& echo injected>side-effect.txt &",
        '"& echo injected>side-effect.txt & rem "',
        '%W272_LITERAL%" & echo injected>side-effect.txt & "!W272_LITERAL!',
        "tab\tand (parentheses)",
    ]
    environment = {
        **os.environ,
        "PF_CODEX_EXECUTABLE": str(selected),
        "W272_LITERAL": "expanded & echo injected>side-effect.txt &",
    }
    process = spawn_owned(
        [environment["PF_CODEX_EXECUTABLE"], *arguments],
        cwd=native_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    job = getattr(process, "native_job")
    try:
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 0, (stdout, stderr)
        assert received.is_file(), (stdout, stderr)
        assert json.loads(received.read_text(encoding="utf-8")) == arguments
        assert not (native_root / "side-effect.txt").exists()
        assert job.active() == 0
    finally:
        job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


def test_actual_codex_cmd_wrapper_contains_live_native_grandchild(
    native_root: Path,
) -> None:
    """Keep the wrapper's live native grandchild within its ownership."""
    child = native_root / "sleeper.py"
    child.write_text(
        "import os,pathlib,time;pathlib.Path(__file__).with_suffix('.pid').write_text(str(os.getpid()));time.sleep(60)",
        encoding="utf-8",
    )
    fake = native_root / "fake_codex.py"
    fake.write_text(
        "import subprocess,sys;sys.stdin.buffer.read();subprocess.Popen([sys.executable,'-B',"
        + repr(str(child))
        + "])",
        encoding="utf-8",
    )
    command = native_root / "codex.cmd"
    command.write_text(
        '@echo off\n"' + sys.executable + '" -B "' + str(fake) + '" %*\n',
        encoding="utf-8",
    )
    for name, body in (
        ("prompt.md", "fixture only"),
        ("capsule.yaml", "{}"),
        ("access.json", "{}"),
    ):
        (native_root / name).write_text(body, encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("PF_")}
    environment.update(
        PYTHONDONTWRITEBYTECODE="1",
        PF_CODEX_EXECUTABLE=str(command),
        PF_AGENT_MODEL="fixture-no-model",
        PF_PROJECT_ROOT=str(native_root),
        PF_AGENT_EXIT_PATH=str(native_root / "exit.json"),
    )
    wrapper = Path(__file__).resolve().parents[2] / "tools/codex_exec_worker.py"
    with (
        (native_root / "stdout.log").open("wb") as stdout,
        (native_root / "stderr.log").open("wb") as stderr,
    ):
        process = spawn_owned(
            [
                sys.executable,
                "-B",
                str(wrapper),
                "--worker-prompt",
                str(native_root / "prompt.md"),
                "--capsule",
                str(native_root / "capsule.yaml"),
                "--workspace-access",
                str(native_root / "access.json"),
                "--output",
                str(native_root / "report.md"),
            ],
            env=environment,
            stdout=stdout,
            stderr=stderr,
        )
    job = getattr(process, "native_job")
    try:
        _wait_file(native_root / "sleeper.pid")
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.1)
        assert not (native_root / "exit.json").exists()
        assert job.active() >= 2
        assert job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        assert job.active() == 0
    finally:
        job.stop(deadline=time.monotonic() + 5)
        process.wait(timeout=5)
        job.close()


LEAF_SOURCE = (
    b'"""Trusted fixture leaf; not the production control leaf."""\n'
    + p.BEGIN
    + b"_PUBLICATION_SEAL = None\n"
    + p.END
    + b"VALUE = 'source'\n"
)


def test_mcp_request_holds_real_lease_and_idle_releases(
    native_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retain the real lease during MCP dispatch and release it at idle."""
    from pf_runtime import mcp_server

    guard, epoch = native_root / "guard", native_root / "epoch"
    guard.write_bytes(b"0")
    epoch.write_bytes(b"accepted")
    control = p.NativeControl(guard, epoch, "accepted")
    entry = p.NativeEntry(native_root, None, None, control)
    monkeypatch.setattr(p, "_ENTRY", entry)
    calls = []

    def handler(*args: Any) -> dict[str, Any]:
        assert p._CONTROL_LEASE.get() is control
        calls.append("request")
        return {"accepted": True}

    monkeypatch.setattr(mcp_server, "_respond_in_operation", handler)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    assert mcp_server.respond(request, native_root, "", None) == {"accepted": True}
    # A process-lifetime MCP object owns no lease between requests.
    with control.exclusive(deadline=time.monotonic() + 0.1):
        epoch.write_bytes(b"replaced")
    refused = mcp_server.respond(request, native_root, "", None)
    assert refused is not None and refused["result"]["isError"] is True
    assert "execution_activity_unknown" in refused["result"]["content"][0]["text"]
    assert calls == ["request"]


def build(payload: dict[str, bytes] | None = None) -> Any:
    """Create a deterministic in-memory publication."""
    return p.build_publication(
        payload
        or {
            p.LEAF: LEAF_SOURCE,
            p.INVENTORY: b"source inventory placeholder\n",
            "src/fixture_core.py": b"VALUE = 'accepted source'\n",
            "VERSION": b"1.3.0-alpha6\n",
            "resources/data.txt": b"resource\n",
        },
        version="1.3.0-alpha6",
        source={"vcs": "git", "commit": "a" * 40, "dirty": False},
        generated_at="2026-10-24T00:00:00Z",
    )


def test_qualified_publication_probes_actual_owned_backend_without_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Probe the real owned backend without creating publication files."""
    candidate = build(
        {
            p.LEAF: Path(p.__file__).read_bytes(),
            p.INVENTORY: b"source\n",
            "VERSION": b"1.3.0-alpha6\n",
        }
    )
    root = fixture_root(candidate)
    publication = p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])
    assert publication is not None
    monkeypatch.setattr(p, "_ENTRY", p.NativeEntry(root, publication, None, None))
    before = set(root.rglob("*"))
    assert p.supports_owned_execution() is True
    assert set(root.rglob("*")) == before


def fixture_root(candidate: Any) -> Path:
    """Write only an explicitly owned fixture, without OS tempfile/ACL setup."""
    root = Path(os.environ["W3_FIXTURE_ROOT"]) / "publication" / uuid4().hex
    root.mkdir(parents=True)
    for path, raw in candidate.payload.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    (root / p.MANIFEST).write_bytes(candidate.manifest)
    return root


def encode(data: dict[str, Any]) -> bytes:
    """Change JSON formatting without changing semantic projection."""
    return json.dumps(data, separators=(",", ":")).encode()


def test_sealing_is_acyclic_and_second_build_idempotent() -> None:
    """Seal an acyclic inventory and reproduce it on a second build."""
    candidate = build()
    repeated = build(dict(candidate.payload))
    assert dict(repeated.payload) == dict(candidate.payload)
    assert repeated.manifest == candidate.manifest
    changed = dict(candidate.payload)
    changed[p.LEAF] = p._sealed_leaf(changed[p.LEAF], "b" * 64)
    changed[p.INVENTORY] = p.inventory_bytes(changed)
    final = p._manifest(
        changed,
        version="1.3.0-alpha6",
        source={"vcs": "git", "commit": "a" * 40, "dirty": False},
        generated_at="2026-10-24T00:00:00Z",
    )
    assert p.digest(final) != p.digest(candidate.manifest)
    assert p.projection(final) == p.projection(candidate.manifest)
    assert changed[p.INVENTORY] != candidate.payload[p.INVENTORY]
    with pytest.raises(TypeError):
        candidate.payload["new"] = b"bad"


def test_original_single_exclusion_has_transitive_inventory_cycle() -> None:
    """Detect the inventory cycle caused by the former single exclusion."""
    candidate = build()
    data = p.parse_manifest(candidate.manifest)
    data["files"] = [r for r in data["files"] if r["relative_path"] != p.LEAF]
    naive_pin = p.digest(p.canonical_json(data))
    payload = dict(candidate.payload)
    payload[p.LEAF] = p._sealed_leaf(payload[p.LEAF], naive_pin)
    payload[p.INVENTORY] = p.inventory_bytes(payload)
    row = next(r for r in data["files"] if r["relative_path"] == p.INVENTORY)
    row.update(size=len(payload[p.INVENTORY]), sha256=p.digest(payload[p.INVENTORY]))
    assert p.digest(p.canonical_json(data)) != naive_pin


def test_old_copy_and_manifest_reserialization_accepts_without_new_script() -> None:
    """Accept the old copy and reserialized manifest through existing readers."""
    candidate = build()
    root = fixture_root(candidate)
    data = p.parse_manifest(candidate.manifest)
    data["files"].reverse()
    (root / p.MANIFEST).write_bytes(encode(data))
    accepted = p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])
    assert accepted is not None
    assert dict(accepted.payload) == dict(candidate.payload)
    assert accepted.projection_sha256 == candidate.projection_sha256
    assert not (root / "runtime").exists()
    assert not (root / "guard").exists()


def test_payload_tamper_refuses_and_captured_bytes_survive_drift() -> None:
    """Refuse payload changes while preserving accepted captured bytes."""
    candidate = build()
    root = fixture_root(candidate)
    accepted = p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])
    assert accepted is not None
    (root / "src/fixture_core.py").write_bytes(b"tampered\n")
    assert (
        accepted.payload["src/fixture_core.py"]
        == candidate.payload["src/fixture_core.py"]
    )
    with pytest.raises(p.Refusal, match="payload_drift|read_limit"):
        p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])


@pytest.mark.parametrize("field", ["version", "source", "generated_at", "files"])
def test_manifest_repin_from_current_files_cannot_create_authority(field: str) -> None:
    """Refuse to establish authority by repinning the current files."""
    candidate = build()
    root = fixture_root(candidate)
    data = p.parse_manifest(candidate.manifest)
    if field == "files":
        data[field] = [r for r in data[field] if r["relative_path"] != "VERSION"]
    elif field == "source":
        data[field] = {"commit": "b" * 40}
    else:
        data[field] = "changed"
    (root / p.MANIFEST).write_bytes(encode(data))
    with pytest.raises(p.Refusal, match="publication_drift"):
        p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])


def test_derived_inventory_is_not_an_unchecked_exemption() -> None:
    """Verify derived inventory entries within the retained authority."""
    candidate = build()
    root = fixture_root(candidate)
    malicious = b"forged inventory\n"
    data = p.parse_manifest(candidate.manifest)
    row = next(r for r in data["files"] if r["relative_path"] == p.INVENTORY)
    row.update(size=len(malicious), sha256=p.digest(malicious))
    raw = encode(data)
    assert p.projection(raw) == p.projection(candidate.manifest)
    (root / p.MANIFEST).write_bytes(raw)
    (root / p.INVENTORY).write_bytes(malicious)
    with pytest.raises(p.Refusal, match="derived_inventory_drift"):
        p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])


def test_trusted_leaf_entry_still_compares_exact_captured_source() -> None:
    """Require exact captured bytes at the trusted leaf entry."""
    candidate = build()
    root = fixture_root(candidate)
    data = p.parse_manifest(candidate.manifest)
    row = next(r for r in data["files"] if r["relative_path"] == p.LEAF)
    row["sha256"] = "a" * 64
    (root / p.MANIFEST).write_bytes(encode(data))
    with pytest.raises(p.Refusal, match="payload_drift"):
        p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])


def test_duplicate_keys_rows_and_aliases_refuse_before_overwrite() -> None:
    """Refuse duplicate keys, rows and aliases before any overwrite."""
    candidate = build()
    with pytest.raises(p.Refusal):
        p.parse_manifest(
            candidate.manifest.replace(
                b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'
            )
        )
    for alias in ("VERSION", "version"):
        data = p.parse_manifest(candidate.manifest)
        data["files"].append({"relative_path": alias, "size": 0, "sha256": "a" * 64})
        with pytest.raises(p.Refusal, match="duplicate_path"):
            p.projection(encode(data))


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "/x",
        "C:/x",
        "x\\y",
        "x//y",
        "x/./y",
        "x:ads",
        "nul.txt",
        "x. ",
        "x\0y",
        "e\u0301.txt",
    ],
)
def test_unsafe_paths_refuse(path: str) -> None:
    """Refuse unsafe paths while validating the captured image."""
    with pytest.raises(p.Refusal):
        p.safe_path(path)


def test_file_directory_collision_and_bytecode_rows_refuse() -> None:
    """Reject file-directory collisions and unapproved bytecode entries."""
    candidate = build()
    data = p.parse_manifest(candidate.manifest)
    data["files"].append({"relative_path": "src", "size": 0, "sha256": "a" * 64})
    with pytest.raises(p.Refusal, match="file_directory_collision"):
        p.projection(encode(data))
    for path in (p.MANIFEST, "src/module.pyc", "src/module.pyo"):
        data = p.parse_manifest(candidate.manifest)
        data["files"].append({"relative_path": path, "size": 0, "sha256": "a" * 64})
        with pytest.raises(p.Refusal, match="excluded_or_bytecode_entry"):
            p.projection(encode(data))


def test_unsealed_unsupported_reads_do_not_touch_or_create_root() -> None:
    """Keep unsupported unsealed reads free of root creation and other writes."""
    root = Path(os.environ["W3_FIXTURE_ROOT"]) / "publication" / uuid4().hex
    unknown = LEAF_SOURCE.replace(b"None", b"('pf.publication.v999', 'unsupported')")
    for leaf in (b"VALUE = 'legacy'\n", LEAF_SOURCE, unknown):
        assert p.accept_publication(root, trusted_leaf=leaf) is None
        assert not root.exists()
    with pytest.raises(p.Refusal):
        p.accept_publication(
            root,
            trusted_leaf=LEAF_SOURCE.replace(b"None", b"('pf.publication.v1', 'bad')"),
        )
    with pytest.raises(p.Refusal):
        p.accept_publication(root, trusted_leaf=build().payload[p.LEAF])
    assert not root.exists()


@pytest.mark.parametrize("relative", ["src/fixture_core.py", p.LEAF])
def test_source_compile_ignores_actual_unchecked_pyc(relative: str) -> None:
    """Compile accepted source without trusting nearby unchecked bytecode."""
    candidate = build()
    root = fixture_root(candidate)
    source = root / relative
    cache = Path(importlib.util.cache_from_source(str(source)))
    cache.parent.mkdir(parents=True)
    poison = compile("VALUE = 'unchecked pyc'", str(source), "exec")
    cache.write_bytes(
        importlib.util.MAGIC_NUMBER
        + struct.pack("<I", 1)
        + b"\0" * 8
        + marshal.dumps(poison)
    )
    spec = importlib.util.spec_from_file_location("fixture_untrusted_loader", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.VALUE == "unchecked pyc"  # -B does not disable pyc reads.
    accepted = p.accept_publication(root, trusted_leaf=candidate.payload[p.LEAF])
    assert accepted is not None
    namespace: dict[str, Any] = {}
    exec(
        compile(
            accepted.payload[relative],
            str(source),
            "exec",
            dont_inherit=True,
        ),
        namespace,
    )
    assert namespace["VALUE"] == ("source" if relative == p.LEAF else "accepted source")
    leaf_namespace: dict[str, Any] = {}
    exec(
        compile(candidate.payload[p.LEAF], p.LEAF, "exec", dont_inherit=True),
        leaf_namespace,
    )
    assert leaf_namespace["_PUBLICATION_SEAL"] == (
        p.SEAL_KIND,
        candidate.projection_sha256,
    )


def test_canonicalization_precedes_freeze_and_source_is_unchanged() -> None:
    """Canonicalize before freezing while preserving the original source."""
    candidate = build()
    source = dict(candidate.payload)
    source[p.LEAF] = LEAF_SOURCE.replace(b"\n", b"\r\n")
    source["resources/data.txt"] = b"a\r\nb\r\n"
    original = dict(source)
    staged = {path: p.canonical_release_bytes(raw) for path, raw in source.items()}
    sealed = build(staged)
    assert source == original
    assert b"\r\n" not in sealed.payload[p.LEAF]
    assert sealed.payload["resources/data.txt"] == b"a\nb\n"
    assert p.canonical_release_bytes(b"binary\0\r\n") == b"binary\0\r\n"


def test_real_packager_freezes_before_zip_and_freshness_replays(
    native_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Freeze real package content before zipping and replay its root proof."""
    import hashlib

    import processforge as cli

    payload = {
        p.LEAF: LEAF_SOURCE,
        p.INVENTORY: b"unsealed inventory\n",
        "VERSION": b"1.3.0-alpha6\r\n",
        "docs/example.txt": b"before\r\n",
    }
    selected = []
    for name, content in payload.items():
        target = native_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        selected.append((name, target))
    source = {"commit": "a" * 40, "dirty": False}
    generated_at = "2026-10-24T00:00:00Z"
    frozen, core_manifest = cli._sealed_release_payload(
        selected, version="1.3.0-alpha6", source=source, generated_at=generated_at
    )
    assert (native_root / p.LEAF).read_bytes() == LEAF_SOURCE
    assert frozen["docs/example.txt"] == b"before\n"
    (native_root / "docs/example.txt").write_bytes(b"after freeze")
    archive = native_root / "fixture.zip"
    rows = cli.write_release_zip(
        archive,
        [],
        1761264000,
        extra_entries=[
            *frozen.items(),
            (
                p.MANIFEST,
                (json.dumps(core_manifest, indent=2, sort_keys=True) + "\n").encode(),
            ),
        ],
    )
    with zipfile.ZipFile(archive) as opened:
        assert opened.read("docs/example.txt") == b"before\n"
        assert {
            (item.create_system, item.external_attr >> 16) for item in opened.infolist()
        } == {(3, 0o100644)}
        for row in rows:
            assert row["sha256"] == hashlib.sha256(opened.read(row["path"])).hexdigest()
    # Freshness is a deterministic rebuild, including both generated entries.
    (native_root / "docs/example.txt").write_bytes(frozen["docs/example.txt"])
    monkeypatch.setattr(cli, "expected_release_files_from_root", lambda root: selected)
    sidecar = {
        "version": "1.3.0-alpha6",
        "source": source,
        "build": {"generated_at": generated_at},
    }
    expected = cli.expected_release_manifest_from_root(native_root, sidecar)
    assert expected == {row["path"]: row["sha256"] for row in rows}
    for name, raw in frozen.items():
        (native_root / name).write_bytes(raw)
    assert cli.expected_release_manifest_from_root(native_root, sidecar) == expected
    (native_root / "docs/example.txt").write_bytes(b"drift")
    assert cli.expected_release_manifest_from_root(native_root, sidecar) != expected


def test_real_packager_rejects_duplicates_before_mapping(native_root: Path) -> None:
    """Reject duplicate source entries before collapsing them into a mapping."""
    import processforge as cli

    target = native_root / "x"
    target.write_bytes(b"x")
    with pytest.raises(p.Refusal, match="duplicate_path"):
        cli._sealed_release_payload(
            [("VERSION", target), ("version", target)],
            version="fixture",
            source={},
            generated_at="fixture",
        )


def _fixture_publication(version: str = "1.3.0-alpha6") -> p.Build:
    source_root = Path(__file__).resolve().parents[2]
    payload = {}
    for directory in ("src", "tools", "schemas", "bin"):
        for path in (source_root / directory).rglob("*"):
            if (
                path.is_file()
                and path.suffix in {".py", ".json", ".yaml", ".txt", ".md"}
                and "__pycache__" not in path.parts
            ):
                payload[path.relative_to(source_root).as_posix()] = path.read_bytes()
    payload["VERSION"] = (version + "\n").encode()
    payload[p.INVENTORY] = b""
    return p.build_publication(
        payload,
        version=version,
        source={"commit": "f" * 40, "dirty": False},
        generated_at="fixture",
    )


@pytest.mark.parametrize("entry_name", ["cli", "service", "core"])
def test_actual_trusted_entry_captures_leaf_core_aliases_and_resources(
    native_root: Path,
    entry_name: str,
) -> None:
    """Capture Core leaf modules, aliases and resources at the trusted entry."""
    import processforge as cli

    assert p.__file__ is not None
    payload = {
        p.LEAF: Path(p.__file__).read_bytes(),
        p.INVENTORY: b"source inventory\n",
        "src/fixture_core.py": b"VALUE = 'accepted'\n",
        "src/processforge_core/__init__.py": b"VALUE = 'accepted Core'\n",
        "docs/data.txt": b"accepted resource\n",
        "VERSION": b"1.3.0-alpha6\n",
    }
    if entry_name in {"service", "core"}:
        # Exercise the complete existing service/Legacy bridge, not an extracted
        # preamble with synthetic Core.
        payload.update(_fixture_publication().payload)
    candidate = build(payload)
    for name, raw in candidate.payload.items():
        path = native_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    (native_root / p.MANIFEST).write_bytes(candidate.manifest)
    cached = [p.LEAF, "src/fixture_core.py"]
    if entry_name == "cli":
        cached.append("src/processforge_core/__init__.py")
    else:
        cached.append("src/processforge_core/bootstrap.py")
    for name in cached:
        source = native_root / name
        cache = Path(importlib.util.cache_from_source(str(source)))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(
            importlib.util.MAGIC_NUMBER
            + struct.pack("<I", 1)
            + b"\0" * 8
            + marshal.dumps(
                compile(
                    "raise RuntimeError('unchecked cache executed')",
                    str(source),
                    "exec",
                )
            )
        )
    assert cli.__file__ is not None
    if entry_name == "cli":
        preamble = (
            Path(cli.__file__)
            .read_text(encoding="utf-8")
            .split("if TYPE_CHECKING:", 1)[0]
        )
        entry = native_root / "tools/fixture-entry.py"
    else:
        preamble = """
import importlib.util,json,sys
from pathlib import Path
_native_root = Path(__file__).absolute().parents[1]
sys.path[:0] = [str(_native_root / 'src'), str(_native_root / 'tools')]
"""
        if entry_name == "core":
            preamble += """
from processforge_core import bootstrap_runtime
assert 'processforge' not in sys.modules
assert not any(n.startswith(('pf_cli', 'pf_runtime')) for n in sys.modules)
runtime = bootstrap_runtime(__file__)
"""
        else:
            preamble += """
from pf_runtime import service
from processforge_core import bootstrap_runtime
runtime = bootstrap_runtime(__file__)
assert runtime.service is service
assert hasattr(service, 'RuntimeProcess')
"""
        preamble += """
assert runtime.core is sys.modules['processforge']
assert runtime.core is sys.modules['processforge_core._legacy_processforge']
assert runtime.service.host is runtime.host
assert bootstrap_runtime(__file__).core is runtime.core
_native_module = sys.modules['pf_native_control']
_native_entry = _native_module.current_entry()
"""
        entry = native_root / "tools/fixture-entry.py"
    entry.write_text(
        preamble
        + """
sys.path.insert(0, str(_native_root / "src"))
import processforge_core
if hasattr(processforge_core, 'VALUE'):
    assert processforge_core.VALUE == 'accepted Core'
import fixture_core
with _native_module._PHYSICAL_OPEN(_native_root / "src/fixture_core.py", "wb") as target:
    target.write(b"raise RuntimeError('drift executed')")
spec = importlib.util.spec_from_file_location("captured_direct_alias", _native_root / "src/fixture_core.py")
alias = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alias)
print(json.dumps({"normal": fixture_core.VALUE, "alias": alias.VALUE,
    "resource": (_native_root / "docs/data.txt").read_text(),
    "publication": _native_entry.publication.projection_sha256}))
""",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-B", str(entry)],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "normal": "accepted",
        "alias": "accepted",
        "resource": "accepted resource\n",
        "publication": candidate.projection_sha256,
    }
    assert not (native_root / "runtime").exists()
    if entry_name == "core":
        (native_root / "src/fixture_core.py").write_bytes(
            candidate.payload["src/fixture_core.py"]
        )
        # A completed/unqualified Core cannot be retrospectively promoted.
        refused = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys,types; from pathlib import Path; "
                "root=Path(sys.argv[1]); "
                "sys.path[:0]=[str(root/'tools'),str(root/'src')]; "
                "m=types.ModuleType('processforge_core'); "
                "exec('VALUE = 1',m.__dict__); "
                "sys.modules[m.__name__]=m; from pf_runtime import service",
                str(native_root),
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert refused.returncode != 0
        assert "execution_activity_unknown" in refused.stderr
        initializer = native_root / "src/processforge_core/__init__.py"
        unqualified = (
            initializer.read_bytes()
            + b"\nraise AssertionError('unqualified business ran')\n"
        )
        cache = Path(importlib.util.cache_from_source(str(initializer)))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(
            importlib.util.MAGIC_NUMBER
            + struct.pack("<I", 1)
            + b"\0" * 8
            + marshal.dumps(compile(unqualified, str(initializer), "exec"))
        )
        refused = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; sys.path[:0]=sys.argv[1:]; import processforge_core",
                str(native_root / "src"),
                str(native_root / "tools"),
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert refused.returncode != 0
        assert "execution_activity_unknown" in refused.stderr
        assert "unqualified business ran" not in refused.stderr


def test_publication_read_exclusion_blocks_an_old_uncooperative_writer(
    native_root: Path,
) -> None:
    """Block an independent legacy writer while retaining the read exclusion."""
    candidate = build()
    for name, raw in candidate.payload.items():
        path = native_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    (native_root / p.MANIFEST).write_bytes(candidate.manifest)
    with p._publication_read_exclusion(native_root):
        with pytest.raises(PermissionError):
            (native_root / "src/fixture_core.py").write_bytes(b"overwrite")
    (native_root / "src/fixture_core.py").write_bytes(b"after capture")


def test_fixture_archive_passes_unchanged_validator_and_real_root_freshness(
    native_root: Path,
) -> None:
    """Pass the existing archive validator and recheck actual root freshness."""
    import processforge as cli

    assert cli.__file__ is not None
    product = Path(cli.__file__).parent
    source = native_root / "source"
    source.mkdir()
    payload = {
        p.LEAF: LEAF_SOURCE,
        p.INVENTORY: b"old inventory\n",
        "VERSION": b"1.3.0-alpha6\n",
        "docs/example.txt": b"fixture\n",
        "tools/validate-process-forge-checksums.py": (
            product / "validate-process-forge-checksums.py"
        ).read_bytes(),
    }
    files = []
    for name, raw in payload.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        files.append((name, path))
    provenance = {"commit": "b" * 40, "dirty": False}
    generated = "2026-10-24T00:00:00Z"
    frozen, manifest = cli._sealed_release_payload(
        files,
        version="1.3.0-alpha6",
        source=provenance,
        generated_at=generated,
    )
    archive = native_root / "fixture.zip"
    rows = cli.write_release_zip(
        archive,
        [],
        1761264000,
        extra_entries=[
            *frozen.items(),
            (
                p.MANIFEST,
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
            ),
        ],
    )
    extracted = native_root / "extracted"
    with zipfile.ZipFile(archive) as opened:
        opened.extractall(extracted)
    checked = subprocess.run(
        [
            sys.executable,
            "-B",
            str(extracted / "tools/validate-process-forge-checksums.py"),
            "--root",
            str(extracted),
            "--check",
        ],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    accepted = p.accept_publication(extracted, trusted_leaf=frozen[p.LEAF])
    assert accepted is not None and dict(accepted.payload) == frozen
    sidecar = {
        "version": "1.3.0-alpha6",
        "source": provenance,
        "build": {"generated_at": generated},
    }
    assert cli.expected_release_manifest_from_root(extracted, sidecar) == {
        row["path"]: row["sha256"] for row in rows
    }


# Joint fixtures qualify adopted state only; they do not reconstruct FIRST history.
assert p.__file__ is not None


@pytest.mark.parametrize("minor", [11, 12, 13])
@pytest.mark.parametrize(
    "relative",
    [
        "tools/pf_native_control.py",
        "tools/prepared_executor.py",
    ],
)
def test_bootstrap_python_grammar_floor(relative: str, minor: int) -> None:
    """Parse the native bootstrap at the supported Python grammar floor."""
    import ast

    root = Path(__file__).resolve().parents[2]
    assert Path(p.__file__).resolve() == root / "tools/pf_native_control.py"
    # Static grammar evidence only; this does not qualify an older interpreter.
    ast.parse((root / relative).read_bytes(), feature_version=(3, minor))


@pytest.mark.parametrize("value", [None, object()])
def test_image_relative_refuses_nonpaths(value: Any) -> None:
    """Refuse non-path objects when resolving captured relative names."""
    image = p.NativeImage.__new__(p.NativeImage)
    assert image.relative(value) is None


@pytest.mark.parametrize("failure", [OSError, RuntimeError, ValueError])
def test_executor_same_path_preserves_resolution_failure(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """Preserve the underlying resolution error for a same-path executor call."""
    import prepared_executor as executor

    root = Path(__file__).resolve().parents[2]
    assert Path(executor.__file__).resolve() == root / "tools/prepared_executor.py"

    def fail(path: Path) -> Path:
        raise failure("resolution failed")

    monkeypatch.setattr(Path, "expanduser", fail)
    assert executor._same_path("left", "right") is False


@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_executor_failure_receipts_remain_best_effort(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """Retain best-effort reporting for executor failure receipts."""
    import prepared_executor as executor

    calls: list[str] = []

    def heartbeat(*args: Any, **kwargs: Any) -> None:
        calls.append("heartbeat")
        raise failure("heartbeat failed")

    def exited(*args: Any, **kwargs: Any) -> None:
        calls.append("exit")
        raise failure("exit failed")

    monkeypatch.setattr(executor, "write_heartbeat", heartbeat)
    monkeypatch.setattr(executor, "write_exit_contract", exited)
    executor._write_failure(
        (Path("unused-heartbeat"), Path("unused-exit")), 125, "invalid"
    )
    assert calls == ["heartbeat", "exit"]


_PORTABLE_CAPTURE = r"""
import builtins, importlib.util, io, json, os, pathlib, sys, types
root = pathlib.Path(sys.argv[1])
entry_name, fault = sys.argv[2:4]
entry_path = root / entry_name
original_io = io.open
original_open = builtins.open
original_spec = importlib.util.spec_from_file_location
original_meta = list(sys.meta_path)

class Captured(Exception):
    def __init__(self, entry):
        self.entry = entry

def trace(frame, event, arg):
    if frame.f_code.co_name != 'bootstrap_entry':
        return trace
    if event == 'call':
        module = sys.modules['pf_native_control']
        # Windows unit evidence for the POSIX *selection* and snapshot algorithm.
        # The actual POSIX no-follow syscalls are a separate host gate.
        proxy = types.SimpleNamespace(**vars(os))
        proxy.name = 'posix'
        module.os = proxy
        read = module._read_regular
        if fault == 'root_alias':
            original_image = module.NativeImage.from_publication
            def redirected_image(directory, publication):
                image = original_image(directory, publication)
                image.root = directory / 'redirected-root'
                return image
            module.NativeImage.from_publication = redirected_image
        changed = False
        def snapshot(directory, relative, limit):
            nonlocal changed
            raw = read(directory, relative, limit)
            if not changed and relative == module.MANIFEST:
                changed = True
                if fault == 'mixed':
                    target = root / 'src/fixture_core.py'
                    temporary = target.with_suffix('.replacement')
                    temporary.write_bytes(b"VALUE = 'rejected'\n")
                    os.replace(temporary, target)
                elif fault == 'pending':
                    target = root / 'runtime/managed-ingress/baseline.json'
                    target.parent.mkdir(parents=True)
                    target.write_text(json.dumps(state('pending')))
            if fault == 'replaced' and relative == 'src/fixture_core.py':
                target = root / relative
                temporary = target.with_suffix('.replacement')
                temporary.write_bytes(b"VALUE = 'rejected'\n")
                os.replace(temporary, target)
            return raw
        module._snapshot_read_regular = snapshot
    elif event == 'return' and arg is not None:
        raise Captured(arg)
    return trace

def state(phase):
    return dict(schema=1, installation='a'*32, archive='b'*64, selection={},
                sentinel={}, launches=[], phase=phase, adoption=None, replacement=None)

if fault in {'legacy', 'bound', 'updating'}:
    target = root / 'runtime/managed-ingress/baseline.json'
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(state(fault)))

runtime_before = {
    str(path.relative_to(root)): path.read_bytes()
    for path in (root/'runtime').rglob('*') if path.is_file()
}

if fault == 'helper':
    leaf_path = root / 'tools/pf_native_control.py'
    raw = leaf_path.read_bytes()
    module = types.ModuleType('pf_native_control')
    module.__file__ = str(leaf_path)
    module._captured_source = raw
    sys.modules[module.__name__] = module
    exec(compile(raw + b'\nSHADOW = True\n', str(leaf_path), 'exec', dont_inherit=True), module.__dict__)

raw_entry = entry_path.read_bytes()
if fault == 'caller':
    raw_entry += b'\nSHADOW = True\n'
namespace = {'__file__': str(entry_path), '__name__': 'portable_fixture_entry'}
if entry_name == 'src/processforge_core/__init__.py':
    spec = original_spec('processforge_core', entry_path, submodule_search_locations=[str(entry_path.parent)])
    core = importlib.util.module_from_spec(spec)
    spec._initializing = True
    sys.modules['processforge_core'] = core
    namespace = core.__dict__
sys.settrace(trace)
try:
    exec(compile(raw_entry, str(entry_path), 'exec', dont_inherit=True), namespace)
    raise AssertionError('capture did not run')
except Captured as result:
    sys.settrace(None)
    entry = result.entry
    module = sys.modules['pf_native_control']
    assert entry is module.current_entry()
    assert entry.control is None and entry.publication is not None
    assert entry.image is not None and entry.image._active
    assert dict(entry.publication.payload) == {
        row['relative_path']: entry.image.read(row['relative_path'])
        for row in module.parse_manifest(entry.publication.manifest)['files']
    }
    assert module.supports_owned_execution() is False
    with entry.operation():
        assert module._CONTROL_LEASE.get() is None
    # No disk fallback after capture, including direct alias and resources.
    with module._PHYSICAL_OPEN(root/'src/fixture_core.py', 'wb') as stream:
        stream.write(b"raise AssertionError('disk fallback')\n")
    with module._PHYSICAL_OPEN(root/'resources/data.txt', 'wb') as stream:
        stream.write(b'drift')
    spec = importlib.util.spec_from_file_location('portable_alias', root/'src/fixture_core.py')
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    assert loaded.VALUE == 'accepted'
    assert (root/'resources/data.txt').read_bytes() == b'resource\n'
    assert {
        str(path.relative_to(root)): path.read_bytes()
        for path in (root/'runtime').rglob('*') if path.is_file()
    } == runtime_before
    print(json.dumps({'accepted': True, 'control': False, 'native': False}))
finally:
    sys.settrace(None)
    builtins.open, io.open = original_open, original_io
    importlib.util.spec_from_file_location = original_spec
    sys.meta_path[:] = original_meta
"""


def _portable_candidate() -> Any:
    root = Path(__file__).resolve().parents[2]
    source = Path(os.environ.get("W332_SOURCE", root))
    assert Path(p.__file__).resolve() == root / p.LEAF
    return build(
        {
            p.LEAF: (root / p.LEAF).read_bytes(),
            p.INVENTORY: b"source inventory\n",
            "tools/processforge.py": (source / "tools/processforge.py").read_bytes(),
            "tools/prepared_executor.py": (
                root / "tools/prepared_executor.py"
            ).read_bytes(),
            "src/processforge_core/__init__.py": (
                source / "src/processforge_core/__init__.py"
            ).read_bytes(),
            "src/fixture_core.py": b"VALUE = 'accepted'\n",
            "resources/data.txt": b"resource\n",
            "VERSION": b"1.3.0-beta1\n",
        }
    )


@pytest.mark.parametrize(
    "entry_name",
    [
        "tools/processforge.py",
        "tools/prepared_executor.py",
        "src/processforge_core/__init__.py",
    ],
)
@pytest.mark.parametrize(
    "fault", ["none", "legacy", "caller", "helper", "mixed", "replaced", "root_alias"]
)
def test_portable_snapshot_binds_actual_whole_entries(
    entry_name: str, fault: str
) -> None:
    """Bind the portable snapshot to the complete observed entries."""
    candidate = _portable_candidate()
    root = fixture_root(candidate)
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _PORTABLE_CAPTURE, str(root), entry_name, fault],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    if fault in {"none", "legacy", "replaced"}:
        assert completed.returncode == 0, completed.stderr
        assert json.loads(completed.stdout) == {
            "accepted": True,
            "control": False,
            "native": False,
        }
    else:
        assert completed.returncode != 0
        assert "execution_activity_unknown" in completed.stderr or (
            fault == "mixed" and "payload_drift" in completed.stderr
        )
        assert completed.stdout == ""
    if fault != "legacy":
        assert not (root / "runtime").exists()


@pytest.mark.parametrize("fault", ["guard", "epoch"])
def test_portable_snapshot_refuses_incomplete_existing_lease(fault: str) -> None:
    """Refuse a snapshot with incomplete existing lease evidence."""
    candidate = _portable_candidate()
    root = fixture_root(candidate)
    if fault in {"guard", "epoch"}:
        name = "installation.guard" if fault == "guard" else "epoch"
        target = root / "runtime/native-control" / name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"unqualified")
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            _PORTABLE_CAPTURE,
            str(root),
            "tools/prepared_executor.py",
            fault,
        ],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode != 0
    assert completed.stdout == ""
    assert "execution_activity_unknown" in completed.stderr


@pytest.mark.parametrize(
    "fault", ["none", "atime", "alias", "hardlink", "changing", "limit"]
)
def test_portable_snapshot_reader_retains_nofollow_descriptors(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Keep no-follow file handles alive while reading the portable snapshot."""
    import io
    import stat
    from types import SimpleNamespace

    # Deterministic syscall model, not POSIX host acceptance on Windows.
    opened: list[tuple[str, int, int | None]] = []
    closed: list[int] = []

    def open_descriptor(name: str, flags: int, *, dir_fd: int | None = None) -> int:
        assert flags & 0x100
        if fault == "alias" and name == "src":
            raise OSError("nofollow alias refused")
        opened.append((name, flags, dir_fd))
        return len(opened)

    class Stream(io.BytesIO):
        def fileno(self) -> int:
            return len(opened)

        def close(self) -> None:
            closed.append(self.fileno())
            super().close()

    stats = 0

    def fstat(descriptor: int) -> os.stat_result:
        nonlocal stats
        stats += 1
        return os.stat_result(
            (
                stat.S_IFREG | 0o600,
                100,
                1,
                2 if fault == "hardlink" else 1,
                0,
                0,
                stats if fault == "changing" else 5,
                stats if fault == "atime" else 0,
                0,
                0,
            )
        )

    monkeypatch.setattr(
        p,
        "os",
        SimpleNamespace(
            O_RDONLY=0,
            O_DIRECTORY=0x200,
            O_NOFOLLOW=0x100,
            O_NONBLOCK=0x400,
            open=open_descriptor,
            close=closed.append,
            fdopen=lambda descriptor, mode: Stream(b"bytes"),
            fstat=fstat,
        ),
    )
    root = Path(os.environ["W3_FIXTURE_ROOT"]).absolute()
    if fault in {"none", "atime"}:
        assert p._snapshot_read_regular(root, "src/file.py", 5) == b"bytes"
    else:
        with pytest.raises((p.Refusal, OSError)):
            p._snapshot_read_regular(root, "src/file.py", 4 if fault == "limit" else 5)
    assert sorted(closed) == list(range(1, len(opened) + 1))
    assert all(flags & 0x200 for _, flags, _ in opened[:-1])
    if fault != "alias":
        assert opened[-1][1] & 0x400
