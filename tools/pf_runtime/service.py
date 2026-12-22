"""Long-lived local ProcessForge Runtime process.

This module owns process lifecycle and loopback IPC only. It delegates project
routing, event ingestion, Ledger, Director, Inspector, and projections to
existing PF Core/Runtime Host helpers.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import math
import os
import secrets
import signal
import subprocess  # nosec B404
import sys
import threading
import time
import uuid
from contextvars import Context
from dataclasses import dataclass
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Capture the stdlib-only native leaf before any Core/adapter import. Python's
# -B flag does not prevent execution of an existing unchecked bytecode cache.
_native_root = Path(__file__).absolute().parents[2]
_native_module = sys.modules.get("pf_native_control")
if _native_module is None:
    _native_path = _native_root / "tools/pf_native_control.py"
    _native_source = _native_path.read_bytes()
    _native_module = type(sys)("pf_native_control")
    _native_module.__file__ = str(_native_path)
    setattr(_native_module, "_captured_source", _native_source)
    sys.modules["pf_native_control"] = _native_module
    exec(  # nosec B102
        compile(_native_source, str(_native_path), "exec", dont_inherit=True),
        _native_module.__dict__,
    )
_captured_native_source = getattr(_native_module, "_captured_source", None)
if not isinstance(_captured_native_source, bytes):
    # A previously imported unsealed library is a supported source-mode caller.
    # It cannot promote itself to a sealed publication via its current-file hash.
    if getattr(_native_module, "_PUBLICATION_SEAL", None) is not None:
        raise getattr(_native_module, "NativeControlError")()
    _native_entry = None
else:
    _native_entry = getattr(_native_module, "bootstrap_entry")(
        _native_root, trusted_leaf=_captured_native_source
    )


from pf_native_control import NativeControlError, operation_lease  # noqa: E402

from . import RUNTIME_PROTOCOL_VERSION, host  # noqa: E402
from .loopback_http import LoopbackHttpClient, LoopbackTransportError  # noqa: E402


def metrics_core():
    """Load the Core metrics module after the Runtime bootstrap boundary."""
    # The host may be imported before the Core bootstrap by standalone callers.
    import processforge_core.runtime.metrics as runtime_metrics

    return runtime_metrics


RUNTIME_VERSION = "1.0.0-poc"
MAX_BODY_BYTES = 1024 * 1024


def runtime_root(workplace_root: Path) -> Path:
    """Locate the selected workplace's Runtime state directory."""
    return workplace_root / "runtime" / "pf-runtime"


def service_path(workplace_root: Path) -> Path:
    """Locate the Runtime's published service state record."""
    return runtime_root(workplace_root) / "service.json"


def token_path(workplace_root: Path) -> Path:
    """Locate the Runtime's private token document."""
    return runtime_root(workplace_root) / "token.json"


def lock_path(workplace_root: Path) -> Path:
    """Locate the local Runtime singleton lock."""
    return runtime_root(workplace_root) / "runtime.lock"


def operator_log_path(workplace_root: Path) -> Path:
    """Locate the Runtime operator log."""
    return runtime_root(workplace_root) / "logs" / "operator.log"


def last_json_object(path: Path, *, chunk_size: int = 8192) -> dict[str, Any] | None:
    """Read the newest valid JSON object without scanning an entire journal."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            pending = b""
            while position > 0:
                size = min(chunk_size, position)
                position -= size
                handle.seek(position)
                pending = handle.read(size) + pending
                parts = pending.split(b"\n")
                candidates = parts if position == 0 else parts[1:]
                for raw in reversed(candidates):
                    if not raw.strip():
                        continue
                    try:
                        item = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(item, dict):
                        return item
                pending = parts[0] if position > 0 else b""
    except OSError:
        return None
    return None


def read_json(path: Path) -> dict[str, Any]:
    """Load a Runtime JSON record when its path exists."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Publish verified Runtime JSON state atomically."""
    from processforge_core.runtime_service_state import RuntimeServiceStateWriter

    RuntimeServiceStateWriter().write(path, payload)


def append_operator_log(
    workplace_root: Path, core: Any, event: str, **payload: Any
) -> None:
    """Append the Runtime operation result to the operator log."""
    import processforge_core.common.clock as _core_common_clock
    from processforge_core.history.store import History

    record = {"time": _core_common_clock.now_utc(), "event": event}
    record.update(payload)
    # The request already owns native admission. Keep access logging independent of the shutdown activity probe.
    History(workplace_root, "workplace").append("operator", "", record, diagnostic=True)


def load_token(workplace_root: Path) -> str:
    """Read the Runtime's persisted local access token."""
    payload = read_json(token_path(workplace_root))
    token = str(payload.get("token") or "")
    if token:
        return token
    # Cold constructors can race before singleton admission. Recheck under the
    # existing workplace mutex so a rejected contender cannot replace the winner.
    with singleton_critical_section(workplace_root):
        payload = read_json(token_path(workplace_root))
        token = str(payload.get("token") or "")
        if not token:
            token = secrets.token_urlsafe(32)
            write_json_atomic(
                token_path(workplace_root), {"schema_version": 1, "token": token}
            )
        return token


def token_hash(token: str) -> str:
    """Compute the SHA-256 digest of a Runtime token."""
    import hashlib

    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def base_state(
    workplace_root: Path,
    core: Any,
    *,
    status: str,
    endpoint: str = "",
    pid: int | None = None,
    instance_id: str = "",
) -> dict[str, Any]:
    """Build an initial Runtime service record with its Core identity."""
    import processforge_core.common.clock as _core_common_clock
    from processforge_core.composition import build_core_properties
    from processforge_core.runtime.schedule import RuntimeSchedule
    from processforge_core.runtime_service_state import (
        PROJECT_EVENT_MAINTENANCE_CAPABILITY,
        PROJECT_EVENT_RUNTIME_IDENTITY,
        runtime_process_identity,
    )

    properties = build_core_properties()
    actual_pid = pid if pid is not None else os.getpid()
    owner_identity = (
        runtime_process_identity(actual_pid)
        if instance_id and actual_pid == os.getpid()
        else None
    )
    capabilities = {"guarded_shutdown": 1}
    if owner_identity is not None:
        capabilities[PROJECT_EVENT_MAINTENANCE_CAPABILITY] = 1
    identity: dict[str, Any] = dict(properties.report())
    identity["required_action"] = (
        "restart"
        if identity["reload_required"]
        else ("unknown" if identity["reload_required"] is None else "none")
    )
    return {
        "schema_version": 2,
        "runtime_version": RUNTIME_VERSION,
        "protocol_version": RUNTIME_PROTOCOL_VERSION,
        "processforge_core_version": properties.loaded.version,
        "core_identity": identity,
        "pid": actual_pid,
        "instance_id": instance_id,
        "started_at": _core_common_clock.now_utc(),
        "updated_at": _core_common_clock.now_utc(),
        "endpoint": endpoint,
        "workplace_root": str(workplace_root),
        "workplace_id": workplace_root.name,
        "status": status,
        "health": status,
        "capabilities": capabilities,
        **({PROJECT_EVENT_RUNTIME_IDENTITY: owner_identity} if owner_identity else {}),
        "token_ref": str(token_path(workplace_root)),
        "scheduler": {
            "jobs": {
                job: {"period_seconds": period, "last_result": "not_started"}
                for job, period in RuntimeSchedule().periods().items()
            }
        },
    }


def save_service_state(workplace_root: Path, core: Any, state: dict[str, Any]) -> None:
    """Persist service state through the Runtime state store."""
    import processforge_core.common.clock as _core_common_clock
    from processforge_core.runtime_service_state import RuntimeServiceStateStore

    state["updated_at"] = _core_common_clock.now_utc()
    RuntimeServiceStateStore().write(service_path(workplace_root), state)


def restore_service_state(
    workplace_root: Path, state: dict[str, Any]
) -> dict[str, Any]:
    """Restore status details without making them lifecycle authority."""
    from processforge_core.runtime_service_state import RuntimeServiceStateStore

    try:
        return RuntimeServiceStateStore().read(service_path(workplace_root), state)
    except (OSError, ValueError):
        payload = RuntimeServiceStateStore.without_details(state)
        payload["health"] = "degraded"
        payload["state_details_error"] = "runtime_state_details_unavailable"
        return payload


