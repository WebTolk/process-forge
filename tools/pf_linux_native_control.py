"""Linux namespace containment with a pre-target ownership publication barrier.

This stdlib-only adapter is loaded by the accepted native image. The helper runs
captured source in an isolated interpreter; it never imports Core or a disk leaf.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import socket
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import Any, Literal, overload
from uuid import uuid4

ENVIRONMENT = "PF_NATIVE_NAMESPACE"
# Name of the environment variable used by the namespace carrier.
TOKEN_ENVIRONMENT = "PF_NATIVE_NAMESPACE_TOKEN"  # nosec B105
_TREE = re.compile(
    r"linux-pidns-v1:([a-f0-9]{32}):([1-9][0-9]*):([1-9][0-9]*):([1-9][0-9]*):([1-9][0-9]*)\Z"
)
_BIRTH = re.compile(
    r"linux-start:([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}):([1-9][0-9]*)\Z"
)
_EPHEMERAL_TREE = re.compile(
    _TREE.pattern.replace("linux-pidns-v1:", "linux-pidns-ephemeral-v1:")
)
_LIMIT = 65536


class LinuxControlError(OSError):
    """Keep the existing failure code and expose the actual Linux refusal reason."""

    code = "execution_activity_unknown"

    def __init__(self, reason: str = "linux_ownership_unverifiable") -> None:
        """Record the public failure reason for a Linux native control operation."""
        self.reason = reason
        super().__init__(reason)


def validate_tree_id(value: Any, token: str) -> bool:
    """Validate the token-bound, versioned identifier without observing processes."""
    match = _TREE.fullmatch(value) if isinstance(value, str) else None
    return (
        match is not None
        and match[1] == token
        and all(len(match[index]) <= 20 for index in range(2, 6))
        and int(match[2]) <= 0x7FFFFFFF
        and all(int(match[index]) <= 0xFFFFFFFFFFFFFFFF for index in range(3, 6))
    )


def _boot_id() -> str:
    value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9-]{36}", value):
        raise LinuxControlError()
    return value


def _boot() -> str:
    value = _boot_id()
    # An unavailable or differently mounted procfs is not evidence of death.
    if int(Path("/proc/self/stat").read_text().split(" ", 1)[0]) != os.getpid():
        raise LinuxControlError("linux_controller_procfs_mismatch")
    return value


def _ticks(pid: int) -> str:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    fields = raw[raw.rindex(")") + 2 :].split()
    value = fields[19]
    if not value.isdecimal() or int(value) < 1:
        raise LinuxControlError()
    return value


def _ready(descriptor: int | None) -> bool:
    return descriptor is None or bool(select.select([descriptor], [], [], 0)[0])


def _pid_numbers(raw: str, field: str) -> tuple[int, ...]:
    rows = [
        line.split()[1:] for line in raw.splitlines() if line.startswith(field + ":")
    ]
    if (
        len(rows) != 1
        or not rows[0]
        or any(
            not value.isascii()
            or not value.isdecimal()
            or not 0 < int(value) <= 0x7FFFFFFF
            for value in rows[0]
        )
    ):
        raise LinuxControlError("linux_pid_mapping_invalid")
    return tuple(int(value) for value in rows[0])


def _pidfd_pids(descriptor: int) -> tuple[int, ...]:
    raw = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
    pids = _pid_numbers(raw, "NSpid")
    if _pid_numbers(raw, "Pid") != (pids[0],):
        raise LinuxControlError("linux_pidfd_mapping_mismatch")
    return pids


def _self_pids() -> tuple[int, ...]:
    pids = _pid_numbers(Path("/proc/self/status").read_text(encoding="ascii"), "NSpid")
    visible = int(Path("/proc/self/stat").read_text(encoding="ascii").split(" ", 1)[0])
    if pids[0] != visible or pids[-1] != os.getpid():
        raise LinuxControlError("linux_controller_procfs_mismatch")
    return pids


def _retain_ephemeral(local_pid: int, proc_pid: int, ticks: str) -> int:
    """Bind a syscall-local PID to its exact procfs-visible kernel object."""
    descriptor = getattr(os, "pidfd_open")(local_pid)
    try:
        depth = len(_self_pids()) - 1
        pids = _pidfd_pids(descriptor)
        if len(pids) <= depth or pids[0] != proc_pid or pids[depth] != local_pid:
            raise LinuxControlError("linux_pidfd_mapping_mismatch")
        if _ticks(proc_pid) != ticks:
            raise LinuxControlError("linux_process_birth_mismatch")
        if _pidfd_pids(descriptor) != pids or _ready(descriptor):
            raise LinuxControlError("linux_process_observation_unavailable")
        return descriptor
    except BaseException as error:
        try:
            os.close(descriptor)
        except OSError as cleanup:
            error.add_note(f"linux_descriptor_cleanup_failed:{cleanup.errno}")
        raise


def _retain(pid: int, ticks: str) -> int | None:
    try:
        descriptor = getattr(os, "pidfd_open")(pid)
    except ProcessLookupError:
        return None
    try:
        if _ticks(pid) != ticks:
            raise LinuxControlError("linux_process_birth_mismatch")
        return descriptor
    except FileNotFoundError:
        exited = _ready(descriptor)
        os.close(descriptor)
        if exited:
            return None
        raise LinuxControlError("linux_process_observation_unavailable") from None
    except BaseException:
        os.close(descriptor)
        raise


def _ownership_ids(facts: dict[str, Any]) -> tuple[re.Match[str], re.Match[str]]:
    birth = _BIRTH.fullmatch(facts["birth_id"])
    tree = _TREE.fullmatch(facts["job_name"])
    if (
        birth is None
        or tree is None
        or not validate_tree_id(facts["job_name"], tree[1])
    ):
        raise LinuxControlError()
    return birth, tree


class OwnedNamespace:
    """Retain exact carrier/init pidfds; never signal a PID obtained by scanning."""

    def __init__(self, facts: dict[str, Any]) -> None:
        """Initialize ownership state for a prepared Linux namespace."""
        self.carrier: int | None = None
        self.init: int | None = None
        self.facts = facts
        self.name = facts["job_name"]
        self.closed = False
        try:
            birth, tree = _ownership_ids(facts)
            if _boot() != birth[1]:
                raise LinuxControlError()
            self.carrier = _retain(facts["pid"], birth[2])
            self.init = _retain(int(tree[2]), tree[3])
            marker = f"{TOKEN_ENVIRONMENT}={tree[1]}".encode()
            if self.carrier is not None and not _ready(self.carrier):
                carrier = Path(f"/proc/{facts['pid']}")
                with (carrier / "environ").open("rb") as stream:
                    environment = stream.read(1024 * 1024 + 1)
                if (
                    len(environment) > 1024 * 1024
                    or marker not in environment.split(b"\0")
                    or os.readlink(carrier / "ns/user") != f"user:[{tree[5]}]"
                ):
                    raise LinuxControlError()
            if self.init is not None and not _ready(self.init):
                base = Path(f"/proc/{tree[2]}")
                if (
                    os.readlink(base / "ns/pid") != f"pid:[{tree[4]}]"
                    or os.readlink(base / "ns/user") != f"user:[{tree[5]}]"
                ):
                    raise LinuxControlError()
                status = (base / "status").read_text(encoding="ascii")
                if (
                    next(
                        line
                        for line in status.splitlines()
                        if line.startswith("NSpid:")
                    ).split()[-1]
                    != "1"
                ):
                    raise LinuxControlError()
                with (base / "environ").open("rb") as stream:
                    environment = stream.read(1024 * 1024 + 1)
                if len(environment) > 1024 * 1024 or marker not in environment.split(
                    b"\0"
                ):
                    raise LinuxControlError()
                # Recheck after the membership reads; a retained pidfd is the
                # signalling authority, never the pathname used for validation.
                if _ticks(int(tree[2])) != tree[3]:
                    raise LinuxControlError()
        except (OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
            self.close()
            raise LinuxControlError() from None

    def active(self) -> int:
        """Check whether the owned Linux namespace still has active processes."""
        if self.closed:
            raise LinuxControlError()
        return int(not (_ready(self.carrier) and _ready(self.init)))

    def stop(self, *, deadline: float) -> bool:
        """Stop processes belonging to the verified Linux namespace."""
        if self.closed:
            raise LinuxControlError()
        if self.init is not None and not _ready(self.init):
            try:
                getattr(signal, "pidfd_send_signal")(
                    self.init, getattr(signal, "SIGKILL")
                )
            except ProcessLookupError:
                pass  # This exact retained kernel object already exited.
        while self.active():
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        return True

    def close(self) -> None:
        """Close the Linux namespace handles owned by this controller."""
        for name in ("carrier", "init"):
            descriptor = getattr(self, name)
            if descriptor is not None:
                os.close(descriptor)
                setattr(self, name, None)
        self.closed = True

    def __del__(self) -> None:
        """Release retained namespace ownership handles during finalization."""
        self.close()


class EphemeralNamespace(OwnedNamespace):
    """Control a new namespace by retained handles, without durable reopen."""

    def __init__(self, facts: dict[str, Any], *, local_carrier: int) -> None:
        """Initialize the process handles used to observe an owned namespace."""
        self.carrier = None
        self.init = None
        self.facts = facts
        self.name = facts["job_name"]
        self.closed = False
        try:
            tree = _EPHEMERAL_TREE.fullmatch(self.name)
            birth = _BIRTH.fullmatch(facts["birth_id"])
            if (
                tree is None
                or birth is None
                or not _valid_ephemeral_tree(self.name, tree[1])
                or _boot_id() != birth[1]
                or facts["schema_version"] != 1
                or facts["identity"] != {}
            ):
                raise LinuxControlError("linux_ephemeral_facts_invalid")
            self.carrier = _retain_ephemeral(local_carrier, facts["pid"], birth[2])
            depth = len(_self_pids()) - 1
            init_pid = int(tree[2])
            pids = _pid_numbers(
                Path(f"/proc/{init_pid}/status").read_text(encoding="ascii"), "NSpid"
            )
            if len(pids) != depth + 2 or pids[0] != init_pid or pids[-1] != 1:
                raise LinuxControlError("linux_init_pid_mapping_invalid")
            self.init = _retain_ephemeral(pids[depth], init_pid, tree[3])
            carrier = Path(f"/proc/{facts['pid']}")
            init = Path(f"/proc/{init_pid}")
            current_pidns = os.readlink("/proc/self/ns/pid")
            current_userns = os.readlink("/proc/self/ns/user")
            pidns, userns = f"pid:[{tree[4]}]", f"user:[{tree[5]}]"
            if (
                pidns == current_pidns
                or userns == current_userns
                or os.readlink(carrier / "ns/pid") != current_pidns
                or os.readlink(carrier / "ns/pid_for_children") != pidns
                or os.readlink(carrier / "ns/user") != userns
                or os.readlink(init / "ns/pid") != pidns
                or os.readlink(init / "ns/user") != userns
                or _pid_numbers((init / "status").read_text(encoding="ascii"), "PPid")
                != (facts["pid"],)
            ):
                raise LinuxControlError("linux_independent_namespace_mismatch")
            marker = f"{TOKEN_ENVIRONMENT}={tree[1]}".encode("ascii")
            for base, descriptor, pid, ticks in (
                (carrier, self.carrier, facts["pid"], birth[2]),
                (init, self.init, init_pid, tree[3]),
            ):
                with (base / "environ").open("rb") as stream:
                    environment = stream.read(1024 * 1024 + 1)
                if (
                    len(environment) > 1024 * 1024
                    or marker not in environment.split(b"\0")
                    or _ticks(pid) != ticks
                    or _pidfd_pids(descriptor)[0] != pid
                    or _ready(descriptor)
                ):
                    raise LinuxControlError("linux_ephemeral_ownership_unverifiable")
        except BaseException as error:
            try:
                self.close()
            except OSError as cleanup:
                error.add_note(f"linux_descriptor_cleanup_failed:{cleanup.errno}")
            raise

    def close(self) -> None:
        """Close the owned Linux native observation resources."""
        failure: OSError | None = None
        for name in ("carrier", "init"):
            descriptor = getattr(self, name)
            setattr(self, name, None)
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError as error:
                    if failure is None:
                        failure = error
                    else:
                        failure.add_note(
                            f"linux_descriptor_cleanup_failed:{error.errno}"
                        )
        self.closed = True
        if failure is not None:
            raise failure


def _valid_ephemeral_tree(value: str, token: str) -> bool:
    return _EPHEMERAL_TREE.fullmatch(value) is not None and validate_tree_id(
        value.replace("linux-pidns-ephemeral-v1:", "linux-pidns-v1:", 1), token
    )


@overload
def reopen(
    facts: dict[str, Any],
    *,
    pid: int,
    identity: dict[str, Any],
    allow_previous_boot: Literal[False] = False,
) -> OwnedNamespace: ...


@overload
def reopen(
    facts: dict[str, Any],
    *,
    pid: int,
    identity: dict[str, Any],
    allow_previous_boot: bool,
) -> OwnedNamespace | None: ...


def reopen(
    facts: dict[str, Any],
    *,
    pid: int,
    identity: dict[str, Any],
    allow_previous_boot: bool = False,
) -> OwnedNamespace | None:
    """Authenticate persisted native facts before reopening exact kernel objects."""
    if (
        set(facts) != {"schema_version", "pid", "birth_id", "job_name", "identity"}
        or type(facts["schema_version"]) is not int
        or facts["schema_version"] != 1
        or type(pid) is not int
        or pid < 1
        or pid > 0x7FFFFFFF
        or type(facts["pid"]) is not int
        or facts["pid"] != pid
        or facts["identity"] != identity
        or not isinstance(facts["birth_id"], str)
        or not isinstance(facts["job_name"], str)
    ):
        raise LinuxControlError()
    if allow_previous_boot:
        # The caller has already established the persistent identity of this host.
        birth, _tree = _ownership_ids(facts)
        if _boot() != birth[1]:
            return None
    return OwnedNamespace(facts)


def inherited(environment: dict[str, str]) -> dict[str, Any] | None:
    """Validate current membership; environment text alone grants no ownership."""
    value = environment.get(ENVIRONMENT)
    if value is None:
        return None
    try:
        facts = json.loads(value)
        tree = _TREE.fullmatch(facts["job_name"]) or _EPHEMERAL_TREE.fullmatch(
            facts["job_name"]
        )
        birth = _BIRTH.fullmatch(facts["birth_id"])
        if (
            tree is None
            or birth is None
            or not (
                validate_tree_id(facts["job_name"], tree[1])
                or _valid_ephemeral_tree(facts["job_name"], tree[1])
            )
            or (
                os.readlink("/proc/self/ns/pid") != f"pid:[{tree[4]}]"
                or os.readlink("/proc/self/ns/user") != f"user:[{tree[5]}]"
                or environment.get(TOKEN_ENVIRONMENT) != tree[1]
                or Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                != birth[1]
                or _ticks(facts["pid"]) != birth[2]
                or _ticks(int(tree[2])) != tree[3]
            )
        ):
            raise LinuxControlError()
        raw = Path(f"/proc/{tree[2]}/stat").read_text()
        if int(raw[raw.rindex(")") + 2 :].split()[1]) != facts["pid"]:
            raise LinuxControlError()
        return facts
    except (OSError, ValueError, KeyError, TypeError):
        raise LinuxControlError() from None


def identity_facts(process: Any) -> dict[str, Any]:
    """Adapt an already authenticated execution identity to the native leaf shape."""
    if not isinstance(process.birth_id, str) or not process.birth_id.startswith(
        "linux-start-ticks:"
    ):
        raise LinuxControlError()
    return {
        "schema_version": 1,
        "pid": process.pid,
        "birth_id": f"linux-start:{process.boot_id}:{process.birth_id.split(':', 1)[1]}",
        "job_name": process.tree_id,
        "identity": {},
    }


def _ordinary_filesystem_ids() -> tuple[int, int]:
    """Verify that the caller's authority is representable by ordinary DAC."""
    try:
        raw = Path("/proc/self/status").read_text(encoding="ascii")
        status = dict(
            line.split(":\t", 1) for line in raw.splitlines() if ":\t" in line
        )
        uids, gids = status["Uid"].split(), status["Gid"].split()
        uid, gid = int(uids[0]), int(gids[0])
        ordinary = (
            uid != 0
            and uids == [str(uid)] * 4
            and gids == [str(gid)] * 4
            and all(
                int(status[name], 16) == 0
                for name in ("CapInh", "CapPrm", "CapEff", "CapAmb")
            )
        )
    except (OSError, KeyError, ValueError, IndexError) as error:
        raise LinuxControlError("linux_filesystem_credentials_unverifiable") from error
    if not ordinary:
        raise LinuxControlError("linux_filesystem_credentials_unsupported")
    return uid, gid


