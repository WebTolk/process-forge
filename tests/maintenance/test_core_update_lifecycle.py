"""Check orchestration boundaries between existing stop, update and startup."""

from __future__ import annotations

import argparse
import importlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    """Prepare the controlled update lifecycle and event recorder."""
    monkeypatch.syspath_prepend(str(ROOT / "src"))
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    module = importlib.import_module("pf_cli.core_update_lifecycle")
    files = importlib.import_module("processforge_core.maintenance.file_update")
    service = importlib.import_module("pf_runtime.service")
    events = []
    args = argparse.Namespace(
        core_root=str(tmp_path / "target"),
        archive=str(tmp_path / "release.zip"),
        workplace_root=str(tmp_path / "workplace"),
        confirm=True,
        force_local_modifications=False,
        runtime_timeout=10.0,
    )
    monkeypatch.setattr(files, "file_update_candidate", lambda _: True)
    monkeypatch.setattr(files, "require_update_target", lambda path: path)

    def plan(*_, **kwargs):
        assert kwargs["expected_installed_version"] == getattr(
            args, "expected_installed_version", None
        )
        events.append("plan")
        return {"status": "planned"}

    def stop(options, _):
        assert options.command == "server" and options.force is False
        events.append("stop")
        return 0

    def apply(*_, **kwargs):
        assert kwargs["confirm"] is True
        assert kwargs["expected_installed_version"] == getattr(
            args, "expected_installed_version", None
        )
        events.append("apply")
        return {"status": "applied"}

    def start(command, **kwargs):
        events.append("start")
        assert command[:2] == [
            "-B",
            str(Path(args.core_root) / "tools/processforge.py"),
        ]
        assert kwargs["cwd"] == Path(args.core_root)
        assert kwargs["timeout"] == args.runtime_timeout + module._RUNTIME_LAUNCH_GRACE
        os.write(kwargs["stdout"], b'{"status":"started","pid":321}')
        return 0

    monkeypatch.setattr(module, "build_plan", plan)
    monkeypatch.setattr(service, "command_stop", stop)
    monkeypatch.setattr(module, "apply_update", apply)
    monkeypatch.setattr(module, "run_update_python", start)
    monkeypatch.setattr(
        module,
        "DistributionMetadataReader",
        lambda _: SimpleNamespace(
            read=lambda: SimpleNamespace(build_id="manifest:fixture")
        ),
    )
    monkeypatch.setattr(
        service,
        "inspect_lifecycle",
        lambda *_: {
            "kind": "ready",
            "state": {
                "pid": 321,
                "instance_id": "new-runtime",
                "core_identity": {"loaded": {"build_id": "manifest:fixture"}},
            },
        },
    )
    return module, service, args, events


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("confirm", False, "confirm_required"),
        ("workplace_root", None, "workplace_required"),
        ("archive", None, "archive_required"),
        ("require_managed_writer", True, "plan_blocked"),
        ("runtime_timeout", float("nan"), "invalid_timeout"),
    ],
)
def test_missing_preconditions_never_stop_runtime(lifecycle, field, value, code):
    """Preserve the running Runtime when an update precondition fails."""
    module, _, args, events = lifecycle
    setattr(args, field, value)
    with pytest.raises(module.CoreUpdateError) as caught:
        module.managed_core_update(args, object())
    assert caught.value.code == code
    assert events == []


def test_blocked_plan_never_stops_runtime(lifecycle, monkeypatch):
    """Keep Runtime running when the planned update is blocked."""
    module, _, args, events = lifecycle
    monkeypatch.setattr(module, "build_plan", lambda *_, **__: {"status": "blocked"})
    with pytest.raises(module.CoreUpdateError) as caught:
        module.managed_core_update(args, object())
    assert caught.value.code == "plan_blocked"
    assert events == []


def test_busy_stop_never_updates_files(lifecycle, monkeypatch):
    """Preserve installed files when Runtime cannot stop."""
    module, service, args, events = lifecycle

    def busy(*_):
        events.append("stop")
        raise SystemExit("FAIL: runtime_busy_or_activity_unknown")

    monkeypatch.setattr(service, "command_stop", busy)
    with pytest.raises(module.CoreUpdateError) as caught:
        module.managed_core_update(args, object())
    assert caught.value.code == "runtime_stop_failed"
    assert events == ["plan", "stop"]


