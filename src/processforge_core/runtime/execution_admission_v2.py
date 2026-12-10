"""Use the existing admission protocol with native Windows owner verification."""

from __future__ import annotations

import os
import socket
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Literal

from ..executions.model import ExecutionError
from . import execution_admission as released
from .process_identity import capture_process


def registry_owner_alive(owner: dict[str, Any]) -> bool | None:
    """Assess one registry owner, keeping an indeterminate result distinct."""
    if sys.platform != "win32":
        return released._registry_lock_owner_alive(owner)
    if "linux_identity" in owner:
        return None
    owner_host = str(owner.get("host") or "")
    if owner_host and owner_host != socket.gethostname():
        return None
    try:
        pid = int(owner["pid"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not 1 <= pid <= 0xFFFFFFFF:
        return None
    try:
        return capture_process(pid, require_running=True) is not None
    except (ExecutionError, OSError, AttributeError):
        return None


@contextmanager
def registry_file_lock(
    path: Path,
    *,
    timeout_seconds: float = 30.0,
    stale_after_seconds: float = 300.0,
    on_contention: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Use the established guard and reclaim markers only after a native proof."""
    marker, guard = released._registry_lock_paths(path)
    signal = released._registry_guard_signal(os.getpid(), guard.absolute())
    deadline = time.monotonic() + timeout_seconds
    retry_delay = 0.001

    def wait_for_owner(phase: Literal["guard", "owner"]) -> None:
        nonlocal retry_delay
        if on_contention is not None:
            on_contention()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            error = SystemExit(f"FAIL: registry is locked by another writer: {marker}")
            error.__dict__.update(
                registry_lock_reason="contention_timeout", registry_lock_phase=phase
            )
            raise error
        delay = min(retry_delay, remaining)
        if phase == "guard":
            signal.wait(delay)
        else:
            time.sleep(delay)
        retry_delay = min(retry_delay * 2, 0.1)

    try:
        with released._open_registry_guard(guard) as guard_fd:
            owner = released.prepare_registry_owner()
            with signal:
                while not released._registry_lock_try_os_lock(guard_fd):
                    wait_for_owner("guard")
            while True:
                try:
                    fd = released._registry_create_marker(marker)
                except FileExistsError:
                    existing = released._registry_lock_read_owner(marker)
                    if (
                        existing
                        and released._registry_lock_stale(
                            existing, marker, stale_after_seconds
                        )
                        and registry_owner_alive(existing) is False
                        and released._registry_lock_read_owner(marker) == existing
                    ):
                        marker.unlink(missing_ok=True)
                        continue
                    wait_for_owner("owner")
                else:
                    break
            with released._registry_publish_marker(fd, marker, path, owner):
                yield
    finally:
        with signal:
            signal.notify()


class ExecutionAdmission(released.ExecutionAdmission):
    """Share the existing gate state and use versioned owner verification."""

    def __init__(
        self,
        registry_lock: Callable[
            ..., AbstractContextManager[object]
        ] = registry_file_lock,
    ) -> None:
        """Bind the native owner verification to the operation's admission gates."""
        super().__init__(registry_lock)
