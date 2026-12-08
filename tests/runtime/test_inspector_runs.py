"""Count actual Run document reads across automatic discovery passes."""

from __future__ import annotations

import errno
import os
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from processforge_core.common import file_change_time as change_clock
from processforge_core.maintenance.temporary_disposal import atomic_staging
from processforge_core.work import inspector_runs
from processforge_core.work.consistency import RunTaskInputReader
from processforge_core.work.inspector_runs import InspectorRunDiscovery


@pytest.fixture
def run_reads(monkeypatch: pytest.MonkeyPatch) -> Counter[Path]:
    original_open = Path.open
    reads: Counter[Path] = Counter()

    def open_file(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        if path.name == "run.yaml":
            read = stream.read

            def counted_read(*args: Any, **kwargs: Any) -> Any:
                result = read(*args, **kwargs)
                reads[path] += 1
                return result

            setattr(stream, "read", counted_read)
        return stream

    monkeypatch.setattr(Path, "open", open_file)
    return reads


@pytest.fixture
def reusable_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a settled POSIX change token for testing the cache itself."""
    stamp = 1_700_000_000_012_345_678
    monkeypatch.setattr(change_clock, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(inspector_runs, "file_change_time", lambda *_: stamp)
    monkeypatch.setattr(
        inspector_runs,
        "time",
        SimpleNamespace(time_ns=lambda: stamp + 100_000_000, monotonic=time.monotonic),
    )


def _run_path(project: Path, run_id: str) -> Path:
    return project / ".pf" / "runs" / run_id / "run.yaml"


def _write_run(project: Path, run_id: str, status: str) -> Path:
    path = _run_path(project, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"id: {run_id}\nstatus: {status}\n", encoding="utf-8")
    return path


def _edit_run_in_place(path: Path, status: str) -> None:
    before = path.stat()
    path.write_text(f"id: {path.parent.name}\nstatus: {status}\n", encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )


def _settle_headers() -> None:
    if sys.platform != "win32":
        time.sleep(0.075)


def test_warm_discovery_body_reads_follow_freshness_policy(
    tmp_path: Path, run_reads: Counter[Path]
) -> None:
    statuses = ("completed", "cancelled", "failed")
    history = [
        _write_run(tmp_path, f"history-{index:03}", statuses[index % len(statuses)])
        for index in range(256)
    ]
    active = [
        _write_run(tmp_path, f"current-{status}", status)
        for status in ("draft", "open", "in_progress", "blocked", "review")
    ]
    expected = [path.parent.name for path in sorted(active)]
    discovery = InspectorRunDiscovery()
    _settle_headers()

    assert discovery.active_run_ids(tmp_path) == expected
    assert run_reads == Counter([*history, *active])
    warm_reads = Counter([*history, *active] if sys.platform == "win32" else active)
    for _ in range(3):
        run_reads.clear()
        assert discovery.active_run_ids(tmp_path) == expected
        assert run_reads == warm_reads

    run_reads.clear()
    assert RunTaskInputReader().active_run_ids(tmp_path) == expected
    assert run_reads == Counter([*history, *active])


@pytest.mark.parametrize("limit", [0, 2, 8])
def test_one_open_per_run_on_cold_and_warm_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    history = [_write_run(tmp_path, f"closed-{i}", "completed") for i in range(5)]
    active = _write_run(tmp_path, "active", "open")
    _settle_headers()
    opened: Counter[Path] = Counter()
    original_open = Path.open

    def count_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        if path.name == "run.yaml":
            opened[path] += 1
        return stream

    monkeypatch.setattr(Path, "open", count_open)
    discovery = InspectorRunDiscovery(max_terminal_runs=limit)
    for _ in range(2):
        opened.clear()
        assert discovery.active_run_ids(tmp_path) == ["active"]
        assert opened == Counter([*history, active])


def test_discovers_atomic_publication_and_status_changes(
    tmp_path: Path, run_reads: Counter[Path], reusable_clock: None
) -> None:
    changed = _write_run(tmp_path, "changed", "completed  ")
    cancelled = _write_run(tmp_path, "to-cancel", "open")
    published = _run_path(tmp_path, "new-run")
    published.parent.mkdir()
    discovery = InspectorRunDiscovery()

    assert discovery.active_run_ids(tmp_path) == ["to-cancel"]
    run_reads.clear()
    assert discovery.active_run_ids(tmp_path) == ["to-cancel"]
    assert run_reads == Counter([cancelled])
    run_reads.clear()

    # PF publishes and updates run.yaml via a sibling atomic replacement.
    # New documents may appear in already visible Run directories.
    with atomic_staging(published) as staging:
        staging.write_text("status: open\n", encoding="utf-8")
        staging.replace(published)
    new_directory = _write_run(tmp_path, "new-directory", "draft")
    with atomic_staging(cancelled) as staging:
        staging.write_text("id: to-cancel\nstatus: cancelled\n", encoding="utf-8")
        staging.replace(cancelled)
    before = changed.stat()
    with atomic_staging(changed) as staging:
        staging.write_text("id: changed\nstatus: in_progress\n", encoding="utf-8")
        os.utime(staging, ns=(before.st_atime_ns, before.st_mtime_ns))
        staging.replace(changed)
    after = changed.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert discovery.active_run_ids(tmp_path) == ["changed", "new-directory", "new-run"]
    assert run_reads == Counter([changed, published, new_directory, cancelled])
    run_reads.clear()
    assert discovery.active_run_ids(tmp_path) == ["changed", "new-directory", "new-run"]
    assert run_reads == Counter([changed, published, new_directory])


def test_reconciles_invalid_missing_and_legacy_documents(
    tmp_path: Path, run_reads: Counter[Path]
) -> None:
    broken = _write_run(tmp_path, "broken", "completed")
    removed = _write_run(tmp_path, "removed", "failed")
    unknown = _write_run(tmp_path, "unknown", "unrecognized")
    discovery = InspectorRunDiscovery()

    assert discovery.active_run_ids(tmp_path) == []
    broken.write_text("status: completed\ntasks: [invalid", encoding="utf-8")
    removed.unlink()
    for _ in range(2):
        run_reads.clear()
        assert discovery.active_run_ids(tmp_path) == []
        assert run_reads == Counter([broken, unknown])

    broken.write_text("status: review\n", encoding="utf-8")
    removed.write_text("id: restored\nstatus: open\n", encoding="utf-8")
    unknown.write_text("status: blocked\n", encoding="utf-8")
    assert discovery.active_run_ids(tmp_path) == ["broken", "restored", "unknown"]


def test_terminal_observation_expires_even_when_metadata_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_reads: Counter[Path],
    reusable_clock: None,
) -> None:
    path = _write_run(tmp_path, "history", "failed")
    sibling = _write_run(tmp_path, "sibling", "open")
    ttl = inspector_runs._MAX_OBSERVATION_AGE_SECONDS
    now = 0.0
    monkeypatch.setattr(inspector_runs.time, "monotonic", lambda: now)
    discovery = InspectorRunDiscovery()
    assert discovery.active_run_ids(tmp_path) == ["sibling"]
    assert run_reads == Counter([path, sibling])

    _edit_run_in_place(path, "review")
    run_reads.clear()
    now = ttl / 2
    assert discovery.active_run_ids(tmp_path) == ["sibling"]
    assert run_reads == Counter([sibling])

    run_reads.clear()
    now = ttl
    active = discovery.active_run_ids(tmp_path)
    assert run_reads == Counter([path, sibling])
    assert active == ["history", "sibling"]


@pytest.mark.parametrize("clock", ["native", "posix-same-tick", "windows-unchanged"])
def test_in_place_change_with_restored_mtime_is_seen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_reads: Counter[Path],
    clock: str,
) -> None:
    path = _write_run(tmp_path, "edited", "failed")
    sibling = _write_run(tmp_path, "sibling", "open")
    if clock == "posix-same-tick":
        stamp = 1_700_000_000_012_345_678
        monkeypatch.setattr(change_clock, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(inspector_runs, "file_change_time", lambda *_: stamp)
        monkeypatch.setattr(inspector_runs.time, "time_ns", lambda: stamp + 1_000_000)
    elif clock == "windows-unchanged":
        monkeypatch.setattr(change_clock, "sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(
            inspector_runs, "file_change_time", lambda *_: 133_444_736_000_123_456
        )
    else:
        _settle_headers()
    discovery = InspectorRunDiscovery()
    assert discovery.active_run_ids(tmp_path) == ["sibling"]
    _edit_run_in_place(path, "review")

    run_reads.clear()
    assert discovery.active_run_ids(tmp_path) == ["edited", "sibling"]
    assert run_reads == Counter([path, sibling])
    assert RunTaskInputReader().active_run_ids(tmp_path) == ["edited", "sibling"]


def test_denied_content_read_is_seen_when_stat_is_accessible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reusable_clock: None
) -> None:
    path = _write_run(tmp_path, "history", "completed")
    discovery = InspectorRunDiscovery()
    assert discovery.active_run_ids(tmp_path) == []
    original_open = Path.open

    def deny_read(file: Path, *args: Any, **kwargs: Any) -> Any:
        if file == path:
            raise PermissionError("Run header is unreadable")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_read)
    assert path.is_file()
    with pytest.raises(PermissionError, match="Run header is unreadable"):
        discovery.active_run_ids(tmp_path)
    with pytest.raises(PermissionError, match="Run header is unreadable"):
        RunTaskInputReader().active_run_ids(tmp_path)


def test_unresolvable_header_does_not_hide_an_active_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = _write_run(tmp_path, "loop", "completed")
    _write_run(tmp_path, "sibling", "open")
    original_stat = Path.stat

    def stat_header(file: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if file == loop:
            raise OSError(errno.ELOOP, "Run header has a symlink loop")
        return original_stat(file, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_header)
    assert RunTaskInputReader().active_run_ids(tmp_path) == ["sibling"]
    assert InspectorRunDiscovery().active_run_ids(tmp_path) == ["sibling"]


def test_race_with_replacement_does_not_record_a_terminal_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_reads: Counter[Path],
    reusable_clock: None,
) -> None:
    path = _write_run(tmp_path, "racing", "completed")
    discovery = InspectorRunDiscovery()
    read_activity = discovery._inputs.read_run_activity

    def replace_after_read(file: Path, **kwargs: Any) -> tuple[str, str | None]:
        result = read_activity(file, **kwargs)
        if file == path:
            with atomic_staging(path) as staging:
                staging.write_text("status: open\n", encoding="utf-8")
                staging.replace(path)
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(discovery._inputs, "read_run_activity", replace_after_read)
        assert discovery.active_run_ids(tmp_path) == []

    run_reads.clear()
    assert discovery.active_run_ids(tmp_path) == ["racing"]
    assert run_reads == Counter([path])


def test_denied_metadata_excludes_only_that_run_and_drops_its_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_reads: Counter[Path],
    reusable_clock: None,
) -> None:
    path = _write_run(tmp_path, "history", "completed")
    sibling = _write_run(tmp_path, "sibling", "open")
    discovery = InspectorRunDiscovery()
    assert discovery.active_run_ids(tmp_path) == ["sibling"]
    stat = Path.stat

    def unavailable(file: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if file == path:
            raise PermissionError("run metadata unavailable")
        return stat(file, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "stat", unavailable)
        assert RunTaskInputReader().active_run_ids(tmp_path) == ["sibling"]
        assert discovery.active_run_ids(tmp_path) == ["sibling"]

    run_reads.clear()
    assert discovery.active_run_ids(tmp_path) == ["sibling"]
    assert run_reads == Counter([path, sibling])


def test_missing_file_identity_reverts_to_a_live_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_reads: Counter[Path],
    reusable_clock: None,
) -> None:
    path = _write_run(tmp_path, "history", "completed")
    discovery = InspectorRunDiscovery()
    assert discovery.active_run_ids(tmp_path) == []
    stat = Path.stat

    def without_inode(file: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        info = stat(file, *args, **kwargs)
        if file == path:
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    monkeypatch.setattr(Path, "stat", without_inode)
    for _ in range(2):
        run_reads.clear()
        assert discovery.active_run_ids(tmp_path) == []
        assert run_reads == Counter([path])


def test_project_isolation_canonical_root_and_restart(
    tmp_path: Path, run_reads: Counter[Path], reusable_clock: None
) -> None:
    first, second = (tmp_path / name for name in ("first", "second"))
    history = _write_run(first, "same-id", "completed")
    live = _write_run(second, "same-id", "open")
    other_history = _write_run(second, "other-id", "cancelled")
    discovery = InspectorRunDiscovery(max_projects=2)
    assert discovery.active_run_ids(first) == []
    assert discovery.active_run_ids(second) == ["same-id"]
    assert run_reads == Counter([history, live, other_history])

    run_reads.clear()
    assert discovery.active_run_ids(first / ".." / first.name) == []
    assert discovery.active_run_ids(second) == ["same-id"]
    assert run_reads == Counter([live])

    restarted = InspectorRunDiscovery()
    run_reads.clear()
    assert restarted.active_run_ids(first) == []
    assert restarted.active_run_ids(second) == ["same-id"]
    assert run_reads == Counter([history, live, other_history])


def test_cache_is_bounded_without_thrashing_on_overflow(
    tmp_path: Path, run_reads: Counter[Path], reusable_clock: None
) -> None:
    first, second = (tmp_path / name for name in ("first", "second"))
    history = [_write_run(first, f"run-{index}", "completed") for index in range(5)]
    other = _write_run(second, "other", "completed")
    discovery = InspectorRunDiscovery(max_projects=1, max_terminal_runs=2)
    assert discovery.active_run_ids(first) == []
    assert run_reads == Counter(history)
    run_reads.clear()
    assert discovery.active_run_ids(first) == []
    assert run_reads.total() == 3
    untracked = run_reads.copy()
    run_reads.clear()
    assert discovery.active_run_ids(first) == []
    assert run_reads == untracked

    path = next(iter(untracked))
    path.write_text("status: open\n", encoding="utf-8")
    assert discovery.active_run_ids(first) == [path.parent.name]

    run_reads.clear()
    assert discovery.active_run_ids(second) == []
    assert run_reads == Counter([other])
    run_reads.clear()
    assert discovery.active_run_ids(first) == [path.parent.name]
    assert run_reads == Counter(history)