def test_failed_apply_never_starts_partial_core(lifecycle, monkeypatch):
    """Keep a partially applied Core from starting."""
    module, _, args, events = lifecycle

    def fail(*_, **__):
        events.append("apply")
        raise module.CoreUpdateError("file_operation_failed", "fixture write refusal")

    monkeypatch.setattr(module, "apply_update", fail)
    with pytest.raises(module.CoreUpdateError) as caught:
        module.managed_core_update(args, object())
    assert caught.value.code == "file_operation_failed"
    assert "restart was not attempted" in caught.value.message
    assert events == ["plan", "stop", "apply"]


def test_success_starts_verified_target_after_apply(lifecycle):
    """Start the verified target Runtime after applying the update."""
    module, _, args, events = lifecycle
    args.expected_installed_version = "1.3.1"
    result, code = module.managed_core_update(args, object())
    assert code == 0
    assert result["status"] == "applied"
    assert result["runtime_lifecycle"]["instance_id"] == "new-runtime"
    assert events == ["plan", "stop", "apply", "start"]


def test_wrong_running_core_is_not_accepted(lifecycle, monkeypatch):
    """Reject a Runtime that reports the wrong installed Core."""
    module, service, args, events = lifecycle
    monkeypatch.setattr(
        service,
        "inspect_lifecycle",
        lambda *_: {
            "kind": "ready",
            "state": {
                "pid": 321,
                "core_identity": {"loaded": {"build_id": "manifest:wrong"}},
            },
        },
    )
    result, code = module.managed_core_update(args, object())
    assert code == 2 and result["status"] == "applied"
    assert result["runtime_lifecycle"]["start"] == "identity_unverified"
    assert events == ["plan", "stop", "apply", "start"]


def test_start_failure_preserves_successful_update_result(lifecycle, monkeypatch):
    """Preserve a successful file update when Runtime startup fails."""
    module, _, args, events = lifecycle

    def fail(*_, **kwargs):
        os.write(kwargs["stderr"], b"fixture startup failure")
        return 1

    monkeypatch.setattr(module, "run_update_python", fail)
    result, code = module.managed_core_update(args, object())
    assert code == 2 and result["status"] == "applied"
    assert result["runtime_lifecycle"]["exit_code"] == 1
    assert events == ["plan", "stop", "apply"]


def test_unconfirmed_launcher_exit_preserves_applied_result(lifecycle, monkeypatch):
    """Keep the applied result when launcher exit is unconfirmed."""
    module, _, args, _ = lifecycle

    def fail(*_, **__):
        raise module.CoreUpdateError("core_subprocess_exit_unconfirmed", "fixture")

    monkeypatch.setattr(module, "run_update_python", fail)
    result, code = module.managed_core_update(args, object())
    assert code == 2 and result["status"] == "applied"
    assert result["runtime_lifecycle"] == {
        "stop": "stopped",
        "start": "failed",
        "diagnostic": "core_subprocess_exit_unconfirmed",
        "required_action": "inspect_runtime_status_and_start",
    }


def test_runtime_start_timeout_preserves_applied_result(lifecycle, monkeypatch):
    """Preserve the applied file update after a Runtime start timeout."""
    module, _, args, _ = lifecycle

    def fail(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(module, "run_update_python", fail)
    result, code = module.managed_core_update(args, object())
    assert code == 2 and result["status"] == "applied"
    assert result["runtime_lifecycle"] == {
        "stop": "stopped",
        "start": "timed_out",
        "required_action": "inspect_runtime_status_and_start",
    }


def test_resume_uses_original_archive_and_recovery_path(lifecycle, monkeypatch):
    """Resume with the original archive and recovery evidence path."""
    module, _, args, events = lifecycle
    manifest = {"fixture": "original"}
    monkeypatch.setattr(module, "read_archive_manifest", lambda _: manifest)

    def validate(archive, selected):
        assert archive == Path(args.archive) and selected is manifest
        events.append("validate_archive")

    def resume(target, archive, **kwargs):
        assert target == Path(args.core_root) and archive == Path(args.archive)
        assert kwargs["confirm"] is True
        events.append("resume")
        return {"status": "applied"}

    monkeypatch.setattr(module, "validate_archive_payload", validate)
    monkeypatch.setattr(module, "resume_file_update", resume)
    result, code = module.managed_core_update(args, object(), resume=True)
    assert code == 0 and result["runtime_lifecycle"]["instance_id"] == "new-runtime"
    assert events == ["validate_archive", "stop", "resume", "start"]