# The child source is a constant in the accepted module image. No mutable module
# or utility executable is opened by the child to construct its containment.
_HELPER = r"""
import ctypes, json, os, select, signal, socket, subprocess, sys
import resource
from pathlib import Path

def drop_namespace_capabilities(libc, uid, gid):
    # Linux capability ABI v3: a version/pid header and two zeroed
    # effective/permitted/inheritable triplets. Empty permitted and
    # inheritable sets also clear the ambient set.
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "linux_no_new_privileges_failed")
    header = (ctypes.c_uint32 * 2)(0x20080522, 0)
    capabilities = (ctypes.c_uint32 * 6)()
    if libc.capset(ctypes.byref(header), ctypes.byref(capabilities)) != 0:
        raise OSError(ctypes.get_errno(), "linux_namespace_capability_drop_failed")
    status = dict(
        line.split(":\t", 1)
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines()
        if ":\t" in line
    )
    if (
        status["Uid"].split() != [str(uid)] * 4
        or status["Gid"].split() != [str(gid)] * 4
        or status["NoNewPrivs"].strip() != "1"
        or any(int(status[name], 16) for name in ("CapInh", "CapPrm", "CapEff", "CapAmb"))
    ):
        raise OSError("linux_filesystem_permission_boundary_unverified")

control = socket.socket(fileno=int(sys.argv[1]))
control.settimeout(10)
child = None
init_fd = None
gate_write = None
try:
    packet = json.loads(control.recv(65537))
    uid, gid = os.getuid(), os.getgid()
    filesystem_ids = packet.get("filesystem_ids")
    if filesystem_ids is not None and filesystem_ids != [uid, gid]:
        raise OSError("linux_filesystem_credentials_changed")
    carrier = os.getpid()
    parent_fd = os.pidfd_open(carrier)
    def proc_pid(descriptor):
        raw = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
        rows = [line.split()[1:] for line in raw.splitlines() if line.startswith("Pid:")]
        if len(rows) != 1 or len(rows[0]) != 1 or not rows[0][0].isascii() or not rows[0][0].isdecimal() or int(rows[0][0]) < 1:
            raise OSError("linux_pidfd_mapping_invalid")
        return int(rows[0][0])
    carrier_proc = proc_pid(parent_fd)
    def ticks(pid):
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw[raw.rindex(")") + 2:].split()[19]
    birth = "linux-start:" + Path("/proc/sys/kernel/random/boot_id").read_text().strip() + ":" + ticks(carrier_proc)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x10000000 | 0x20000000) != 0:
        raise OSError(ctypes.get_errno(), "linux_user_pid_namespace_unavailable")
    inner_uid, inner_gid = (0, 0) if filesystem_ids is None else filesystem_ids
    Path("/proc/self/uid_map").write_text(f"{inner_uid} {uid} 1\n")
    Path("/proc/self/setgroups").write_text("deny\n")
    Path("/proc/self/gid_map").write_text(f"{inner_gid} {gid} 1\n")
    if filesystem_ids is not None:
        # Retain the caller's kernel IDs and supplementary groups. A nonzero
        # UID and no_new_privs keep exec from restoring namespace capabilities.
        drop_namespace_capabilities(libc, uid, gid)
    gate_read, gate_write = os.pipe()
    child = os.fork()
    if child == 0:
        control.close()
        os.close(gate_write)
        # Install lifetime protection before readiness, then close the race in
        # which the carrier died before prctl by querying its inherited pidfd.
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            os._exit(125)
        if select.select([parent_fd], [], [], 0)[0]:
            os._exit(125)
        os.close(parent_fd)
        with os.fdopen(gate_read, "r") as gate:
            facts = json.loads(gate.readline(65537))
        environment = packet["environment"]
        environment["PF_NATIVE_NAMESPACE_TOKEN"] = packet["token"]
        environment["PF_NATIVE_NAMESPACE"] = json.dumps(facts, separators=(",", ":"))
        def prevent_child_processes():
            # Only the unprivileged legacy writer inherits this hard limit.
            resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
        target = subprocess.Popen(
            packet["argv"], env=environment, pass_fds=tuple(packet["pass_fds"]),
            preexec_fn=prevent_child_processes if packet["single_process"] else None,
        )
        root_code = None
        while True:
            try:
                pid, status = os.waitpid(-1, 0)
            except ChildProcessError:
                break
            if pid == target.pid:
                root_code = os.waitstatus_to_exitcode(status)
                target.returncode = root_code
        os._exit(root_code if root_code is not None and root_code >= 0 else 125)
    os.close(gate_read)
    os.close(parent_fd)
    init_fd = os.pidfd_open(child)
    child_proc = proc_pid(init_fd)
    pidns = os.readlink(f"/proc/{child_proc}/ns/pid").split("[")[1][:-1]
    userns = os.readlink(f"/proc/{child_proc}/ns/user").split("[")[1][:-1]
    prefix = "linux-pidns-ephemeral-v1" if packet["ephemeral"] else "linux-pidns-v1"
    facts = {"schema_version": 1, "pid": carrier_proc, "birth_id": birth,
             "job_name": f"{prefix}:{packet['token']}:{child_proc}:{ticks(child_proc)}:{pidns}:{userns}",
             "identity": packet["identity"]}
    control.send(json.dumps(facts).encode())
    if control.recv(16) != b"GO":
        raise OSError("linux_launch_not_committed")
    with os.fdopen(gate_write, "w") as gate:
        gate_write = None
        gate.write(json.dumps(facts) + "\n")
    control.close()
    _, status = os.waitpid(child, 0)
    child = None
    code = os.waitstatus_to_exitcode(status)
    os.close(init_fd)
    init_fd = None
    sys.exit(code if code >= 0 else 128 - code)
except BaseException as error:
    if isinstance(error, SystemExit):
        raise
    try:
        control.send(json.dumps({"error": str(error)}).encode())
    except OSError:
        pass
    if init_fd is not None:
        try:
            signal.pidfd_send_signal(init_fd, signal.SIGKILL)
            os.waitpid(child, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
    sys.exit(125)
"""