def http_json(
    method: str,
    url: str,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    """Exchange a JSON request over the local Runtime connection."""
    data = (
        None
        if payload is None
        else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        status, response_body = LoopbackHttpClient().request(
            method, url, headers=headers, body=data, timeout=timeout
        )
    except LoopbackTransportError as exc:
        return 0, {"error": str(exc)}
    if 200 <= status < 300:
        text = response_body.decode("utf-8")
        return status, json.loads(text) if text.strip() else {}
    text = response_body.decode("utf-8", errors="replace")
    try:
        body = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        body = {"error": text}
    return status, body


def classify_lifecycle(
    state: dict[str, Any],
    lock: dict[str, Any],
    *,
    lock_exists: bool,
    pid_running: bool,
    state_pid_running: bool,
    ready: bool,
) -> str:
    """Pure shared interpretation; callers own observation and its uncertainty."""
    pid = lock.get("pid")
    instance_id = str(lock.get("instance_id") or "")
    state_instance_id = str(state.get("instance_id") or "")
    matching = bool(
        instance_id and instance_id == state_instance_id and pid == state.get("pid")
    )
    status = str(state.get("status") or "")
    if matching and pid_running:
        kind = (
            "ready"
            if ready
            else (status if status in {"starting", "stopping", "failed"} else "failed")
        )
    elif state_instance_id and state_pid_running:
        # The daemon may have lost its lock file while its service record and
        # endpoint remain live.  This is not stale: starting another daemon
        # would create two owners for one workplace.
        kind = "orphaned"
    elif pid_running:
        # A lock owner whose service record is missing or mismatched is still
        # live.  Never replace it based on an unrelated or absent state file.
        kind = "orphaned"
    elif lock_exists and not isinstance(pid, int):
        # An unreadable/partial lock cannot be proven stale.  Conservative
        # recovery preserves singleton safety until an operator removes it.
        kind = "orphaned"
    elif not lock_exists and status == "stopped":
        kind = "stopped"
    elif not lock_exists and not state:
        kind = "not_running"
    else:
        kind = "stale"
    return kind


def inspect_lifecycle(workplace_root: Path, core: Any) -> dict[str, Any]:
    """Return the sole lifecycle interpretation for lock, state, PID and readiness."""
    state = read_json(service_path(workplace_root))
    lock = read_json(lock_path(workplace_root))
    lock_exists = lock_path(workplace_root).exists()
    pid = lock.get("pid")
    instance_id = str(lock.get("instance_id") or "")
    matching = bool(
        instance_id
        and instance_id == str(state.get("instance_id") or "")
        and pid == state.get("pid")
    )
    from processforge_core.runtime.observation_inputs import (
        WorkerObservationInputService,
    )

    pid_running = isinstance(
        pid, int
    ) and WorkerObservationInputService().process_pid_running(pid)
    state_pid = state.get("pid")
    state_pid_running = isinstance(
        state_pid, int
    ) and WorkerObservationInputService().process_pid_running(state_pid)
    endpoint = str(state.get("endpoint") or "")
    ready = False
    readiness_error: dict[str, Any] | None = None
    if matching and pid_running and endpoint:
        code, body = http_json("GET", endpoint.rstrip("/") + "/readyz", timeout=1.0)
        ready = code == 200 and bool(body.get("ready"))
        if code == 0:
            # Loopback groups timeouts with other transport failures.
            readiness_error = {"error": "readyz_transport_failed"}
        elif code != 200:
            readiness_error = {"error": "readyz_http_error", "http_status": code}
    kind = classify_lifecycle(
        state,
        lock,
        lock_exists=lock_exists,
        pid_running=pid_running,
        state_pid_running=state_pid_running,
        ready=ready,
    )
    return {
        "kind": kind,
        "state": state,
        "lock": lock,
        "pid": pid,
        "instance_id": instance_id,
        "matching": matching,
        "pid_running": pid_running,
        "readiness_error": readiness_error,
    }


def active_service(workplace_root: Path, core: Any) -> tuple[bool, dict[str, Any]]:
    """Inspect whether the workplace Runtime is ready and return its state."""
    inspection = inspect_lifecycle(workplace_root, core)
    return inspection["kind"] == "ready", inspection["state"]


def wait_for_ready_service(
    workplace_root: Path, core: Any, timeout: float
) -> tuple[bool, dict[str, Any]]:
    """Wait within the requested deadline for a ready service record."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        inspection = inspect_lifecycle(workplace_root, core)
        if inspection["kind"] == "ready":
            return True, inspection["state"]
        if inspection["kind"] != "starting" or time.monotonic() >= deadline:
            return False, inspection["state"]
        time.sleep(0.05)


def cleanup_stale_runtime(workplace_root: Path, core: Any) -> None:
    """Clean stale Runtime state under the singleton guard."""
    with singleton_critical_section(workplace_root, core):
        inspection = inspect_lifecycle(workplace_root, core)
        if inspection["kind"] in {
            "ready",
            "starting",
            "stopping",
            "failed",
            "orphaned",
            "stopped",
            "not_running",
        }:
            return
        state = inspection["state"]
        from processforge_core.runtime_service_state import RuntimeServiceStateStore

        store = RuntimeServiceStateStore()
        if state:
            state = store.read(service_path(workplace_root), state)
        lock_path(workplace_root).unlink(missing_ok=True)
        if state:
            state["status"] = "stale"
            state["health"] = "stale"
            import processforge_core.common.clock as _core_common_clock

            state["stale_detected_at"] = _core_common_clock.now_utc()
            store.write(service_path(workplace_root), state)


def terminate_owned_process(pid: int, core: Any, timeout: float) -> bool:
    """Request termination of the already verified process and wait for exit."""
    try:
        if os.name == "nt":
            from processforge_core.common.windows_system import windows_system_directory

            taskkill = windows_system_directory() / "taskkill.exe"
            subprocess.run(  # nosec B603
                [str(taskkill), "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + max(0.0, timeout)
    from processforge_core.runtime.observation_inputs import (
        WorkerObservationInputService,
    )

    while (
        WorkerObservationInputService().process_pid_running(pid)
        and time.monotonic() < deadline
    ):
        time.sleep(0.05)
    return not WorkerObservationInputService().process_pid_running(pid)


@contextlib.contextmanager
def singleton_critical_section(workplace_root: Path, core: Any | None = None) -> Any:
    """Serialize Runtime lock inspect/reap/create/release per workplace."""
    registry_lock = getattr(core, "registry_file_lock", None)
    if callable(registry_lock):
        with registry_lock(
            lock_path(workplace_root), timeout_seconds=10.0, stale_after_seconds=10.0
        ):
            yield
        return

    # Runtime unit tests may provide a small core stub.  Keep the fallback
    # cross-process and use a persistent inode so reapers cannot race unlink.
    path = lock_path(workplace_root)
    guard_path = path.with_name(f".{path.name}.lock.guard")
    guard_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(guard_path), os.O_CREAT | os.O_RDWR)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SystemExit("FAIL: Runtime singleton guard is locked")
                    time.sleep(0.05)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def acquire_singleton(workplace_root: Path, core: Any, instance_id: str) -> int:
    """Acquire the singleton lease and record its owned identity."""
    runtime_root(workplace_root).mkdir(parents=True, exist_ok=True)
    path = lock_path(workplace_root)
    with singleton_critical_section(workplace_root, core):
        inspection = inspect_lifecycle(workplace_root, core)
        if inspection["kind"] in {
            "ready",
            "starting",
            "stopping",
            "failed",
            "orphaned",
        }:
            raise SystemExit(
                f"FAIL: PF Runtime already owns workplace: state={inspection['kind']} pid={inspection['pid']}"
            )
        if inspection["kind"] == "stale":
            path.unlink(missing_ok=True)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # The guard makes this unlikely, but re-check under the same
            # critical section before any stale cleanup.  Never unlink an
            # owner that appeared after the first inspection.
            inspection = inspect_lifecycle(workplace_root, core)
            if inspection["kind"] in {
                "ready",
                "starting",
                "stopping",
                "failed",
                "orphaned",
            }:
                raise SystemExit(
                    f"FAIL: PF Runtime already owns workplace: state={inspection['kind']} pid={inspection['pid']}"
                )
            if inspection["kind"] != "stale":
                raise SystemExit("FAIL: PF Runtime singleton lock requires recovery")
            path.unlink(missing_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            import processforge_core.common.clock as _core_common_clock

            handle.write(
                json.dumps(
                    {
                        "instance_id": instance_id,
                        "pid": os.getpid(),
                        "created_at": _core_common_clock.now_utc(),
                    },
                    sort_keys=True,
                )
                + "\n"
            )
    return os.getpid()


def release_singleton(
    workplace_root: Path, instance_id: str, core: Any | None = None
) -> None:
    """Release only the singleton lease belonging to this Runtime."""
    with singleton_critical_section(workplace_root, core):
        if (
            str(read_json(lock_path(workplace_root)).get("instance_id") or "")
            == instance_id
        ):
            lock_path(workplace_root).unlink(missing_ok=True)


@dataclass
class _Routes:
    """Keep one host read together with its verified routing facts."""

    started: float
    projects: list[dict[str, Any]]
    roots: list[Path]
    project_ids: dict[Path, str]
    unavailable: dict[Path, str]
    registration: dict[str, Any]
    fault: str | None

    @property
    def complete(self) -> bool:
        return not self.fault and not self.unavailable


_STATUS_WAIT = 0.4
_STATUS_RETRY = 2.0


class RuntimeProcess:
    """Own the local Runtime service lifecycle and request handling."""

    def __init__(
        self, workplace_root: Path, core: Any, *, interval: float, configuration=None
    ) -> None:
        """Initialize configuration, service identity, and Runtime process state."""
        from pf_native_control import operation_lease

        with operation_lease():
            from processforge_core import build_configuration_provider

            self.workplace_root = workplace_root
            self.core = core
            from processforge_core.project.configuration_inputs import (
                project_configuration_reader,
            )

            self._project_configuration = (
                project_configuration_reader.project_configuration
            )
            self.interval = max(0.25, float(interval))
            self.config_service = (
                configuration
                if configuration is not None
                else build_configuration_provider(workplace_root=workplace_root)
            )
            # Validate before token/state creation. Core models/services have no host discovery.
            self.configuration = self._configuration_snapshot()
            self.token = load_token(workplace_root)
            self.stop_event = threading.Event()
            self.httpd: ThreadingHTTPServer | None = None
            self.scheduler_thread: threading.Thread | None = None
            self.instance_id = uuid.uuid4().hex
            self.state: dict[str, Any] = base_state(
                workplace_root, core, status="starting", instance_id=self.instance_id
            )
            self.state_lock = threading.RLock()
            self._init_diagnostics()
            from processforge_core.runtime.inspector import InspectorObservations
            from processforge_core.runtime.schedule import RuntimeSchedule

            self._schedule = RuntimeSchedule()
            self._inspector_observations = InspectorObservations()
            self._temporary_files_last_run: dict[Path, float] = {}
            self._temporary_files_results: dict[Path, dict[str, Any]] = {}
            self._registrations = metrics_core().registrations({})
            self._registration_complete = False
            self.active_requests = 0
            self.scheduler_active = False
            self.shutdown_check = False
            self.reload_configuration()

    @property
    def metrics_interval(self) -> float:
        """Return the configured interval between metrics observations."""
        return self.configuration.config.runtime.metrics.interval_seconds

    def _configuration_snapshot(self):
        from processforge_core.configuration import ConfigurationProvider

        if isinstance(self.config_service, ConfigurationProvider):
            return self.config_service.snapshot()
        return self.config_service.read()

    def reload_configuration(self) -> None:
        """Reload and validate Runtime configuration."""
        from processforge_core.configuration import ConfigurationError

        error = None
        try:
            self.configuration = self._configuration_snapshot()
            errors = getattr(self.configuration, "errors", ())
            if errors:
                error = errors[0]
        except ConfigurationError as exc:
            error = (
                exc.code
            )  # Keep last valid snapshot; never publish raw YAML or paths.
        with self.state_lock:
            self.state["configuration"] = {
                "status": "invalid" if error else "valid",
                "error": error,
                "metrics_interval_seconds": self.metrics_interval,
                "logging": self.configuration.config.to_dict()["logging"],
            }

    @cached_property
    def _publication_lock(self) -> threading.Lock:
        """Serialize service writes independently of short state snapshots."""
        return threading.Lock()

    def _snapshot(self) -> dict[str, Any]:
        """Detach mutable job rows while holding the state lock."""
        state = self.state.copy()
        scheduler = state.get("scheduler", {}).copy()
        jobs = scheduler.get("jobs", {})
        if scheduler:
            scheduler["jobs"] = {name: job.copy() for name, job in jobs.items()}
            state["scheduler"] = scheduler
        if state.get("status") == "ready" and (
            jobs.get("metrics", {}).get("last_result") == "failed"
            or state.get("configuration", {}).get("status") == "invalid"
            or state.get("last_operator_log_error")
        ):
            state["health"] = "degraded"
        return state

    def save(self) -> None:
        """Serialize the snapshot and commit without blocking live readers."""
        with operation_lease():
            with self.state_lock:
                writer = self._publication_lock
            with writer:
                with self.state_lock:
                    snapshot = self._snapshot()
                try:
                    save_service_state(self.workplace_root, self.core, snapshot)
                finally:
                    with self.state_lock:
                        if "updated_at" in snapshot:
                            self.state["updated_at"] = snapshot["updated_at"]

    def _stop_stale(self) -> None:
        """Stop only in-memory scheduling/transport; retired Core writes nothing."""
        self.stop_event.set()
        server = getattr(self, "httpd", None)
        if server is not None:
            # shutdown must run outside the serve_forever thread.
            threading.Thread(target=server.shutdown, daemon=True).start()

    def _init_diagnostics(self) -> None:
        """Initialize per-instance observations after Core bootstrap."""
        from processforge_core.runtime.health import RuntimeHealth

        self._health = RuntimeHealth()
        self._routes: _Routes | None = None
        self._project_ids: dict[Path, str] = {}
        self._status_thread: threading.Thread | None = None
        self._status_started = 0.0
        self._status_data: dict[str, Any] = {}
        self._retry_after = 0.0
        self._invalidated_at = 0.0

    def _read_routes(self) -> _Routes:
        """Resolve only roots certified by the bounded registration reader."""
        from processforge_core.database import DatabaseError

        started = time.perf_counter()
        metrics = metrics_core()
        try:
            state = host.load_state(self.workplace_root)
            checked = metrics.inspect_registration(state, budget=metrics.Budget())
        except NativeControlError:
            raise
        except (DatabaseError, OSError, ValueError, TypeError, RecursionError):
            return _Routes(
                started, [], [], {}, {}, metrics.registrations({}), "host_cache_failed"
            )
        fault = checked.fault
        unavailable = dict(checked.unavailable)
        roots: list[Path] = []
        for root in checked.roots:
            if root not in checked.project_ids or root in unavailable:
                fault = "project_identity_conflict"
                continue
            try:
                resolved = host.resolve_project(str(root), self.core)
            except NativeControlError:
                raise
            except (OSError, SystemExit):
                unavailable[root] = "project_root_unavailable"
                continue
            if resolved != root:
                fault = "project_identity_conflict"
            else:
                roots.append(root)
        projects = state.get("projects")
        return _Routes(
            started,
            projects if isinstance(projects, list) else [],
            roots,
            checked.project_ids,
            unavailable,
            checked.registration,
            fault,
        )

    def _accept_routes(self, routes: _Routes, *, fresh: bool = True) -> None:
        """Publish in read order under state_lock, never in completion order."""
        if self._routes is not None and routes.started < self._routes.started:
            return
        if fresh:
            self._routes = routes
        self._health.registration(
            routes.roots,
            routes.project_ids,
            routes.unavailable,
            routes.fault,
            fresh=fresh,
        )

    def known_project_roots(self) -> list[Path]:
        """Keep the scheduler's checked identities paired with its own roots."""
        routes = self._read_routes()
        with self.state_lock:
            self._project_ids = routes.project_ids
            self._registrations = routes.registration
            self._registration_complete = routes.complete
            self._accept_routes(routes)
            self._publish_health()
        return routes.roots

    def _publish_health(self) -> None:
        """Invalidate earlier live samples when a newer check reports a fault."""
        previous = self.state.get("project_errors")
        self._health.publish(self.state)
        if self.state.get("project_errors") != previous:
            self._invalidated_at = time.perf_counter()
            self._retry_after = 0.0

    def publish_metrics(
        self, roots: list[Path], *, registration=None, coverage=None
    ) -> None:
        """Collect and publish the current Runtime metrics snapshot."""
        snapshot = metrics_core().collect(
            self.workplace_root,
            roots,
            self.core,
            self.instance_id,
            self._registrations if registration is None else registration,
            coverage=self._registration_complete if coverage is None else coverage,
            interval_seconds=self.metrics_interval,
        )
        with self.state_lock:
            self.state["metrics"] = snapshot
            self.state["scheduler"]["jobs"]["metrics"] = {
                "period_seconds": self.metrics_interval,
                "last_run": snapshot["observed_at"],
                "last_result": "ok",
            }

    def metrics_loop(self) -> None:
        """Observe and publish scheduled metrics independently of host work."""
        # Observation must not wait for project routing, event replay or tick.
        # Domain readers remain in Core; this thread only schedules/publishes.
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                with operation_lease():
                    self.reload_configuration()
                    try:
                        roots, registration, coverage = (
                            metrics_core().registered_projects(self.workplace_root)
                        )
                        self.publish_metrics(
                            roots, registration=registration, coverage=coverage
                        )
                        self.save()
                    except (Exception, SystemExit):
                        with self.state_lock:
                            self.state.pop("metrics", None)
                            import processforge_core.common.clock as _core_common_clock

                            self.state["scheduler"]["jobs"]["metrics"] = {
                                "period_seconds": self.metrics_interval,
                                "last_run": _core_common_clock.now_utc(),
                                "last_result": "failed",
                            }
                        try:
                            self.save()
                        except (Exception, SystemExit):
                            pass  # Existing sample expires even when persistence fails.
            except NativeControlError:
                self._stop_stale()
                break
            elapsed = time.monotonic() - started
            # One observer only; an overrun skips missed ticks rather than catching up.
            delay = (
                self.metrics_interval - elapsed
                if elapsed < self.metrics_interval
                else self.metrics_interval
            )
            if self.stop_event.wait(delay):
                break

    def _refresh_status(self, started: float, data: dict[str, Any]) -> None:
        """Own a separate native operation for the entire asynchronous read."""
        if self.stop_event.is_set():
            return
        try:
            with operation_lease():
                from processforge_core.agents.presence import AgentPresenceReader
                from processforge_core.common.clock import now_utc
                from processforge_core.maintenance.diagnostics import (
                    observe_workplace_identity,
                )

                observed = now_utc()
                routes = self._read_routes()
                if self.stop_event.is_set():
                    return
                workers = self.active_worker_count(
                    routes.roots, coverage=routes.complete
                )
                if self.stop_event.is_set():
                    return
                events: dict[Path, Exception | None] = {}
                with observe_workplace_identity() as identity:
                    latest = self.last_event(routes.roots, routes.project_ids, events)
                if self.stop_event.is_set():
                    return
                try:
                    sessions = len(AgentPresenceReader(self.workplace_root).records())
                except NativeControlError:
                    raise
                except (OSError, ValueError):
                    sessions = None
        except NativeControlError:
            self._stop_stale()
            return
        except (Exception, SystemExit):
            # Unexpected faults at the observation boundary are service failures.
            with self.state_lock:
                if self._can_publish(started):
                    self._health.shared("observation", "status_observation_failed")
                    self._publish_health()
                    self._retry_after = time.perf_counter() + _STATUS_RETRY
            return
        with self.state_lock:
            if not self._can_publish(started):
                return
            if (
                self._routes
                and self._routes.started > started
                and (
                    self._routes.project_ids != routes.project_ids
                    or self._routes.unavailable != routes.unavailable
                    or self._routes.fault != routes.fault
                )
            ):
                return
            late = time.perf_counter() - started > _STATUS_WAIT
            self._accept_routes(routes, fresh=not late)
            if not late:
                self._health.shared("observation", None)
                self._health.shared("presence", None)
                self._health.recovered_documents("last_event", identity)
            if sessions is None:
                self._health.shared("presence", "presence_read_failed")
            for root, error in events.items():
                project_id = routes.project_ids[root]
                if error is not None:
                    self._health.failure(root, project_id, "last_event", error)
                elif not late:
                    self._health.project(root, project_id, "last_event", None)
            self._health.publish(self.state)
            self._invalidated_at = started
            partial = (
                workers is None
                or sessions is None
                or any(error is not None for error in events.values())
                or not routes.complete
            )
            data.update(
                known_projects=routes.projects,
                active_agent_sessions=sessions,
                active_workers=workers,
                last_event=latest,
                observation_status="partial" if partial else "complete",
                observed_at=observed,
            )
            if partial or late or self.state.get("project_warnings"):
                self._retry_after = time.perf_counter() + _STATUS_RETRY

    def _can_publish(self, started: float) -> bool:
        return (
            not self.stop_event.is_set()
            and self.state.get("status") == "ready"
            and started >= self._invalidated_at
        )

    def status_payload(self) -> dict[str, Any]:
        """Coalesce concurrent readers and bound waiting even on blocked I/O."""
        with self.state_lock:
            now = time.perf_counter()
            thread = self._status_thread
            if (
                self._can_publish(now)
                and (thread is None or not thread.is_alive())
                and now >= self._retry_after
            ):
                self._status_data = {}
                self._status_started = now
                thread = threading.Thread(
                    target=Context().run,
                    args=(self._refresh_status, now, self._status_data),
                    name="runtime-status",
                    daemon=True,
                )
                self._status_thread = thread
                thread.start()
            started = self._status_started
            data = self._status_data
        deadline = started + _STATUS_WAIT
        if thread is not None:
            thread.join(timeout=max(0.0, deadline - time.perf_counter()))

        with self.state_lock:
            payload = self._snapshot()
            payload.update(
                known_projects=self._routes.projects if self._routes else [],
                status_source="live",
                active_agent_sessions=None,
                active_workers=None,
                pending_runtime_jobs=0,
                last_event=None,
                observation_status="pending"
                if thread and thread.is_alive()
                else "unavailable",
            )
            if data and self._can_publish(started):
                payload.update(data)
                if time.perf_counter() > deadline:
                    payload.update(
                        observation_status="stale",
                        active_workers=None,
                        active_agent_sessions=None,
                    )
            if self.stop_event.is_set() and payload.get("status") == "ready":
                payload["health"] = "degraded"
        scheduler = self.scheduler_thread
        payload["scheduler_alive"] = scheduler is not None and scheduler.is_alive()
        if (
            scheduler is not None
            and not payload["scheduler_alive"]
            and payload.get("status") == "ready"
        ):
            payload["health"] = "degraded"
            payload["last_scheduler_error"] = "; ".join(
                filter(
                    None,
                    (
                        payload.get("last_scheduler_error"),
                        "scheduler thread is not running",
                    ),
                )
            )
        return add_runtime_truth(payload, self.core, running=True)

    def active_worker_count(
        self, roots: list[Path], *, coverage: bool = True
    ) -> int | None:
        """Return the observed number of active workers among known projects."""
        workers = metrics_core().observe(
            "workers",
            self.workplace_root,
            roots,
            self.core,
            now=time.time(),
            coverage=coverage,
            budget=metrics_core().Budget(seconds=0.5),
        )
        return workers["counts"]["running"]

    def request_shutdown(
        self, *, guarded: bool, expected_instance_id: str | None
    ) -> str | None:
        """Publish stopping under the gate exposed to capable start adapters.

        No interprocess gate is acquired under a Runtime/host memory lock.
        One absolute 500 ms budget covers routing, project gates and SQL reads.
        """
        from processforge_core.executions.model import ExecutionError
        from processforge_core.project.metadata import ProjectMetadataReader
        from processforge_core.runtime.execution_admission import ExecutionAdmission
        from processforge_core.runtime_service_state import SERVICE_STATE_MAX_BYTES

        if (guarded or expected_instance_id is not None) and (
            expected_instance_id != self.instance_id
        ):
            return "owner_changed"
        with self.state_lock:
            if guarded and (
                self.active_requests or self.scheduler_active or self.shutdown_check
            ):
                return "runtime_busy_or_activity_unknown"
            self.shutdown_check = True
        deadline = time.monotonic() + 0.5
        budget = metrics_core().Budget(seconds=0.5)
        budget.deadline = deadline
        admission = ExecutionAdmission()
        try:
            with contextlib.ExitStack() as native_scope:
                from pf_native_control import current_entry

                entry = current_entry()
                if entry is not None:
                    native_scope.enter_context(entry.operation(deadline=deadline))
                native_scope.enter_context(
                    admission.shutdown(
                        self.workplace_root,
                        expected_instance_id=self.instance_id,
                        deadline=deadline,
                    )
                )
                # Hold the singleton owner fence through stopping publication.
                native_scope.enter_context(
                    admission._gate(lock_path(self.workplace_root), deadline)
                )
                # The durable singleton can have changed during admission wait.
                try:
                    lock = budget.read(
                        lock_path(self.workplace_root),
                        self.workplace_root,
                        maximum=65536,
                    )
                except FileNotFoundError:
                    # Only the authenticated, exact live instance can recover a
                    # missing lock. Guarded stop still requires its durable owner.
                    if guarded:
                        raise
                    if expected_instance_id != self.instance_id:
                        return "owner_changed"
                    lock = budget.read(
                        service_path(self.workplace_root),
                        self.workplace_root,
                        maximum=SERVICE_STATE_MAX_BYTES,
                    )
                    with self.state_lock:
                        if (
                            self.state.get("status") != "ready"
                            or lock.get("status") != "ready"
                            or not lock.get("endpoint")
                            or lock.get("endpoint") != self.state.get("endpoint")
                            or lock.get("workplace_root") != str(self.workplace_root)
                            or lock.get("token_hash") != token_hash(self.token)
                        ):
                            return "owner_changed"
                if (
                    lock.get("instance_id") != self.instance_id
                    or lock.get("pid") != os.getpid()
                ):
                    return "owner_changed"
                if guarded:
                    roots, _, complete = metrics_core().registered_projects(
                        self.workplace_root, budget=budget
                    )
                    if not complete:
                        return "runtime_busy_or_activity_unknown"
                    keyed = []
                    for root in roots:
                        owner = ProjectMetadataReader(root).manifest().get("project")
                        project_id = (
                            owner.get("id") if isinstance(owner, dict) else None
                        )
                        if not isinstance(project_id, str) or not project_id.strip():
                            return "runtime_busy_or_activity_unknown"
                        keyed.append((project_id, str(root), root))
                    keyed.sort()
                    with contextlib.ExitStack() as gates:
                        for _, _, root in keyed:
                            gates.enter_context(
                                admission.project(root, deadline=deadline)
                            )
                        workers = metrics_core().observe(
                            "workers",
                            self.workplace_root,
                            roots,
                            self.core,
                            now=time.time(),
                            coverage=complete,
                            budget=budget,
                        )
                        if workers["counts"]["running"] != 0:
                            return "runtime_busy_or_activity_unknown"
                        budget.check()
                        with self.state_lock:
                            self.state["status"] = "stopping"
                            self.state["health"] = "stopping"
                        self.save()
                else:
                    with self.state_lock:
                        self.state["status"] = "stopping"
                        self.state["health"] = "stopping"
                    self.save()
            return None
        except (ExecutionError, OSError, ValueError, TimeoutError, SystemExit):
            return "runtime_busy_or_activity_unknown"
        finally:
            with self.state_lock:
                self.shutdown_check = False

    def last_event(
        self,
        roots: list[Path],
        project_ids: dict[Path, str],
        results: dict[Path, Exception | None],
    ) -> dict[str, Any] | None:
        """Collect allowlisted events without mutating shared scheduler state."""
        from processforge_core.agents.process_events import ProcessEventRecorder

        latest: dict[str, Any] | None = None
        for root in roots:
            if self.stop_event.is_set():
                break
            try:
                item = ProcessEventRecorder().latest_process_event(
                    root, self.workplace_root
                )
            except NativeControlError:
                raise
            except Exception as exc:
                results[root] = exc
                continue
            results[root] = None
            if item is not None:
                latest = {
                    "project_id": project_ids[root],
                    "event_id": item.get("event_id"),
                    "event_type": item.get("event_type"),
                    "time": item.get("time"),
                }
        return latest

    def assert_session_project_scope(self, payload: dict[str, Any]) -> None:
        """Require that a Runtime request stays within its session's project."""
        session_id = str(payload.get("session_id") or "")
        project_ref = payload.get("project_root")
        if not session_id or not project_ref:
            return
        session_project = host.project_for_session(
            argparse.Namespace(session=session_id, project_root=None),
            self.workplace_root,
            self.core,
        )
        requested_project = host.resolve_project(str(project_ref), self.core)
        if self.core.project_id(session_project) != self.core.project_id(
            requested_project
        ):
            raise PermissionError(
                "session is not authorized for requested project_root"
            )

    def observe_temporary_files(self, roots: list[Path]) -> dict[str, str]:
        """Observe the configured status of temporary Runtime files."""
        from processforge_core.configuration import ConfigurationError
        from processforge_core.maintenance import temporary_files

        known = set(roots)
        self._temporary_files_last_run = {
            root: stamp
            for root, stamp in self._temporary_files_last_run.items()
            if root in known
        }
        self._temporary_files_results = {
            root: result
            for root, result in self._temporary_files_results.items()
            if root in known
        }
        checked: list[Path] = []
        now = time.monotonic()
        for project_root in roots:
            previous = self._temporary_files_last_run.get(project_root)
            if previous is not None and now - previous < temporary_files.PERIOD_SECONDS:
                continue
            checked.append(project_root)
            self._temporary_files_last_run[project_root] = now
            import processforge_core.common.clock as _core_common_clock

            result: dict[str, Any] = {
                "last_run": _core_common_clock.now_utc(),
                "last_result": "failed",
            }
            self._temporary_files_results[project_root] = result
            try:
                resolved = self._project_configuration(
                    project_root, self.workplace_root
                )
                if resolved.errors:
                    result["error"] = "temporary_files_configuration_invalid"
                    continue
                config = resolved.config.runtime.temporary_files
            except NativeControlError:
                raise
            except (Exception, SystemExit) as exc:
                result["error"] = (
                    exc.code
                    if isinstance(exc, ConfigurationError)
                    else "temporary_files_configuration_failed"
                )
                continue
            # A restart must not repeat a recent observation, even after a config change.
            if previous is None:
                age = temporary_files.observation_age(project_root)
                if age is not None and age < temporary_files.PERIOD_SECONDS:
                    self._temporary_files_last_run[project_root] = now - age
                    result.update(last_result="deferred", reason="recent_report")
                    continue
            try:
                report = temporary_files.observe(project_root, config)
            except NativeControlError:
                raise
            except (Exception, SystemExit):
                report = temporary_files.failed_observation(config)
            try:
                temporary_files.write_report(
                    project_root, report, atomic_writer=write_json_atomic
                )
            except NativeControlError:
                raise
            except (Exception, SystemExit):
                result["error"] = "temporary_files_report_write_failed"
                continue
            result["last_result"] = report["state"]
            if report["state"] == "error":
                result["error"] = "temporary_files_observation_failed"
        with self.state_lock:
            for root in checked:
                outcome = self._temporary_files_results[root]
                if outcome["last_result"] != "deferred":
                    self._health.project(
                        root,
                        self._project_ids[root],
                        "temporary_files",
                        outcome.get("error"),
                    )
            self._publish_health()
            self.state.setdefault("scheduler", {}).setdefault("jobs", {})[
                "temporary_files"
            ] = {
                "period_seconds": temporary_files.PERIOD_SECONDS,
                "projects": {
                    str(root): dict(result)
                    for root, result in self._temporary_files_results.items()
                },
            }
        return {
            f"temporary_files:{root}": result["error"]
            for root, result in self._temporary_files_results.items()
            if "error" in result
        }

    def scheduler_pass(self) -> None:
        """Run due jobs and apply only facts confirmed by the operation owner."""
        from processforge_core.common.clock import now_utc

        roots = self.known_project_roots()
        self._schedule.retain_scopes(str(root) for root in self._project_ids)
        executed: set[str] = set()
        if self._schedule.due("ledger"):
            ledger_error = None
            try:
                self.core.update_stale_agent_presence(self.workplace_root)
            except NativeControlError:
                raise
            except (Exception, SystemExit):
                ledger_error = "ledger_pass_failed"
            self._schedule.complete("ledger")
            executed.add("ledger")
            with self.state_lock:
                self._health.shared("ledger", ledger_error)
                self._publish_health()
        projects: list[dict[str, Any]] = []
        for project_root in roots:
            scope = str(project_root)
            due = {
                job: self._schedule.due(job, scope)
                for job in ("director", "inspector", "projection")
            }
            if not any(due.values()):
                continue
            with self.state_lock:
                project_id = self._project_ids[project_root]
                observation = self._health.begin_tick(project_root, project_id)
            try:
                item_payload, item_status = host.tick_payload(
                    self.workplace_root,
                    [project_root],
                    self.core,
                    director=due["director"],
                    inspector=due["inspector"],
                    projection=due["projection"],
                    presence=False,
                    inspector_observations=(
                        self._inspector_observations if due["inspector"] else None
                    ),
                    _observation=observation,
                )
            except NativeControlError:
                raise
            except (Exception, SystemExit) as exc:
                with self.state_lock:
                    self._health.tick(project_root, project_id, observation, error=exc)
                    self._publish_health()
            else:
                projects.extend(item_payload.get("projects", []))
                with self.state_lock:
                    self._health.tick(
                        project_root,
                        project_id,
                        observation,
                        payload=item_payload,
                        status=item_status,
                    )
                    self._publish_health()
            for job, selected in due.items():
                if selected:
                    self._schedule.complete(job, scope)
                    if job in observation.results or job == observation.current:
                        executed.add(job)
        self.observe_temporary_files(roots)
        with self.state_lock:
            self._health.shared("scheduler", None)
            self._publish_health()
            jobs = self.state.setdefault("scheduler", {}).setdefault("jobs", {})
            now = now_utc()
            for job in executed:
                jobs.setdefault(job, {}).update(
                    last_run=now,
                    last_result="failed" if self._health.failed(job) else "ok",
                )
            self.state["last_scheduler_result"] = {
                "status": "failed" if self.state.get("last_scheduler_error") else "ok",
                "projects": projects,
            }

    def scheduler_loop(self) -> None:
        """Run scheduled Runtime work until the stop event is set."""
        self.scheduler_thread = threading.current_thread()
        while not self.stop_event.wait(self.interval):
            try:
                with operation_lease():
                    with self.state_lock:
                        if self.state.get("status") == "stopping":
                            break
                        if self.shutdown_check:
                            continue
                        self.scheduler_active = True
                    try:
                        self.scheduler_pass()
                    except NativeControlError:
                        raise
                    except (Exception, SystemExit) as exc:  # noqa: BLE001 - runtime must degrade, not crash on one bad project.
                        with self.state_lock:
                            self._health.shared("scheduler", "scheduler_pass_failed")
                            self._publish_health()
                        try:
                            append_operator_log(
                                self.workplace_root,
                                self.core,
                                "scheduler.error",
                                error=str(exc),
                            )
                        except OSError:
                            pass  # Preserve the in-memory fault when storage is unavailable.
                    finally:
                        with self.state_lock:
                            self.scheduler_active = False
                    try:
                        self.save()
                    except NativeControlError:
                        raise
                    except (Exception, SystemExit):
                        with self.state_lock:
                            self._health.shared("save", "service_state_write_failed")
                            self._publish_health()
                    else:
                        with self.state_lock:
                            self._health.shared("save", None)
                            self._publish_health()
            except NativeControlError:
                self._stop_stale()
                break

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        """Build the HTTP request handler bound to this Runtime instance."""
        runtime = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ProcessForgeRuntime/1.0"

            def record_request_log(self, event: str, **fields: Any) -> None:
                from processforge_core.database import DatabaseError
                from processforge_core.maintenance.contracts import MaintenanceError

                try:
                    append_operator_log(
                        runtime.workplace_root, runtime.core, event, **fields
                    )
                except (DatabaseError, MaintenanceError, ValueError, OSError):
                    # An unavailable audit store must not interrupt a rejection or resend an accepted request.
                    with runtime.state_lock:
                        runtime.state["last_operator_log_error"] = (
                            "workplace_history_unavailable"
                        )
                else:
                    with runtime.state_lock:
                        runtime.state.pop("last_operator_log_error", None)

            def log_message(self, fmt: str, *args: Any) -> None:
                try:
                    with operation_lease():
                        self.record_request_log(
                            "http.request",
                            message=fmt % args,
                        )
                except NativeControlError:
                    pass  # A stale reply cannot produce old-Core diagnostics.

            def send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
                    "utf-8"
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    # The request may already be committed. A lost response is
                    # transport cleanup, not a reason to retry an error reply.
                    self.close_connection = True

            def authorize(self) -> bool:
                header = self.headers.get("Authorization", "")
                if header.isascii() and hmac.compare_digest(
                    header, f"Bearer {runtime.token}"
                ):
                    return True
                try:
                    with operation_lease():
                        self.record_request_log(
                            "auth.failed",
                            path=self.path,
                        )
                except NativeControlError:
                    runtime._stop_stale()
                    self.send_json(409, {"error": "runtime_busy_or_activity_unknown"})
                    return False
                self.send_json(401, {"error": "unauthorized"})
                return False

            def read_body(self) -> dict[str, Any]:
                declared = (self.headers.get("Content-Length", "0") or "0").strip()
                if not declared.isascii() or not declared.isdecimal():
                    raise ValueError("invalid Content-Length")
                try:
                    length = int(declared)
                except ValueError:
                    raise ValueError("invalid Content-Length") from None
                if length > MAX_BODY_BYTES:
                    raise ValueError("request body too large")
                raw = self.rfile.read(length) if length else b"{}"
                if length and len(raw) != length:
                    raise ValueError("incomplete request body")

                def finite_number(value: str) -> float:
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError("request JSON numbers must be finite")
                    return number

                payload = json.loads(
                    raw.decode("utf-8"),
                    parse_float=finite_number,
                    parse_constant=finite_number,
                )
                if not isinstance(payload, dict):
                    raise ValueError("request JSON must be an object")
                return payload

            def do_GET(self) -> None:
                try:
                    with operation_lease():
                        if self.path == "/readyz":
                            self.send_json(
                                200,
                                {
                                    "status": runtime.state.get("status"),
                                    "ready": runtime.state.get("status") == "ready",
                                },
                            )
                            return
                        if self.path == "/status":
                            if not self.authorize():
                                return
                            self.send_json(200, runtime.status_payload())
                            return
                        self.send_json(404, {"error": "not_found"})
                except NativeControlError:
                    runtime._stop_stale()
                    self.send_json(409, {"error": "runtime_busy_or_activity_unknown"})

            def do_POST(self) -> None:
                if not self.authorize():
                    return
                counted = self.path != "/shutdown"
                with runtime.state_lock:
                    if counted and (
                        runtime.state.get("status") == "stopping"
                        or runtime.shutdown_check
                    ):
                        self.send_json(503, {"error": "runtime_stopping"})
                        return
                    if counted:
                        runtime.active_requests += 1
                try:
                    if self.path == "/shutdown":
                        self.handle_post()
                    else:
                        from pf_native_control import current_entry

                        entry = current_entry()
                        with contextlib.ExitStack() as native_scope:
                            if entry is not None:
                                native_scope.enter_context(entry.operation())
                            if self.path in {
                                "/mcp",
                                "/work/start",
                                "/work/start-publications",
                            }:
                                from processforge_core.project.coordination_state import (
                                    bind_work_executor,
                                )

                                bind_work_executor(native_scope, "forge")
                            self.handle_post()
                except NativeControlError:
                    # Epoch/lease refusal is an existing IPC busy envelope;
                    # stale loaded handlers must not write diagnostics.
                    runtime._stop_stale()
                    self.send_json(409, {"error": "runtime_busy_or_activity_unknown"})
                finally:
                    if counted:
                        with runtime.state_lock:
                            runtime.active_requests -= 1

            def handle_post(self) -> None:
                try:
                    payload = self.read_body()
                    if self.path in {"/mcp", "/work/start", "/work/start-publications"}:
                        from pf_runtime.mcp_server import (
                            operator_start_publications,
                            operator_work_start,
                            respond,
                        )
                        from processforge_core.bootstrap import build_runtime_bootstrap

                        if (
                            payload.pop("expected_instance_id", None)
                            != runtime.instance_id
                        ):
                            self.send_json(409, {"error": "runtime_instance_mismatch"})
                            return
                        bootstrap = build_runtime_bootstrap(
                            repo_root=Path(__file__).resolve().parents[2],
                            core=runtime.core,
                            host=host,
                            service=sys.modules[__name__],
                        )
                        if self.path != "/mcp":
                            operator = (
                                operator_work_start
                                if self.path == "/work/start"
                                else operator_start_publications
                            )
                            result = operator(
                                payload, runtime.workplace_root, bootstrap
                            )
                            self.send_json(
                                200,
                                {"instance_id": runtime.instance_id, "result": result},
                            )
                            return
                        session = payload.get("session_id", "")
                        if set(payload) - {"request", "session_id"} or not isinstance(
                            session, str
                        ):
                            self.send_json(409, {"error": "runtime_instance_mismatch"})
                            return
                        response = respond(
                            payload.get("request"),
                            runtime.workplace_root,
                            session,
                            bootstrap,
                            backend_metadata=True,
                        )
                        if response is not None and isinstance(
                            response.get("result"), dict
                        ):
                            response["result"].setdefault("_meta", {}).setdefault(
                                "processforge/backend", {}
                            )["runtime"] = {
                                "instance_id": runtime.instance_id,
                                "pid": os.getpid(),
                            }
                        self.send_json(
                            200,
                            {
                                "instance_id": runtime.instance_id,
                                "messages": [] if response is None else [response],
                            },
                        )
                    elif self.path == "/event":
                        result = host.ingest_event(
                            payload, runtime.workplace_root, runtime.core
                        )
                        self.send_json(200, result)
                    elif self.path == "/session/register":
                        project_ref = payload.get("project_root") or payload.get("cwd")
                        session = str(payload.get("session_id") or "")
                        agent = str(
                            payload.get("agent_id") or payload.get("agent") or ""
                        )
                        if not project_ref or not session:
                            self.send_json(
                                400,
                                {
                                    "error": "project_root/cwd and session_id are required"
                                },
                            )
                            return
                        handle = host.route_project(
                            str(project_ref), runtime.workplace_root, runtime.core
                        )
                        registration = {
                            "event_type": "agent.session.started",
                            "project_root": str(project_ref),
                            "session_id": session,
                            "agent_id": agent,
                            "source": {
                                "adapter": "runtime-session-register",
                                "session_id": session,
                                "agent": agent,
                            },
                        }
                        result = host.ingest_event(
                            registration, runtime.workplace_root, runtime.core
                        )
                        # Routed ingestion has already verified Ledger presence
                        # and merged this session under admission + state_lock.
                        # Re-entering the workplace queue here makes a completed
                        # registration wait behind the other concurrent ingests.
                        # Disabled hooks and receipt-only duplicate returns still
                        # need the established cache publication; that cache
                        # never grants session authority.
                        if result.get("routing_status") != "routed" or result.get(
                            "deduplicated"
                        ):
                            with (
                                host.registration_admission(
                                    runtime.workplace_root,
                                    [Path(handle["project_root"])],
                                ),
                                host.state_lock(),
                            ):
                                state = host.load_state(
                                    runtime.workplace_root, prepare=True
                                )
                                host.remember_project(state, handle)
                                host.remember_session(
                                    state, session, handle, agent, runtime.core
                                )
                                host.save_state(
                                    runtime.workplace_root, state, runtime.core
                                )
                        self.send_json(200, {"session_id": session, "project": handle})
                    elif self.path == "/project-state":
                        runtime.assert_session_project_scope(payload)
                        self.send_json(
                            200,
                            host.project_state_payload(
                                runtime.workplace_root,
                                runtime.core,
                                session=str(payload.get("session_id") or ""),
                                project_root_ref=payload.get("project_root"),
                            ),
                        )
                    elif self.path == "/work-state":
                        runtime.assert_session_project_scope(payload)
                        self.send_json(
                            200,
                            host.work_state_payload(
                                runtime.workplace_root,
                                runtime.core,
                                session=str(payload.get("session_id") or ""),
                                project_root_ref=payload.get("project_root"),
                            ),
                        )
                    elif self.path == "/resolve":
                        runtime.assert_session_project_scope(payload)
                        self.send_json(
                            200,
                            host.resolve_payload(
                                runtime.workplace_root,
                                runtime.core,
                                session=str(payload.get("session_id") or ""),
                                project_root_ref=payload.get("project_root"),
                                resource_id=str(payload.get("resource_id") or "")
                                or None,
                            ),
                        )
                    elif self.path == "/tick":
                        roots = [
                            host.resolve_project(str(item), runtime.core)
                            for item in payload.get("project_roots", [])
                            if item
                        ]
                        result, status = host.tick_payload(
                            runtime.workplace_root,
                            roots,
                            runtime.core,
                            director=bool(payload.get("director")),
                            inspector=bool(payload.get("inspector")),
                        )
                        self.send_json(200 if status == 0 else 500, result)
                    elif self.path == "/shutdown":
                        guarded = payload.get("require_idle") is True
                        error = runtime.request_shutdown(
                            guarded=guarded,
                            expected_instance_id=payload.get("expected_instance_id"),
                        )
                        if error is not None:
                            self.send_json(409, {"error": error})
                            return
                        self.send_json(200, {"status": "stopping"})
                        runtime.stop_event.set()
                        if runtime.httpd:
                            threading.Thread(
                                target=runtime.httpd.shutdown, daemon=True
                            ).start()
                    else:
                        self.send_json(404, {"error": "not_found"})
                except NativeControlError:
                    raise
                except Exception as exc:  # noqa: BLE001 - return structured local IPC errors.
                    from processforge_core.maintenance.contracts import MaintenanceError
                    from processforge_core.maintenance.project_event_maintenance import (
                        PROJECT_EVENT_MAINTENANCE_BUSY,
                    )

                    if (
                        self.path == "/event"
                        and isinstance(exc, MaintenanceError)
                        and exc.code
                        in {
                            PROJECT_EVENT_MAINTENANCE_BUSY,
                            "storage_resume_required",
                        }
                    ):
                        self.send_json(409, {"error": exc.code, "retryable": True})
                        return
                    if isinstance(exc, PermissionError):
                        with operation_lease():
                            self.record_request_log(
                                "request.forbidden",
                                path=self.path,
                                error=str(exc),
                            )
                        self.send_json(403, {"error": str(exc)})
                        return
                    with operation_lease():
                        self.record_request_log(
                            "request.error",
                            path=self.path,
                            error=str(exc),
                        )
                    self.send_json(400, {"error": str(exc)})

        return Handler

    def serve(self, port: int) -> int:
        """Own the service lifetime from singleton acquisition through shutdown."""
        acquired = False
        try:
            with operation_lease():
                acquire_singleton(self.workplace_root, self.core, self.instance_id)
                acquired = True
                self.state = base_state(
                    self.workplace_root,
                    self.core,
                    status="starting",
                    instance_id=self.instance_id,
                )
                self.state["token_hash"] = token_hash(self.token)
                self.save()
                self.httpd = ThreadingHTTPServer(
                    ("127.0.0.1", int(port)), self.make_handler()
                )
                address = self.httpd.server_address
                host_name = address[0]
                if isinstance(host_name, bytes):
                    host_name = host_name.decode("ascii")
                bound_port = address[1]
                endpoint = f"http://{host_name}:{bound_port}"
                self.state["endpoint"] = endpoint
                self.state["status"] = "ready"
                self.state["health"] = "ready"
                self.save()
                append_operator_log(
                    self.workplace_root,
                    self.core,
                    "runtime.started",
                    endpoint=endpoint,
                    pid=os.getpid(),
                )
            self.scheduler_thread = threading.Thread(
                target=self.scheduler_loop, daemon=True
            )
            self.scheduler_thread.start()
            threading.Thread(target=self.metrics_loop, daemon=True).start()
            self.httpd.serve_forever(poll_interval=0.2)
            with operation_lease():
                with self.state_lock:
                    self.state["status"] = "stopped"
                    self.state["health"] = "stopped"
                self.save()
                append_operator_log(
                    self.workplace_root, self.core, "runtime.stopped", pid=os.getpid()
                )
            return 0
        except NativeControlError:
            self.stop_event.set()
            raise  # No diagnostic/save after an epoch refusal.
        except BaseException as exc:
            if not acquired:
                # A rejected contender must preserve the accepted owner records.
                raise
            with operation_lease():
                with self.state_lock:
                    self.state["status"] = "failed"
                    self.state["health"] = "failed"
                    self.state["last_error"] = str(exc)
                self.save()
                append_operator_log(
                    self.workplace_root,
                    self.core,
                    "runtime.failed",
                    pid=os.getpid(),
                    error=str(exc),
                )
            raise
        finally:
            if acquired:
                try:
                    with operation_lease():
                        release_singleton(
                            self.workplace_root, self.instance_id, self.core
                        )
                except NativeControlError:
                    self.stop_event.set()


def command_serve(args: argparse.Namespace, core: Any) -> int:
    """Serve the selected workplace Runtime in the foreground."""
    if getattr(args, "journal_output", False):
        from processforge_core.history.output import detached_output
        from processforge_core.history.store import History

        workplace = core.resolve_workplace_root(args.workplace)
        with detached_output(History(workplace, "workplace")):
            return _serve(args, core)
    return _serve(args, core)


def _serve(args: argparse.Namespace, core: Any) -> int:
    from processforge_core.composition import build_core_properties
    from processforge_core.configuration import ConfigurationError

    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    try:
        runtime = RuntimeProcess(
            workplace_root, core, interval=float(getattr(args, "interval", 2.0) or 2.0)
        )
    except ConfigurationError as exc:
        raise SystemExit(f"FAIL: {exc.code}") from None
    from .console import show_server_console

    show_server_console(
        build_core_properties().loaded.version,
        minimized=bool(getattr(args, "minimized", False)),
    )
    return runtime.serve(int(getattr(args, "port", 0) or 0))


def command_start(args: argparse.Namespace, core: Any) -> int:
    """Start the configured Runtime after inspecting its current lifecycle state."""
    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    inspection = inspect_lifecycle(workplace_root, core)
    state = inspection["state"]
    if inspection["kind"] == "ready":
        payload = {
            "status": "already_running",
            "pid": state.get("pid"),
            "endpoint": state.get("endpoint"),
        }
        print(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            if getattr(args, "json", False)
            else f"RUNTIME: already running pid={payload['pid']} endpoint={payload['endpoint']}"
        )
        return 0
    if inspection["kind"] == "starting":
        ready, ready_state = wait_for_ready_service(
            workplace_root, core, float(getattr(args, "timeout", 10.0) or 10.0)
        )
        if not ready:
            raise SystemExit(
                f"FAIL: PF Runtime is still starting for workplace: pid={inspection['pid']}"
            )
        payload = {
            "status": "already_running",
            "pid": ready_state.get("pid"),
            "endpoint": ready_state.get("endpoint"),
        }
        print(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            if getattr(args, "json", False)
            else f"RUNTIME: already running pid={payload['pid']} endpoint={payload['endpoint']}"
        )
        return 0
    if inspection["kind"] in {"stopping", "failed", "orphaned"}:
        raise SystemExit(
            f"FAIL: PF Runtime requires stop/recovery before start: state={inspection['kind']} pid={inspection['pid']}"
        )
    cleanup_stale_runtime(workplace_root, core)
    from processforge_core.history.output import startup_output
    from processforge_core.history.store import History

    history = History(workplace_root, "workplace")
    with history.connection(write=True):
        pass
    command = [
        sys.executable,
        str(core.ROOT / "tools" / "processforge.py"),
        "runtime",
        "serve",
        "--journal-output",
        "--workplace",
        str(workplace_root),
        "--port",
        str(int(getattr(args, "port", 0) or 0)),
        "--interval",
        str(float(getattr(args, "interval", 2.0) or 2.0)),
    ]
    creationflags = 0
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    with startup_output(history) as (out, err):
        # Start the selected distribution entry point with the current interpreter.
        proc = subprocess.Popen(  # nosec B603
            command,
            cwd=str(core.ROOT),
            stdout=out,
            stderr=err,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            **kwargs,
        )
        return _wait_for_startup(args, core, workplace_root, proc)


def _wait_for_startup(
    args: argparse.Namespace,
    core: Any,
    workplace_root: Path,
    proc: subprocess.Popen[bytes],
) -> int:
    deadline = time.monotonic() + float(getattr(args, "timeout", 10.0) or 10.0)
    ready_state = {}
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SystemExit(
                f"FAIL: runtime exited during startup with code {proc.returncode}"
            )
        ready_state = read_json(service_path(workplace_root))
        endpoint = str(ready_state.get("endpoint") or "")
        if endpoint and ready_state.get("status") == "ready":
            code, body = http_json("GET", endpoint.rstrip("/") + "/readyz", timeout=1.0)
            if code == 200 and body.get("ready"):
                payload = {
                    "status": "started",
                    "pid": ready_state.get("pid"),
                    "endpoint": endpoint,
                }
                print(
                    json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
                    if getattr(args, "json", False)
                    else f"RUNTIME: started pid={payload['pid']} endpoint={payload['endpoint']}"
                )
                return 0
        time.sleep(0.1)
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
    cleanup_stale_runtime(workplace_root, core)
    raise SystemExit("FAIL: runtime did not become ready before timeout")


def command_stop(args: argparse.Namespace, core: Any) -> int:
    """Stop the matching local Runtime through its owned lifecycle state."""
    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    inspection = inspect_lifecycle(workplace_root, core)
    state = inspection["state"]
    orphaned = inspection["kind"] == "orphaned"
    guarded = getattr(args, "command", "") == "server" and not getattr(
        args, "force", False
    )
    if guarded and inspection["kind"] not in {"ready", "stopped", "not_running"}:
        raise SystemExit(
            "FAIL: guarded stop requires a ready verified owner; inspect state or use explicit --force"
        )
    capabilities = state.get("capabilities")
    if (
        guarded
        and inspection["kind"] == "ready"
        and (
            not isinstance(capabilities, dict)
            or type(capabilities.get("guarded_shutdown")) is not int
            or capabilities["guarded_shutdown"] != 1
        )
    ):
        raise SystemExit(
            "FAIL: server lacks guarded shutdown capability; upgrade or use explicit --force"
        )
    if inspection["kind"] == "orphaned":
        endpoint = str(state.get("endpoint") or "")
        code, body = (
            http_json("GET", endpoint.rstrip("/") + "/readyz", timeout=1.0)
            if endpoint
            else (0, {})
        )
        if code != 200 or not body.get("ready"):
            raise SystemExit(
                f"FAIL: orphaned PF Runtime has no verified ready endpoint: pid={inspection['pid']}"
            )
        inspection["kind"] = "ready"
    if inspection["kind"] == "starting":
        ready, state = wait_for_ready_service(
            workplace_root,
            core,
            min(2.0, float(getattr(args, "timeout", 10.0) or 10.0)),
        )
        if not ready:
            pid = inspection["pid"]
            if not isinstance(pid, int) or not terminate_owned_process(
                pid, core, float(getattr(args, "timeout", 10.0) or 10.0)
            ):
                raise SystemExit(
                    f"FAIL: runtime starting process did not stop: pid={pid}"
                )
            cleanup_stale_runtime(workplace_root, core)
            print("RUNTIME: stopped")
            return 0
    elif inspection["kind"] in {"stopping", "failed"}:
        pid = inspection["pid"]
        if not isinstance(pid, int) or not terminate_owned_process(
            pid, core, float(getattr(args, "timeout", 10.0) or 10.0)
        ):
            raise SystemExit(f"FAIL: runtime process did not stop: pid={pid}")
        cleanup_stale_runtime(workplace_root, core)
        print("RUNTIME: stopped")
        return 0
    elif inspection["kind"] != "ready":
        cleanup_stale_runtime(workplace_root, core)
        print("RUNTIME: not running")
        return 0
    token = load_token(workplace_root)
    endpoint = str(state.get("endpoint") or "")
    payload = (
        {"require_idle": True, "expected_instance_id": state.get("instance_id")}
        if guarded
        else ({"expected_instance_id": state.get("instance_id")} if orphaned else {})
    )
    code, body = http_json(
        "POST",
        endpoint.rstrip("/") + "/shutdown",
        token=token,
        payload=payload,
        timeout=2.0,
    )
    if code != 200:
        if (
            getattr(args, "force", False)
            and not orphaned
            and inspection["kind"] == "ready"
            and inspection.get("matching") is True
            and code == 409
            and body.get("error") == "runtime_busy_or_activity_unknown"
        ):
            from .owned_shutdown import OwnedShutdownError, force_ready_owner_stop

            try:
                force_ready_owner_stop(
                    workplace_root,
                    inspection,
                    token,
                    read_owner=lambda: (
                        read_json(service_path(workplace_root)),
                        read_json(lock_path(workplace_root)),
                    ),
                    request=http_json,
                    critical_section=lambda: singleton_critical_section(
                        workplace_root, core
                    ),
                    timeout=float(getattr(args, "timeout", 10.0) or 10.0),
                )
            except OwnedShutdownError as error:
                raise SystemExit(
                    f"FAIL: runtime stop request failed: {code} {body}; "
                    f"explicit file-only force recovery refused: {error}"
                ) from None
            cleanup_stale_runtime(workplace_root, core)
            print("RUNTIME: stopped")
            return 0
        raise SystemExit(f"FAIL: runtime stop request failed: {code} {body}")
    pid = state.get("pid")
    deadline = time.monotonic() + float(getattr(args, "timeout", 10.0) or 10.0)
    from processforge_core.runtime.observation_inputs import (
        WorkerObservationInputService,
    )

    while (
        isinstance(pid, int)
        and WorkerObservationInputService().process_pid_running(pid)
        and time.monotonic() < deadline
    ):
        time.sleep(0.1)
    if isinstance(pid, int) and WorkerObservationInputService().process_pid_running(
        pid
    ):
        raise SystemExit(f"FAIL: runtime did not stop before timeout: pid={pid}")
    cleanup_stale_runtime(workplace_root, core)
    print("RUNTIME: stopped")
    return 0


def command_restart(args: argparse.Namespace, core: Any) -> int:
    """Restart the selected Runtime through the supported lifecycle operations."""
    if getattr(args, "command", "") == "server" and getattr(args, "json", False):
        import io

        with contextlib.redirect_stdout(io.StringIO()):
            command_stop(args, core)
    else:
        command_stop(args, core)
    return command_start(args, core)


def add_runtime_truth(
    payload: dict[str, Any], core: Any, *, running: bool
) -> dict[str, Any]:
    """Attach current Core identity and Runtime observations to a response."""
    from processforge_core.composition import build_core_properties

    runtime_version = str(payload.get("runtime_version") or RUNTIME_VERSION)
    status = str(payload.get("status") or "")
    stored_identity = payload.get("core_identity")
    loaded = (
        stored_identity.get("loaded") if isinstance(stored_identity, dict) else None
    )
    identity: dict[str, Any] = dict(build_core_properties().report(loaded=loaded))
    identity["required_action"] = (
        "restart"
        if running and identity["reload_required"]
        else ("unknown" if running and identity["reload_required"] is None else "none")
    )
    payload["schema_version"] = 2
    payload["core_identity"] = identity
    payload["installed_pf"] = {"version": identity["installed"]["version"]}
    payload["runtime"] = {
        "running": bool(running),
        "status": status,
        "health": str(payload.get("health") or status),
    }
    if runtime_version:
        instance_status = (
            "current"
            if running
            else (
                "historical" if status not in {"", "not_running"} else "not_available"
            )
        )
        payload["last_runtime_instance"] = {
            "version": runtime_version,
            "status": instance_status,
        }
    else:
        payload["last_runtime_instance"] = {"version": "", "status": "not_available"}
    return payload


def status_payload(workplace_root: Path, core: Any) -> dict[str, Any]:
    """Read service lifecycle state and build the Runtime status result."""
    inspection = inspect_lifecycle(workplace_root, core)
    state = inspection["state"]
    kind = inspection["kind"]
    transport_error = inspection.get("readiness_error")
    if kind == "ready":
        token = load_token(workplace_root)
        endpoint = str(state.get("endpoint") or "")
        code, body = http_json(
            "GET", endpoint.rstrip("/") + "/status", token=token, timeout=2.0
        )
        if code == 200:
            body["status_source"] = "live"
            return add_runtime_truth(body, core, running=True)
        transport_error = body

    saved = (
        restore_service_state(workplace_root, state)
        if state
        else {"schema_version": 1, "workplace_root": str(workplace_root)}
    )
    saved["status_source"] = (
        "snapshot" if state and "state_details_error" not in saved else "unavailable"
    )
    if kind == "ready" or transport_error is not None:
        saved["last_status_error"] = transport_error
    if kind == "ready":
        saved["health"] = "degraded"
        return add_runtime_truth(saved, core, running=True)

    saved["status"] = kind
    if "state_details_error" not in saved:
        saved["health"] = "stopped" if kind == "not_running" else kind
    # A conflicting or unknown owner cannot establish a current instance.
    return add_runtime_truth(
        saved,
        core,
        running=bool(inspection["matching"] and inspection["pid_running"]),
    )


def _status_warnings(payload: dict[str, Any]) -> list[str]:
    """Describe observation limits and project actions without raw exceptions."""
    messages = []
    if "last_status_error" in payload:
        error = payload["last_status_error"]
        if isinstance(error, dict):
            status = error.get("http_status")
            if error.get("error") == "readyz_transport_failed":
                messages.append("Runtime /readyz transport failed.")
            elif (
                error.get("error") == "readyz_http_error"
                and type(status) is int
                and 100 <= status <= 999
            ):
                messages.append(f"Runtime /readyz returned HTTP {status}.")
        if payload.get("status_source") == "unavailable":
            messages.append("Live status and saved Runtime details are unavailable.")
        else:
            messages.append(
                "Live status unavailable. Showing the saved Runtime snapshot."
            )
    observation = payload.get("observation_status")
    if observation and observation != "complete":
        messages.append(f"Runtime observation is {observation}.")
    for item in payload.get("project_warnings", []):
        messages.append(
            f"{item['project_id']} {item['operation']} {item['code']} "
            f"({item['observed_at']}). {item['next_action']}"
        )
    return messages


def command_status(args: argparse.Namespace, core: Any) -> int:
    """Print status for the selected workplace Runtime."""
    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    payload = status_payload(workplace_root, core)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(
            f"RUNTIME: {payload.get('status')} health={payload.get('health')} pid={payload.get('pid', '')} endpoint={payload.get('endpoint', '')}"
        )
        projects = payload.get("known_projects")
        unknown = payload.get("observation_status") in {"pending", "unavailable"}
        if (
            isinstance(projects, list)
            and not unknown
            and "host_cache" not in payload.get("project_errors", {})
        ):
            print(f"PROJECTS: {len(projects)}")
        else:
            print("PROJECTS: unknown")
        for field, label in (
            ("active_agent_sessions", "AGENT_SESSIONS"),
            ("active_workers", "ACTIVE_WORKERS"),
        ):
            count = payload.get(field)
            print(f"{label}: {count if count is not None else 'unknown'}")
        for warning in _status_warnings(payload):
            print(f"WARN: {warning}")
    return 0 if payload.get("status") not in {"failed"} else 1


def command_doctor(args: argparse.Namespace, core: Any) -> int:
    """Check Runtime configuration, storage, and the active service."""
    from processforge_core.composition import build_core_properties
    from processforge_core.database import DatabaseError
    from processforge_core.history.store import History
    from processforge_core.maintenance.contracts import MaintenanceError

    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    active, state = active_service(workplace_root, core)
    checks: list[Any] = []
    checks.append(
        core.check(
            "PASS" if runtime_root(workplace_root).parent.is_dir() else "FAIL",
            "workplace runtime root exists",
        )
    )
    checks.append(
        core.check(
            "PASS" if token_path(workplace_root).is_file() else "WARN",
            "runtime auth token exists",
        )
    )
    checks.append(
        core.check(
            "PASS"
            if not active or state.get("protocol_version") == RUNTIME_PROTOCOL_VERSION
            else "FAIL",
            "runtime protocol version compatible",
        )
    )
    stored_identity = state.get("core_identity")
    loaded = (
        stored_identity.get("loaded") if isinstance(stored_identity, dict) else None
    )
    identity = build_core_properties().report(loaded=loaded)
    installed_version = identity["installed"]["version"]
    core_version_compatible = not active or (
        installed_version != "unknown"
        and state.get("processforge_core_version") == installed_version
    )
    checks.append(
        core.check(
            "PASS" if core_version_compatible else "FAIL",
            "runtime core version compatible",
        )
    )
    if not active:
        checks.append(
            core.check("PASS", "runtime core build check not required (not running)")
        )
    elif identity["reload_required"]:
        checks.append(
            core.check(
                "FAIL", "runtime core build differs from installed; restart required"
            )
        )
    elif identity["status"] == "current":
        checks.append(core.check("PASS", "runtime core build current"))
    else:
        checks.append(
            core.check(
                "WARN", "runtime core build unknown; restart to capture build identity"
            )
        )
    checks.append(
        core.check(
            "PASS" if active or not lock_path(workplace_root).exists() else "WARN",
            "singleton lock is not stale",
        )
    )
    try:
        host_state = host.load_state(workplace_root)
    except NativeControlError:
        raise
    except (DatabaseError, OSError, ValueError, TypeError, RecursionError):
        checks.append(core.check("FAIL", "project handle cache unavailable"))
    else:
        checks.append(
            core.check(
                "PASS" if isinstance(host_state.get("projects"), list) else "FAIL",
                "project handle cache readable",
            )
        )
    ledger = History(workplace_root, "workplace")
    try:
        with ledger.connection() as con:
            if con is None:
                checks.append(
                    core.check("WARN", "Agent Ledger awaits database initialization")
                )
            else:
                ledger.next_position(con, "ledger", "")
                checks.append(
                    core.check("PASS", "Agent Ledger readable in workplace database")
                )
    except (DatabaseError, MaintenanceError, ValueError, OSError):
        checks.append(
            core.check("FAIL", "Agent Ledger unavailable in workplace database")
        )
    payload = status_payload(workplace_root, core)
    checks.append(
        core.check(
            "PASS"
            if payload.get("health") in {"ready", "stopped", "stale"}
            else "WARN",
            f"runtime health is {payload.get('health')}",
        )
    )
    checks.extend(core.check("WARN", message) for message in _status_warnings(payload))
    return core.print_checks(checks)


def runtime_request(
    args: argparse.Namespace, core: Any, path: str, payload: dict[str, Any]
) -> int:
    """Send a scoped request to the selected workplace Runtime."""
    workplace_root = core.resolve_workplace_root(getattr(args, "workplace", None))
    active, state = active_service(workplace_root, core)
    if not active:
        raise SystemExit("FAIL: runtime is not running")
    token = load_token(workplace_root)
    endpoint = str(state.get("endpoint") or "")
    code, body = http_json(
        "POST", endpoint.rstrip("/") + path, token=token, payload=payload, timeout=5.0
    )
    from processforge_core.common.yaml_dump import dump_yaml as _canonical_dump_yaml

    print(
        json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True)
        if getattr(args, "json", False)
        else _canonical_dump_yaml(body)
    )
    return 0 if 200 <= code < 300 else 1


def command_event(args: argparse.Namespace, core: Any) -> int:
    """Send an event to the configured workplace Runtime."""
    raw = host.load_input(args)
    if getattr(args, "project_root", None):
        raw["project_root"] = getattr(args, "project_root")
    return runtime_request(args, core, "/event", raw)


def command_session_register(args: argparse.Namespace, core: Any) -> int:
    """Register a client session through the Runtime interface."""
    payload = {
        "session_id": args.session,
        "agent_id": args.agent or "",
        "project_root": args.project_root or "",
        "cwd": args.cwd or "",
    }
    return runtime_request(args, core, "/session/register", payload)


def command_project_state(args: argparse.Namespace, core: Any) -> int:
    """Request project state through the Runtime interface."""
    return runtime_request(
        args,
        core,
        "/project-state",
        {"session_id": args.session or "", "project_root": args.project_root or ""},
    )


def command_work_state(args: argparse.Namespace, core: Any) -> int:
    """Request the selected Work state through the Runtime interface."""
    return runtime_request(
        args,
        core,
        "/work-state",
        {"session_id": args.session or "", "project_root": args.project_root or ""},
    )


def command_resolve(args: argparse.Namespace, core: Any) -> int:
    """Resolve a resource through the Runtime interface."""
    return runtime_request(
        args,
        core,
        "/resolve",
        {
            "session_id": args.session or "",
            "project_root": args.project_root or "",
            "resource_id": getattr(args, "resource", "") or "",
        },
    )


def command_tick(args: argparse.Namespace, core: Any) -> int:
    """Request one scheduler tick through the Runtime interface."""
    return runtime_request(
        args,
        core,
        "/tick",
        {
            "project_roots": getattr(args, "project_root", []),
            "director": bool(args.director),
            "inspector": bool(args.inspector),
        },
    )