def spawn(
    argv: list[str],
    *,
    token: str | None = None,
    receipt_path: Path | None = None,
    identity: dict[str, Any] | None = None,
    independent: bool = False,
    preserve_filesystem_permissions: bool = False,
    single_process: bool = False,
    **options: Any,
) -> subprocess.Popen[bytes]:
    """Publish exact ownership before releasing the target from its GO barrier."""
    if type(independent) is not bool:
        raise TypeError("independent must be a bool")
    if type(preserve_filesystem_permissions) is not bool:
        raise TypeError("preserve_filesystem_permissions must be a bool")
    if type(single_process) is not bool or (
        single_process and not preserve_filesystem_permissions
    ):
        raise ValueError("single_process requires ordinary filesystem permissions")
    current = inherited(dict(os.environ))
    if independent and (
        token is not None or receipt_path is not None or identity is not None
    ):
        raise LinuxControlError("linux_ephemeral_durable_inputs_unsupported")
    if current is not None and not independent:
        if (
            token is not None
            or receipt_path is not None
            or identity is not None
            or preserve_filesystem_permissions
        ):
            raise LinuxControlError("linux_nested_owned_launch_unsupported")
        supplied = options.pop("env", None)
        environment = dict(os.environ if supplied is None else supplied)
        environment[ENVIRONMENT] = os.environ[ENVIRONMENT]
        environment[TOKEN_ENVIRONMENT] = os.environ[TOKEN_ENVIRONMENT]
        # Launch the target argument vector in the verified inherited namespace.
        return subprocess.Popen(argv, env=environment, **options)  # nosec B603
    if (
        not sys.platform.startswith("linux")
        or not hasattr(os, "pidfd_open")
        or not hasattr(signal, "pidfd_send_signal")
    ):
        raise LinuxControlError("linux_pidfd_unavailable")
    if independent:
        _self_pids()
    else:
        _boot()
    value = token or uuid4().hex
    if not re.fullmatch(r"[a-f0-9]{32}", value):
        raise LinuxControlError("linux_launch_token_invalid")
    if (
        options.get("shell")
        or options.get("preexec_fn") is not None
        or options.get("executable") is not None
        or (
            preserve_filesystem_permissions
            and any(
                options.get(name) is not None
                for name in ("user", "group", "extra_groups")
            )
        )
    ):
        raise LinuxControlError("linux_launch_option_unsupported")
    filesystem_ids = (
        _ordinary_filesystem_ids() if preserve_filesystem_permissions else None
    )
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    process: subprocess.Popen[bytes] | None = None
    job: OwnedNamespace | None = None
    try:
        supplied = options.pop("env", None)
        environment = dict(os.environ if supplied is None else supplied)
        if current is None:
            environment.pop(ENVIRONMENT, None)
        environment[TOKEN_ENVIRONMENT] = value
        # Target loader settings may execute arbitrary code before Python main.
        # The trusted carrier receives only a fixed interpreter environment;
        # target environment travels over the private socket until after GO.
        carrier_environment = {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            TOKEN_ENVIRONMENT: value,
        }
        forwarded = tuple(options.pop("pass_fds", ()))
        options.setdefault("start_new_session", True)
        # Start the fixed carrier code in the current interpreter.
        process = subprocess.Popen(  # nosec B603
            [sys.executable, "-I", "-B", "-c", _HELPER, str(child.fileno())],
            env=carrier_environment,
            pass_fds=(*forwarded, child.fileno()),
            **options,
        )
        child.close()
        parent.settimeout(10)
        request = {
            "argv": argv,
            "token": value,
            "identity": identity or {},
            "pass_fds": forwarded,
            "environment": environment,
            "ephemeral": independent,
            "single_process": single_process,
        }
        if filesystem_ids is not None:
            request["filesystem_ids"] = filesystem_ids
        packet = json.dumps(request).encode()
        if len(packet) > _LIMIT:
            raise LinuxControlError("linux_launch_packet_too_large")
        parent.send(packet)
        raw = parent.recv(_LIMIT + 1)
        if not raw:
            raise LinuxControlError("linux_helper_unavailable")
        if len(raw) > _LIMIT:
            raise LinuxControlError()
        facts = json.loads(raw)
        if "error" in facts:
            raise LinuxControlError(str(facts["error"]))
        job = (
            EphemeralNamespace(facts, local_carrier=process.pid)
            if independent
            else reopen(facts, pid=process.pid, identity=identity or {})
        )
        valid_name = (
            _valid_ephemeral_tree(job.name, value)
            if independent
            else validate_tree_id(job.name, value)
        )
        if not valid_name or job.active() == 0:
            raise LinuxControlError()
        if receipt_path is not None:
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = receipt_path.with_name(
                "." + receipt_path.name + "." + uuid4().hex
            )
            try:
                with temporary.open("x", encoding="utf-8") as stream:
                    stream.write(json.dumps(facts, sort_keys=True) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, receipt_path)
                directory = os.open(receipt_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)
        setattr(process, "native_job", job)
        setattr(process, "native_facts", facts)
        parent.send(b"GO")
        return process
    except BaseException as error:
        parent.close()  # EOF before GO cannot execute target code.
        if job is not None:
            try:
                if not job.stop(deadline=time.monotonic() + 5):
                    error.add_note("linux_namespace_cleanup_timeout")
            except OSError as cleanup:
                error.add_note(f"linux_namespace_cleanup_failed:{cleanup.errno}")
            finally:
                try:
                    job.close()
                except OSError as cleanup:
                    error.add_note(f"linux_descriptor_cleanup_failed:{cleanup.errno}")
        if process is not None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except (OSError, subprocess.SubprocessError) as cleanup:
                    error.add_note(
                        f"linux_carrier_cleanup_failed:{type(cleanup).__name__}"
                    )
            except OSError as cleanup:
                error.add_note(f"linux_carrier_cleanup_failed:{cleanup.errno}")
        raise
    finally:
        parent.close()
        child.close()
