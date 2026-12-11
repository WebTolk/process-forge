"""Real sealed external CLI/helper regressions for manifest-only Core updates."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
QA = Path(
    os.environ.get(
        "PF_FILE_UPDATE_TEST_ROOT",
        Path(os.environ.get("PF_TEST_SCRATCH_ROOT", ROOT / ".pf/tmp"))
        / "file-update-tests",
    )
).resolve()
OLD = {
    "same.txt": b"same\n",
    "changed.txt": b"old\n",
    "removed.txt": b"removed\n",
    "missing.txt": b"missing\n",
    "old/sub/file.txt": b"obsolete\n",
}
NEW = {
    "same.txt": b"same\n",
    "changed.txt": b"new\n",
    "missing.txt": b"missing\n",
    "added.txt": b"added\n",
}
PRIVATE = {
    "processes/user/private.yaml": b"id: private-user\n",
    "processes/custom/nested/private.yml": b"id: private-custom\n",
    ".pf/runs/private.yaml": b"private project history\n",
    "runtime/user/keep": b"private runtime\n",
    "unknown.txt": b"unowned bytes\n",
}

PREAMBLE = """
import contextlib, importlib.util, io, json, os, runpy, sys, types
from pathlib import Path
manager, case, target, archive = map(Path, sys.argv[1:5])
leaf=(manager/'tools/pf_native_control.py').read_bytes()
native=types.ModuleType('pf_native_control')
native.__file__=str(manager/'tools/pf_native_control.py')
native._captured_source=leaf
sys.modules[native.__name__]=native
exec(compile(leaf,native.__file__,'exec',dont_inherit=True),native.__dict__)
saved_argv=sys.argv
sys.argv=[str(manager/'tools/processforge.py'),'--help']
with contextlib.redirect_stdout(io.StringIO()):
    try:
        runpy.run_path(sys.argv[0],run_name='__main__')
    except SystemExit as result:
        assert result.code==0
sys.argv=saved_argv
entry=native.bootstrap_entry(manager,trusted_leaf=leaf)
assert entry.publication is not None and entry.image is not None and entry.control is None
sys.path[:0]=[str(manager/'tools'),str(manager/'src')]
from processforge_core.maintenance.update import apply_update, CoreUpdateError, core_status, repair_status
from processforge_core.maintenance import file_update
def invoke(**options):
    try:
        return {'ok':True,'result':apply_update(target,archive,confirm=True,**options)}
    except CoreUpdateError as error:
        return {'ok':False,'code':error.code,'message':error.message}
def emit(value):
    (case/'probe-result.json').write_text(json.dumps(value,indent=2),encoding='utf-8')
    print(json.dumps(value,sort_keys=True))
"""


def sha(raw: bytes) -> str:
    """Hash the supplied fixture bytes with SHA-256."""
    return hashlib.sha256(raw).hexdigest()


def put(root: Path, relative: str, raw: bytes) -> None:
    """Write a fixture file relative to its distribution root."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def old_manifest(files: dict[str, bytes], *, version: str = "1.0.0") -> bytes:
    """Encode the installed manifest for the old fixture inventory."""
    return (
        json.dumps(
            {
                "schema_version": 1,
                "kind": "processforge.core_manifest",
                "version": version,
                "source": {"fixture": True},
                "generated_at": "fixture",
                "files": [
                    {"relative_path": path, "size": len(raw), "sha256": sha(raw)}
                    for path, raw in sorted(files.items())
                ],
            },
            indent=2,
        ).encode()
        + b"\n"
    )


def archive_bytes(build: Any) -> bytes:
    """Build an in-memory archive from the supplied fixture files."""
    import io

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for relative, raw in {
            **build.payload,
            "processforge-core.manifest.json": build.manifest,
        }.items():
            bundle.writestr(relative, raw)
    return stream.getvalue()


@pytest.fixture(scope="module")
def sealed() -> Any:
    """Prepare the sealed release inputs shared by the update scenarios."""
    base = QA / uuid.uuid4().hex
    base.mkdir(parents=True)
    spec = importlib.util.spec_from_file_location(
        "file_update_fixture_native", ROOT / "tools/pf_native_control.py"
    )
    assert spec is not None and spec.loader is not None
    native = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = native
    spec.loader.exec_module(native)
    payload = {
        path.relative_to(ROOT).as_posix(): native.canonical_release_bytes(
            path.read_bytes()
        )
        for directory in ("src", "tools")
        for path in (ROOT / directory).rglob("*.py")
    }
    payload.update(
        {
            "bin/pf.py": (ROOT / "bin/pf.py").read_bytes(),
            "VERSION": b"1.0.0\n",
            native.INVENTORY: b"",
            **OLD,
        }
    )
    build = native.build_publication(
        payload,
        version="1.0.0",
        source={"fixture": "external file-update manager"},
        generated_at="fixture",
    )
    manager = (base / "manager").resolve()
    for relative, raw in {**build.payload, native.MANIFEST: build.manifest}.items():
        put(manager, relative, raw)

    def incoming(extra: dict[str, bytes] | None = None) -> Any:
        return native.build_publication(
            {
                native.LEAF: (ROOT / native.LEAF).read_bytes(),
                native.INVENTORY: b"",
                "VERSION": b"2.0.0\n",
                **NEW,
                **(extra or {}),
            },
            version="2.0.0",
            source={"fixture": True},
            generated_at="fixture",
        )

    return {
        "native": native,
        "manager": manager,
        "manager_build": build,
        "base": base,
        "incoming": incoming,
        "archive": archive_bytes(incoming()),
    }


@dataclass
class Harness:
    """Run update probes against a disposable candidate and installed Core."""

    root: Path
    target: Path
    archive: Path
    manager: Path

    def run(self, body: str, *, timeout: int = 30) -> dict[str, Any]:
        """Execute a Python probe in the fixture distribution."""
        script = self.root / ("probe-" + uuid.uuid4().hex + ".py")
        script.write_text(PREAMBLE + "\n" + textwrap.dedent(body), encoding="utf-8")
        return self.command(
            [
                sys.executable,
                "-I",
                "-B",
                str(script),
                str(self.manager),
                str(self.root),
                str(self.target),
                str(self.archive),
            ],
            script.stem,
            timeout=timeout,
        )

    def command(
        self, command: list[str], label: str, *, timeout: int = 30
    ) -> dict[str, Any]:
        """Run a fixture command and check its expected exit status."""
        result = subprocess.run(
            command,
            cwd=self.root,
            env={k: v for k, v in os.environ.items() if not k.startswith("PF_")},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        (self.root / (label + ".stdout.log")).write_text(
            result.stdout, encoding="utf-8"
        )
        (self.root / (label + ".stderr.log")).write_text(
            result.stderr, encoding="utf-8"
        )
        (self.root / (label + ".command.json")).write_text(
            json.dumps(
                {
                    "command": command,
                    "cwd": str(self.root),
                    "exit_code": result.returncode,
                    "timeout": timeout,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads((self.root / "probe-result.json").read_text(encoding="utf-8"))

    def snapshot(self) -> dict[str, bytes]:
        """Capture the contents of the fixture's owned and private paths."""
        names = {*OLD, *NEW, *PRIVATE, "processforge-core.manifest.json"}
        return {
            name: (self.target / name).read_bytes()
            for name in names
            if (self.target / name).is_file()
        }

    def assert_no_apply(self, before: dict[str, bytes]) -> None:
        """Verify that a refused apply preserved the target and left no intent."""
        assert self.snapshot() == before
        assert not (self.target / "runtime/core-update/in-progress.json").exists()
        assert not (self.target / "runtime/core-update/last-apply.json").exists()
        assert not (self.target / "runtime/core-update/backups").exists()


@pytest.fixture
def fixture(sealed: Any) -> Harness:
    """Create an isolated installed target for one update test."""
    root = sealed["base"] / uuid.uuid4().hex
    target = root / "target"
    target.mkdir(parents=True)
    for relative, raw in {
        **OLD,
        **PRIVATE,
        "processforge-core.manifest.json": old_manifest(OLD),
    }.items():
        put(target, relative, raw)
    archive = root / "incoming.zip"
    archive.write_bytes(sealed["archive"])
    return Harness(root, target.resolve(), archive, sealed["manager"])


def test_actual_external_sealed_cli_updates_manifest_only_target(
    fixture: Harness,
) -> None:
    """Update an external target whose ownership is recorded by its manifest."""
    script = """
import json, subprocess, sys
from pathlib import Path
manager,case,target,archive=map(Path,sys.argv[1:])
command=[sys.executable,'-I','-B',str(manager/'bin/pf.py'),'core-update','apply','--core-root',str(target),'--archive',str(archive),'--confirm']
result=subprocess.run(command,cwd=case,capture_output=True,text=True,timeout=30)
(case/'actual-cli.stdout.log').write_text(result.stdout)
(case/'actual-cli.stderr.log').write_text(result.stderr)
(case/'actual-cli.command.json').write_text(json.dumps({'command':command,'exit_code':result.returncode},indent=2))
assert result.returncode==0,result.stdout+result.stderr
(case/'probe-result.json').write_text(result.stdout)
"""
    # The real launcher is an accepted payload member too.
    launcher = fixture.manager / "bin/pf.py"
    assert launcher.is_file()
    path = fixture.root / "actual-cli-driver.py"
    path.write_text(textwrap.dedent(script), encoding="utf-8")
    result = fixture.command(
        [
            sys.executable,
            "-I",
            "-B",
            str(path),
            str(fixture.manager),
            str(fixture.root),
            str(fixture.target),
            str(fixture.archive),
        ],
        "cli-driver",
    )
    assert result["status"] == "applied" and result["maintenance_mode"] == "file_only"
    for relative, raw in NEW.items():
        assert (fixture.target / relative).read_bytes() == raw
    for relative, raw in PRIVATE.items():
        assert (fixture.target / relative).read_bytes() == raw
    assert not (fixture.target / "removed.txt").exists()
    assert not (fixture.target / "old").exists()
    assert not (fixture.target / "runtime/native-control").exists()
    assert not (fixture.target / "runtime/managed-ingress").exists()


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_core_update_refuses_stale_channel_baseline(
    fixture: Harness, operation: str
) -> None:
    """Refuse a channel update against a stale candidate baseline."""
    before = fixture.snapshot()
    command = [
        sys.executable,
        "-I",
        "-B",
        str(fixture.manager / "bin/pf.py"),
        "core-update",
        operation,
        "--core-root",
        str(fixture.target),
        "--archive",
        str(fixture.archive),
        "--expected-installed-version",
        "0.9.0",
    ]
    if operation == "apply":
        command.append("--confirm")
    result = subprocess.run(
        command,
        cwd=fixture.root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout)["error"]["code"] == "installed_version_mismatch"
    fixture.assert_no_apply(before)


@pytest.mark.parametrize("version_file", [b"1.3.1\n", b" \n", b"\xff", None])
def test_distribution_version_matches_manifest_on_both_routes(
    sealed: Any, fixture: Harness, version_file: bytes | None
) -> None:
    """Match distribution version and manifest on both update routes."""
    native = sealed["native"]
    payload = {
        path: (ROOT / path).read_bytes()
        for path in (native.LEAF, "bin/pf.py", "tools/processforge.py")
    }
    payload[native.INVENTORY] = b""
    if version_file is not None:
        payload["VERSION"] = version_file
    release = native.build_publication(
        payload, version="2.0.0", source={"fixture": True}, generated_at="fixture"
    )
    archive_raw = archive_bytes(release)
    fixture.archive.write_bytes(archive_raw)
    before = evidence_snapshot(fixture)
    for operation in ("plan", "apply"):
        command = [
            sys.executable,
            "-I",
            "-B",
            str(fixture.manager / "bin/pf.py"),
            "core-update",
            operation,
            "--core-root",
            str(fixture.target),
            "--archive",
            str(fixture.archive),
        ]
        if operation == "apply":
            command.append("--confirm")
        cli = subprocess.run(command, cwd=fixture.root, capture_output=True, timeout=30)
        assert cli.returncode == 1, (cli.stdout, cli.stderr)
        assert json.loads(cli.stdout)["error"]["code"] == "core_version_mismatch"
        assert evidence_snapshot(fixture) == before
        assert not (fixture.target / "runtime/core-update").exists()
    channel = fixture.run("""
        import hashlib
        from functools import partial
        from processforge_core.maintenance.core_candidate import apply_core_candidate, verify_core_candidate
        workplace = case / "workplace"
        workplace.mkdir()
        candidate = {
            "subject": {"type": "processforge_core", "id": "processforge"},
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "installed_version": "1.0.0",
            "available_version": "2.0.0",
        }
        apply = partial(apply_core_candidate, core_root=target, workplace=workplace,
                        dry_run=False, manage_runtime=False)
        codes = []
        for operation in (verify_core_candidate, apply):
            try:
                operation(archive, candidate)
            except CoreUpdateError as error:
                codes.append(error.code)
        emit({"codes": codes, "staged": any(workplace.iterdir())})
    """)
    assert channel == {"codes": ["core_version_mismatch"] * 2, "staged": False}
    assert evidence_snapshot(fixture) == before
    assert fixture.archive.read_bytes() == archive_raw


def test_partial_release_without_version_can_apply(
    sealed: Any, fixture: Harness
) -> None:
    """Apply a partial release whose manifest omits its version."""
    native = sealed["native"]
    partial = native.build_publication(
        {native.LEAF: (ROOT / native.LEAF).read_bytes(), native.INVENTORY: b"", **NEW},
        version="2.0.0",
        source={"fixture": True},
        generated_at="fixture",
    )
    fixture.archive.write_bytes(archive_bytes(partial))
    result = fixture.run("emit(invoke())")
    assert result["ok"], result
    assert (fixture.target / native.MANIFEST).read_bytes() == partial.manifest
    assert (fixture.target / "changed.txt").read_bytes() == NEW["changed.txt"]
    assert not (fixture.target / "VERSION").exists()


def test_channel_installs_verified_bytes_after_download_path_changes(
    sealed: Any, fixture: Harness
) -> None:
    """Keep installing the verified bytes after the download path changes."""
    native = sealed["native"]
    shutil.copytree(fixture.manager, fixture.target, dirs_exist_ok=True)
    prepare_workplace(fixture)
    release = native.build_publication(
        {**sealed["manager_build"].payload, "VERSION": b"2.0.0\r\n"},
        version="2.0.0",
        source={"fixture": True},
        generated_at="fixture",
    )
    raw = archive_bytes(release)
    fixture.archive.write_bytes(raw)
    result = fixture.run(
        """
        import hashlib
        from processforge_core.maintenance import core_candidate
        candidate = {
            "subject": {"type": "processforge_core", "id": "processforge"},
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "installed_version": "1.0.0",
            "available_version": "2.0.0",
        }
        prepare = core_candidate._prepare_installer
        def replace_download(directory, raw, build):
            archive.write_bytes(b"replaced download")
            prepare(directory, raw, build)
        core_candidate._prepare_installer = replace_download
        status = core_candidate.apply_core_candidate(
            archive, candidate, target, case / "workplace",
            dry_run=False, manage_runtime=False,
        )
        emit({"status": status})
        """,
        timeout=90,
    )
    assert result["status"] == 0
    assert fixture.archive.read_bytes() == b"replaced download"
    assert (fixture.target / "VERSION").read_bytes() == release.payload["VERSION"]
    assert (fixture.target / native.MANIFEST).read_bytes() == release.manifest
    record = json.loads(
        (fixture.target / "runtime/core-update/last-apply.json").read_bytes()
    )
    assert record["archive_sha256"] == sha(raw)


CHANNEL_UPDATE = """
import hashlib
import time
from processforge_core.maintenance import core_candidate

workplace = case / "workplace"
candidate = {
    "subject": {"type": "processforge_core", "id": "processforge"},
    "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    "installed_version": "1.0.0",
    "available_version": "2.0.0",
}

def channel_update(*, dry_run):
    started = time.monotonic()
    try:
        status = core_candidate.apply_core_candidate(
            archive, candidate, target, workplace,
            dry_run=dry_run, manage_runtime=False,
        )
        return {"status": status, "elapsed": time.monotonic() - started}
    except CoreUpdateError as error:
        return {"code": error.code, "elapsed": time.monotonic() - started}
"""


@pytest.mark.parametrize("phase", ["help", "plan", "legacy"])
def test_channel_help_and_plan_deadlines(
    sealed: Any, fixture: Harness, phase: str
) -> None:
    """Check channel help and planning deadlines."""
    prepare_workplace(fixture)
    launcher = """
    import sys
    import time
    from pathlib import Path

    phase = PHASE
    assert sys.flags.isolated and sys.flags.dont_write_bytecode
    help_requested = "--help" in sys.argv
    if help_requested and phase != "help":
        print("usage: ProcessForge core-update plan --core-root --archive")
    elif phase == "legacy":
        assert "--expected-installed-version" not in sys.argv
        assert sys.argv[1:3] == ["core-update", "plan"]
    else:
        Path(MARKER).write_text(phase, encoding="utf-8")
        time.sleep(8)
    """
    marker = fixture.root / "entered"
    launcher = textwrap.dedent(launcher)
    launcher = launcher.replace("PHASE", repr(phase))
    launcher = launcher.replace("MARKER", repr(str(marker)))
    build = sealed["incoming"]({"tools/processforge.py": launcher.encode()})
    fixture.archive.write_bytes(archive_bytes(build))
    before = fixture.snapshot()
    result = fixture.run(
        CHANNEL_UPDATE
        + """
core_candidate._INSTALLER_HELP_TIMEOUT = 2.0
core_candidate._INSTALLER_PLAN_TIMEOUT = 2.0
emit(channel_update(dry_run=True))
""",
        timeout=15,
    )
    if phase == "legacy":
        assert result["status"] == 0
    else:
        assert marker.read_text(encoding="utf-8") == phase
        assert result["code"] == f"core_installer_{phase}_timeout"
        assert result["elapsed"] < 6
    fixture.assert_no_apply(before)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux namespaces and DAC")
def test_linux_channel_installer_preserves_filesystem_permissions(
    sealed: Any, fixture: Harness
) -> None:
    """Preserve filesystem permissions through the Linux channel updater."""
    native = sealed["native"]
    shutil.copytree(fixture.manager, fixture.target, dirs_exist_ok=True)
    prepare_workplace(fixture)
    probe = textwrap.dedent(
        """
        import errno
        import json
        import os
        import sys
        from pathlib import Path

        def inspect_permissions(case, phase):
            tools = case / "target/tools"
            directory = tools.stat()
            assert (directory.st_uid, directory.st_gid) == (os.getuid(), os.getgid())
            (case / "workplace" / phase).write_bytes(b"allowed")
            try:
                with (tools / phase).open("xb"):
                    pass
            except PermissionError as error:
                denied = error.errno
            else:
                denied = None
            status = dict(
                line.split(":\\t", 1)
                for line in Path("/proc/self/status").read_text().splitlines()
                if ":\\t" in line
            )
            return {
                "denied": denied,
                "uid": status["Uid"].split(),
                "gid": status["Gid"].split(),
                "caps": [int(status[name], 16) for name in
                         ("CapInh", "CapPrm", "CapEff", "CapAmb")],
                "no_new_privs": int(status["NoNewPrivs"]),
                "namespaces": [os.readlink("/proc/self/ns/" + name)
                               for name in ("pid", "user")],
            }
        """
    )
    observe_installer = textwrap.dedent(
        """
        if sys.argv[1:3] in (["core-update", "plan"], ["core-update", "apply"]):
            case = Path(os.environ["PF_FILE_UPDATE_DAC_FIXTURE"])
            phase = sys.argv[2] + ("-help" if "--help" in sys.argv else "")
            receipt = case / "target/runtime/core-update/.file-maintenance.writer.json"
            result = inspect_permissions(case, phase)
            result["facts"] = json.loads(os.environ["PF_NATIVE_NAMESPACE"])
            result["receipt"] = json.loads(receipt.read_bytes()) if receipt.is_file() else None
            (case / (phase + ".json")).write_text(json.dumps(result), encoding="utf-8")
        """
    )
    payload = {**sealed["manager_build"].payload, **NEW, "VERSION": b"2.0.0\n"}
    cli = "tools/processforge.py"
    entry = b'if __name__ == "__main__":'
    assert payload[cli].count(entry) == 1
    payload[cli] = payload[cli].replace(
        entry, (probe + observe_installer).encode() + entry
    )
    release = native.build_publication(
        payload, version="2.0.0", source={"fixture": True}, generated_at="fixture"
    )
    raw = archive_bytes(release)
    fixture.archive.write_bytes(raw)
    tools = fixture.target / "tools"
    original_mode = stat.S_IMODE(tools.stat().st_mode)
    try:
        tools.chmod(0o555)
        result = fixture.run(
            CHANNEL_UPDATE
            + probe
            + """
os.environ["PF_FILE_UPDATE_DAC_FIXTURE"] = str(case)
ordinary = inspect_permissions(case, "ordinary")
assert ordinary["denied"] == errno.EACCES and not any(ordinary["caps"]), ordinary
emit({"ordinary": ordinary, "plan": channel_update(dry_run=True),
      "apply": channel_update(dry_run=False)})
""",
            timeout=60,
        )
    finally:
        tools.chmod(original_mode)

    ordinary = result["ordinary"]
    for phase in ("plan-help", "plan", "apply-help", "apply"):
        observed = json.loads((fixture.root / (phase + ".json")).read_bytes())
        assert observed["denied"] == ordinary["denied"], (phase, observed)
        assert observed["uid"] == ordinary["uid"] and observed["gid"] == ordinary["gid"]
        assert observed["caps"] == ordinary["caps"] and observed["no_new_privs"] == 1
        assert (fixture.root / "workplace" / phase).read_bytes() == b"allowed"
        facts = observed["facts"]
        pidns, userns = facts["job_name"].split(":")[-2:]
        assert observed["namespaces"] == [f"pid:[{pidns}]", f"user:[{userns}]"]
        assert all(
            inside != outside
            for inside, outside in zip(
                observed["namespaces"], ordinary["namespaces"], strict=True
            )
        )
        if phase.startswith("apply"):
            assert observed["receipt"] == facts
            assert facts["identity"]["root"] == str(fixture.target)
            assert facts["identity"]["archive_sha256"] == sha(raw)
        else:
            assert observed["receipt"] is None

    assert result["plan"]["status"] == 0 and result["apply"]["status"] == 1, result
    state = fixture.target / "runtime/core-update"
    journal = state / "in-progress.json"
    progress = json.loads(journal.read_bytes())
    assert progress["error"]["code"] == "file_operation_failed"
    assert progress["error"]["errno"] == errno.EACCES
    assert not (state / ".file-maintenance.writer.json").exists()
    (retained,) = (fixture.root / "workplace").glob("pf-core-release-*")
    pinned = retained / "release.zip"
    assert pinned.read_bytes() == raw
    resumed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(fixture.manager / cli),
            "core-update",
            "repair",
            "--resume",
            "--core-root",
            str(fixture.target),
            "--workplace-root",
            str(fixture.root / "workplace"),
            "--archive",
            str(pinned),
            "--confirm",
        ],
        cwd=fixture.root,
        capture_output=True,
        timeout=40,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    applied = json.loads(resumed.stdout)
    assert applied["status"] == "applied" and applied["resumed"]
    assert applied["update_id"] == progress["update_id"]
    assert applied["archive_sha256"] == progress["archive_sha256"] == sha(raw)
    assert applied["failure_history"] == progress["failure_history"]
    assert not journal.exists()
    assert (fixture.target / native.MANIFEST).read_bytes() == release.manifest


@pytest.mark.parametrize(
    "confirmation",
    [
        "confirmed",
        "unflagged",
        "unconfirmed",
        "legacy",
        pytest.param(
            "previous-boot",
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"), reason="Linux boot identity"
            ),
        ),
    ],
)
def test_channel_apply_timeout_stops_writer_before_resume(
    sealed: Any, fixture: Harness, confirmation: str
) -> None:
    """Stop the updater on timeout before any resumed writes."""
    native = sealed["native"]
    saved_installer = os.environ.get("PF_TEST_SAVED_INSTALLER")
    if saved_installer is not None:
        saved_installer = str(Path(saved_installer).resolve(strict=True))
    shutil.copytree(fixture.manager, fixture.target, dirs_exist_ok=True)
    old_target_manifest = (fixture.target / native.MANIFEST).read_bytes()
    prepare_workplace(fixture)
    payload = {**sealed["manager_build"].payload, **NEW, "VERSION": b"2.0.0\n"}
    cli = "tools/processforge.py"
    hook = r"""
    if LEGACY and "--help" in sys.argv and sys.argv[1:3] == ["core-update", "apply"]:
        print("usage: ProcessForge core-update apply --core-root --archive --confirm")
        raise SystemExit(0)
    if sys.argv[1:3] == ["core-update", "apply"] and "--confirm" in sys.argv:
        import subprocess
        import time
        from pathlib import Path
        from processforge_core.maintenance import file_update as fixture_file_update

        writer_target = Path(sys.argv[sys.argv.index("--core-root") + 1])
        workplace = Path(sys.argv[sys.argv.index("--workplace-root") + 1])
        assert sys.flags.isolated and sys.flags.dont_write_bytecode
        if UNFLAGGED:
            # Earlier controllers delegated native ownership without an option.
            sys.argv.remove("--require-managed-writer")
        if LEGACY:
            from contextlib import contextmanager
            from processforge_core.runtime.execution_admission import registry_file_lock

            @contextmanager
            def legacy_maintenance(root, **_):
                lock = root / "runtime/core-update/file-maintenance"
                with registry_file_lock(lock, timeout_seconds=30, stale_after_seconds=0):
                    yield

            assert "--expected-installed-version" not in sys.argv
            fixture_file_update.file_maintenance = legacy_maintenance
        replace_file = fixture_file_update.os.replace

        def delayed_replace(source, destination, *args, **kwargs):
            replace_file(source, destination, *args, **kwargs)
            if Path(destination) == writer_target / "changed.txt":
                subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", WRITER, str(workplace)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline:
                    if (workplace / "exit-parent").exists():
                        import os

                        os._exit(37)
                    time.sleep(0.02)

        fixture_file_update.os.replace = delayed_replace
    """
    writer = """
import sys, time
from pathlib import Path
workplace = Path(sys.argv[1])
deadline = time.monotonic() + 45
with (workplace / "writer").open("ab", buffering=0) as heartbeat:
    while time.monotonic() < deadline and not (workplace / "stop-writer").exists():
        heartbeat.write(b"x")
        time.sleep(0.03)
"""
    entry = b'if __name__ == "__main__":'
    assert payload[cli].count(entry) == 1
    hook = textwrap.dedent(hook).replace("LEGACY", repr(confirmation == "legacy"))
    hook = hook.replace("UNFLAGGED", repr(confirmation == "unflagged"))
    hook = hook.replace("WRITER", repr(textwrap.dedent(writer)))
    payload[cli] = payload[cli].replace(entry, hook.encode() + entry)
    build = native.build_publication(
        payload, version="2.0.0", source={"fixture": True}, generated_at="fixture"
    )
    raw = archive_bytes(build)
    fixture.archive.write_bytes(raw)
    result = fixture.run(
        CHANNEL_UPDATE
        + """
import subprocess

from processforge_core.runtime.execution_admission import (
    _registry_lock_owner_alive, registry_file_lock,
)

heartbeat = workplace / "writer"
state = target / "runtime/core-update"
lock = state / "file-maintenance"
marker = state / ".file-maintenance.lock"
receipt = state / ".file-maintenance.writer.json"
journal = state / "in-progress.json"
core_candidate._INSTALLER_APPLY_TIMEOUT = 8.0
core_candidate._PROCESS_EXIT_TIMEOUT = 12.0
spawn = getattr(core_candidate, "spawn_owned", None)
retained_owner = None
observations = {}

def size():
    return heartbeat.stat().st_size

def contender(label, expected, *, resume=True, installer=None):
    (retained,) = workplace.glob("pf-core-release-*")
    pinned = retained / "release.zip"
    before = journal.read_bytes()
    before_zip = pinned.read_bytes() if installer is not None else None
    before_size = size()
    subcommand = ["repair", "--resume"] if resume else ["apply"]
    result = subprocess.run(
        [sys.executable, "-I", "-B", installer or str(manager / "tools/processforge.py"),
         "core-update", *subcommand, "--core-root", str(target),
         "--archive", str(pinned), "--confirm", "--workplace-root", str(workplace)],
        cwd=case, capture_output=True, text=True, timeout=8,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    error = json.loads(result.stdout)["error"]
    assert error["code"] == expected, error
    assert journal.read_bytes() == before and size() > before_size
    if before_zip is not None:
        assert pinned.read_bytes() == before_zip
    if installer is not None:
        assert error["message"] == "file recovery proof or target state differs", error
    observations[label] = {"refusal": error["code"], "before": before_size, "after": size()}

def observe_spawn(*args, **kwargs):
    process = spawn(*args, **kwargs)
    if "apply" not in args[0] or "--help" in args[0]:
        return process
    owner = process.native_job
    stop_tree = owner.stop

    def stop_after_parent_exit(*, deadline):
        global retained_owner
        assert size() > 0
        stale = marker.read_bytes()
        (workplace / "exit-parent").touch()
        while _registry_lock_owner_alive(json.loads(stale)) is not False:
            assert time.monotonic() < deadline, "installer parent did not exit"
            time.sleep(0.02)
        assert marker.read_bytes() == stale
        contender("during_teardown", "plan_blocked")
        if CONFIRMATION in {"unconfirmed", "previous-boot"}:
            facts = process.native_facts
            retained_owner = native.reopen_job(facts, pid=facts["pid"], identity=facts["identity"])
            assert retained_owner is not None and retained_owner.active()
            return False
        return stop_tree(deadline=deadline)

    ready_deadline = time.monotonic() + 15
    try:
        while not heartbeat.is_file():
            assert process.poll() is None, "installer exited before starting the writer"
            assert time.monotonic() < ready_deadline, "installer writer did not start"
            time.sleep(0.02)
    except BaseException:
        try:
            stop_tree(deadline=time.monotonic() + 5)
        finally:
            owner.close()
        raise
    owner.stop = stop_after_parent_exit
    return process

if spawn is not None:
    core_candidate.spawn_owned = observe_spawn
try:
    result = channel_update(dry_run=False)
    if CONFIRMATION == "legacy":
        assert not journal.exists() and not heartbeat.exists()
        emit(result)
        raise SystemExit(0)
    if retained_owner is not None:
        assert receipt.is_file() and marker.is_file()
        contender("after_unconfirmed_exit", "plan_blocked")
        if SAVED_INSTALLER is not None:
            contender("saved_installer_refuses", "plan_blocked", installer=SAVED_INSTALLER)
        contender("apply_during_recovery", "plan_blocked", resume=False)
        facts = receipt.read_bytes()
        try:
            receipt.write_bytes(b"invalid receipt")
            contender("unverifiable_receipt", "core_subprocess_exit_unconfirmed")
            assert receipt.read_bytes() == b"invalid receipt"
        finally:
            receipt.write_bytes(facts)
        assert retained_owner.stop(deadline=time.monotonic() + 5)
        assert receipt.read_bytes() == facts
        if CONFIRMATION == "previous-boot":
            recorded = json.loads(facts)
            kind, boot_id, ticks = recorded["birth_id"].split(":")
            previous_boot = "00000000-0000-0000-0000-000000000001"
            assert boot_id != previous_boot
            recorded["birth_id"] = f"{kind}:{previous_boot}:{ticks}"
            receipt.write_text(json.dumps(recorded), encoding="utf-8")
    # On the checkpoint, the legacy guard is acquirable while the separate
    # descendant is still writing. Capture growth under the guard in either case.
    guard = (
        registry_file_lock(lock, timeout_seconds=1, stale_after_seconds=0)
        if spawn is None
        else contextlib.nullcontext()
    )
    with guard:
        before_size = size()
        time.sleep(0.3)
        result["writer_stopped"] = size() == before_size
        result["writer_sizes"] = [before_size, size()]
    result["observations"] = observations
    emit(result)
finally:
    (workplace / "stop-writer").touch()
    if retained_owner is not None:
        retained_owner.close()
""".replace("CONFIRMATION", repr(confirmation)).replace(
            "SAVED_INSTALLER", repr(saved_installer)
        ),
        timeout=40,
    )
    if confirmation == "legacy":
        assert result["code"] == "core_installer_writer_unsupported", result
        assert (fixture.target / native.MANIFEST).read_bytes() == old_target_manifest
        assert (fixture.target / "changed.txt").read_bytes() == OLD["changed.txt"]
        return
    assert result["writer_stopped"], result
    expected_error = (
        "core_subprocess_exit_unconfirmed"
        if confirmation in {"unconfirmed", "previous-boot"}
        else "core_installer_apply_timeout"
    )
    assert result["code"] == expected_error, result
    refusals = {
        label: observed["refusal"] for label, observed in result["observations"].items()
    }
    assert refusals["during_teardown"] == "plan_blocked"
    if confirmation in {"unconfirmed", "previous-boot"}:
        assert refusals["after_unconfirmed_exit"] == "plan_blocked"
        if saved_installer is not None:
            assert refusals["saved_installer_refuses"] == "plan_blocked"
        assert refusals["apply_during_recovery"] == "plan_blocked"
        assert refusals["unverifiable_receipt"] == expected_error
    assert result["elapsed"] < 25
    assert (fixture.target / "changed.txt").read_bytes() == NEW["changed.txt"]
    workplace = fixture.root / "workplace"
    (retained,) = workplace.glob("pf-core-release-*")
    pinned = retained / "release.zip"
    assert pinned.read_bytes() == raw
    journal = fixture.target / "runtime/core-update/in-progress.json"
    receipt = journal.with_name(".file-maintenance.writer.json")
    assert receipt.exists() == (confirmation in {"unconfirmed", "previous-boot"})
    if "saved_installer_refuses" not in refusals:
        assert journal.with_name(".file-maintenance.lock").is_file()
    progress = json.loads(journal.read_bytes())
    assert progress["recovery_evidence"]["version"] == 2
    assert progress["archive_sha256"] == sha(raw)
    assert {"op": "write", "path": "changed.txt"} in progress["pending_operations"]
    assert (fixture.target / native.MANIFEST).read_bytes() == old_target_manifest

    resumed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(fixture.manager / "tools/processforge.py"),
            "core-update",
            "repair",
            "--core-root",
            str(fixture.target),
            "--resume",
            "--archive",
            str(pinned),
            "--confirm",
            "--workplace-root",
            str(workplace),
        ],
        cwd=fixture.root,
        env={k: v for k, v in os.environ.items() if not k.startswith("PF_")},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=40,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    applied = json.loads(resumed.stdout)
    assert applied["status"] == "applied" and applied["resumed"]
    assert applied["update_id"] == progress["update_id"]
    assert applied["archive_sha256"] == sha(raw)
    assert not journal.exists()
    assert not receipt.exists()
    for relative, raw in {**NEW, **PRIVATE}.items():
        assert (fixture.target / relative).read_bytes() == raw


@pytest.mark.parametrize("startup", ["timeout", "ready"])
def test_managed_update_runtime_start_deadline_and_detach(
    sealed: Any, fixture: Harness, startup: str
) -> None:
    """Check the Runtime startup deadline and process detachment."""
    native = sealed["native"]
    shutil.copytree(fixture.manager, fixture.target, dirs_exist_ok=True)
    prepare_workplace(fixture)
    payload = {**sealed["manager_build"].payload, **NEW, "VERSION": b"2.0.0\n"}
    if startup == "timeout":
        cli = "tools/processforge.py"
        entry = b'if __name__ == "__main__":'
        hook = """
        if sys.argv[1:3] == ["runtime", "start"]:
            import time
            from pathlib import Path

            workplace = Path(sys.argv[sys.argv.index("--workplace") + 1])
            (workplace / "startup-entered").write_text("runtime start", encoding="utf-8")
            time.sleep(12)
        """
        assert payload[cli].count(entry) == 1
        payload[cli] = payload[cli].replace(
            entry, textwrap.dedent(hook).encode() + entry
        )
    build = native.build_publication(
        payload, version="2.0.0", source={"fixture": True}, generated_at="fixture"
    )
    fixture.archive.write_bytes(archive_bytes(build))
    result = fixture.run(
        CHANNEL_UPDATE
        + """
from types import SimpleNamespace

from pf_cli import core_update_lifecycle
from pf_runtime import service
from processforge_core.common.properties import DistributionMetadataReader

core = SimpleNamespace(resolve_workplace_root=lambda _: workplace)
core_candidate._CHANNEL_RUNTIME_TIMEOUT = 12.0
if STARTUP == "timeout":
    core_candidate._CHANNEL_RUNTIME_TIMEOUT = 0.5
    core_update_lifecycle._RUNTIME_LAUNCH_GRACE = 3.0
elapsed = None
launch = core_update_lifecycle.run_update_python

def timed_launch(*args, **kwargs):
    global elapsed
    started = time.monotonic()
    try:
        return launch(*args, **kwargs)
    finally:
        elapsed = time.monotonic() - started

core_update_lifecycle.run_update_python = timed_launch
try:
    with contextlib.redirect_stdout(io.StringIO()) as output:
        status = core_candidate.apply_core_candidate(
            archive, candidate, target, workplace,
            dry_run=False, manage_runtime=True,
        )
    installer_line, archive_line, response_text = output.getvalue().split("\\n", 2)
    assert installer_line.startswith("CORE_INSTALLER:") and archive_line.startswith("CORE_ARCHIVE:")
    response = json.loads(response_text)
    result = {"status": status, "response": response, "elapsed": elapsed}
    if STARTUP == "ready":
        observed = service.inspect_lifecycle(workplace, core)
        result["observed"] = {
            "kind": observed["kind"],
            "pid": observed["pid"],
            "loaded": observed["state"]["core_identity"]["loaded"]["build_id"],
            "installed": DistributionMetadataReader(target).read().build_id,
        }
    emit(result)
finally:
    state_path = service.service_path(workplace)
    state = service.read_json(state_path)
    if state.get("status") == "ready":
        code, body = service.http_json(
            "POST", state["endpoint"] + "/shutdown",
            token=service.load_token(workplace), payload={}, timeout=2.0,
        )
        assert code == 200, body
        deadline = time.monotonic() + 8
        while service.read_json(state_path).get("status") != "stopped" or service.lock_path(workplace).exists():
            assert time.monotonic() < deadline, "fixture Runtime failed to stop"
            time.sleep(0.05)
""".replace("STARTUP", repr(startup)),
        timeout=40,
    )
    assert result["response"]["status"] == "applied", result
    assert (fixture.target / "changed.txt").read_bytes() == NEW["changed.txt"]
    assert (fixture.target / native.MANIFEST).read_bytes() == build.manifest
    lifecycle = result["response"]["runtime_lifecycle"]
    if startup == "timeout":
        assert result["status"] == 2 and result["elapsed"] < 8
        assert (fixture.root / "workplace" / "startup-entered").is_file()
        assert lifecycle["start"] == "timed_out"
        assert lifecycle["required_action"] == "inspect_runtime_status_and_start"
    else:
        assert result["status"] == 0, lifecycle
        observed = result["observed"]
        assert observed["kind"] == "ready"
        assert observed["pid"] == lifecycle["start"]["pid"]
        assert observed["loaded"] == observed["installed"] != "unknown"


@pytest.mark.parametrize("locally_modified", [False, True])
def test_removed_owned_file_becomes_directory(
    fixture: Harness, sealed: Any, locally_modified: bool
) -> None:
    """Check file-to-directory replacement for a previously owned path."""
    ancestor = fixture.target / "removed.txt"
    if locally_modified:
        ancestor.write_bytes(b"local ancestor bytes\n")
    preimage = ancestor.read_bytes()
    relative = "removed.txt/child.txt"
    fixture.archive.write_bytes(
        archive_bytes(sealed["incoming"]({relative: b"new child\n"}))
    )

    result = fixture.run("emit(invoke())")

    assert result["ok"], result
    assert (fixture.target / relative).read_bytes() == b"new child\n"
    backup = Path(result["result"]["backup_dir"])
    assert (backup / "files/removed.txt").read_bytes() == preimage
    proof = json.loads((backup / "control/recovery-proof.json").read_bytes())
    assert proof["initial"][relative] is None
    for name, raw in PRIVATE.items():
        assert (fixture.target / name).read_bytes() == raw


def test_unowned_file_cannot_become_directory(fixture: Harness, sealed: Any) -> None:
    """Preserve an unowned file that conflicts with a new directory."""
    fixture.archive.write_bytes(
        archive_bytes(sealed["incoming"]({"unknown.txt/child.txt": b"new child\n"}))
    )
    before = fixture.snapshot()

    result = fixture.run("emit(invoke())")

    assert not result["ok"] and result["code"] == "plan_blocked", result
    fixture.assert_no_apply(before)


@pytest.mark.parametrize("direct", [False, True])
def test_same_root_file_update_refuses_without_writes(
    fixture: Harness, direct: bool
) -> None:
    """Reject applying a file update to the running source root."""
    fixture.target = fixture.manager
    before = fixture.snapshot()
    body = """
try:
    result=file_update.apply_file_update(target,archive,workplace_root=None) if DIRECT else apply_update(target,archive,confirm=True)
except CoreUpdateError as error:
    emit({'code':error.code})
else:
    raise AssertionError('same-root file updater accepted')
""".replace("DIRECT", repr(direct))
    assert fixture.run(body)["code"] == "plan_blocked"
    fixture.assert_no_apply(before)


def failed_update(fixture: Harness) -> dict[str, Any]:
    """Leave new proof and a real partial update using a supplementary I/O fault."""
    result = fixture.run("""
original_replace=file_update.os.replace
def fail(source,destination):
    if Path(destination)==target/"changed.txt":
        raise PermissionError(13,"fixture denial")
    return original_replace(source,destination)
file_update.os.replace=fail
try:
    result=invoke()
finally:
    file_update.os.replace=original_replace
result["status"]=core_status(target)
emit(result)
""")
    assert result["code"] == "file_operation_failed"
    return result["status"]["in_progress"]


def recovery_cli(fixture: Harness, *options: str) -> tuple[int, dict[str, Any]]:
    """Run a recovery action through the distribution CLI."""
    command = [
        sys.executable,
        "-I",
        "-B",
        str(fixture.manager / "bin/pf.py"),
        "core-update",
        "repair",
        "--core-root",
        str(fixture.target),
        *options,
    ]
    result = subprocess.run(
        command,
        cwd=fixture.root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    label = "repair-" + uuid.uuid4().hex
    (fixture.root / (label + ".json")).write_text(
        json.dumps(
            {
                "argv": command,
                "exit": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return result.returncode, json.loads(result.stdout)


def evidence_snapshot(fixture: Harness) -> dict[str, str]:
    """Hash the current recovery evidence under the selected target."""
    return {
        p.relative_to(fixture.target).as_posix(): sha(p.read_bytes())
        for p in fixture.target.rglob("*")
        if p.is_file()
    }


def test_confirmed_public_repair_preserves_preimages_and_failure(
    fixture: Harness,
) -> None:
    """Preserve preimages and failure evidence after confirmed repair."""
    progress = failed_update(fixture)
    backup = Path(progress["backup_dir"])
    saved = {
        p.relative_to(backup).as_posix(): p.read_bytes()
        for p in backup.rglob("*")
        if p.is_file()
    }
    before = evidence_snapshot(fixture)
    code, result = recovery_cli(fixture)
    assert code == 0 and result["status"] == "safe_to_rollback"
    assert evidence_snapshot(fixture) == before
    code, result = recovery_cli(fixture, "--resume", "--archive", str(fixture.archive))
    assert code == 1 and result["error"]["code"] == "confirm_required"
    assert evidence_snapshot(fixture) == before
    code, result = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 0 and result["status"] == "applied" and result["resumed"]
    assert result["update_id"] == progress["update_id"]
    assert result["failure_history"] == progress["failure_history"]
    assert all((backup / name).read_bytes() == raw for name, raw in saved.items())
    assert any(
        json.loads(p.read_bytes()) == progress
        for p in (backup / "control").glob("resume-*.json")
    )
    for name, raw in {**NEW, **PRIVATE}.items():
        assert (fixture.target / name).read_bytes() == raw
    assert not (fixture.target / "removed.txt").exists()
    assert not (fixture.target / "runtime/core-update/in-progress.json").exists()


@pytest.mark.parametrize(
    "fault",
    [
        "archive",
        "backup",
        "missing_backup",
        "control",
        "missing_proof",
        "old_journal",
        "drift",
        "added_collision",
        "removed_drift",
        "binding",
        "workplace",
        "after_manifest",
        "manifest_bytes",
        "incomplete_backup",
        "proof_link",
    ],
)
def test_recovery_refusals_preserve_all_bytes(fixture: Harness, fault: str) -> None:
    """Keep target and evidence bytes intact through a refused recovery."""
    progress = failed_update(fixture)
    backup = Path(progress["backup_dir"])
    journal = fixture.target / "runtime/core-update/in-progress.json"
    if fault == "archive":
        fixture.archive.write_bytes(b"wrong archive")
    elif fault == "backup":
        (backup / "files/changed.txt").write_bytes(b"corrupt")
    elif fault == "missing_backup":
        (backup / "files/changed.txt").unlink()
    elif fault == "control":
        (backup / "control/plan.json").write_bytes(b"{}")
    elif fault == "missing_proof":
        (backup / "control/recovery-proof.json").unlink()
    elif fault == "old_journal":
        progress.pop("recovery_evidence")
    elif fault == "drift":
        (fixture.target / "changed.txt").write_bytes(b"foreign edit")
    elif fault == "added_collision":
        (fixture.target / "added.txt").write_bytes(b"foreign added path")
    elif fault == "removed_drift":
        (fixture.target / "removed.txt").write_bytes(b"foreign recreated path")
    elif fault == "binding":
        progress["core_root"] = str(fixture.root)
    elif fault == "after_manifest":
        progress["completed_operations"].append(
            {"op": "write_manifest", "path": "processforge-core.manifest.json"}
        )
    elif fault == "manifest_bytes":
        with zipfile.ZipFile(fixture.archive) as bundle:
            (fixture.target / "processforge-core.manifest.json").write_bytes(
                bundle.read("processforge-core.manifest.json")
            )
    elif fault == "incomplete_backup":
        progress["backed_up"].pop("changed.txt")
    elif fault == "proof_link":
        os.link(backup / "control/recovery-proof.json", fixture.root / "proof-alias")
    if fault in {"old_journal", "binding", "after_manifest", "incomplete_backup"}:
        journal.write_text(json.dumps(progress), encoding="utf-8")
    options = ["--resume", "--archive", str(fixture.archive), "--confirm"]
    if fault == "workplace":
        workplace = fixture.root / "different-workplace"
        workplace.mkdir()
        (workplace / "workplace.yaml").write_text("id: wrong", encoding="utf-8")
        options += ["--workplace-root", str(workplace)]
    before = evidence_snapshot(fixture)
    code, result = recovery_cli(fixture, *options)
    assert code == 1 and result["error"]["code"] == "plan_blocked", result
    assert evidence_snapshot(fixture) == before


def test_recovery_accepts_write_before_journal_publication(fixture: Harness) -> None:
    """Resume after a durable payload write precedes journal publication."""
    changed = fixture.target / "changed.txt"
    if os.name == "posix":
        changed.chmod(0o751)
    result = fixture.run("""
original_replace=file_update.os.replace
def interrupt(source,destination):
    result=original_replace(source,destination)
    if Path(destination)==target/"changed.txt":
        raise KeyboardInterrupt()
    return result
file_update.os.replace=interrupt
try:
    invoke()
except KeyboardInterrupt:
    emit({"interrupted": True})
finally:
    file_update.os.replace=original_replace
""")
    assert result["interrupted"]
    journal = fixture.target / "runtime/core-update/in-progress.json"
    progress = json.loads(journal.read_bytes())
    assert {"op": "write", "path": "changed.txt"} in progress["pending_operations"]
    assert changed.read_bytes() == NEW["changed.txt"]
    replaced = changed.stat()
    if os.name == "posix":
        assert stat.S_IMODE(replaced.st_mode) == 0o751
    code, result = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 0 and result["resumed"]
    assert result["update_id"] == progress["update_id"]
    assert not journal.exists()
    assert changed.read_bytes() == NEW["changed.txt"]
    if os.name == "posix":
        resumed = changed.stat()
        assert os.path.samestat(replaced, resumed)
        assert stat.S_IMODE(resumed.st_mode) == 0o751


@pytest.mark.skipif(
    os.name != "posix", reason="requires POSIX staging mode preservation"
)
def test_unreadable_staged_payload_preserves_preimage_and_can_resume(
    fixture: Harness,
) -> None:
    """Preserve preimages and resume after restoring a staged payload."""
    changed = fixture.target / "changed.txt"
    changed.chmod(0o440)
    manifest = fixture.target / "processforge-core.manifest.json"
    original_manifest = manifest.read_bytes()
    result = fixture.run("""
import errno
import stat

# The owned fixture preimage stays readable. Simulate denial on its replacement.
os.umask(0o077)
changed = target / "changed.txt"
preimage = changed.stat()
physical_open = native._PHYSICAL_OPEN

def deny_replacement_read(path, mode, *args, **kwargs):
    if mode == "rb" and path.parent == changed.parent:
        staged = path.match(".changed.txt.*.pf-update-tmp")
        published = path == changed and not os.path.samestat(preimage, path.stat())
        if staged or published:
            assert stat.S_IMODE(path.stat().st_mode) == 0o440
            raise PermissionError(errno.EACCES, "fixture cannot reopen replacement")
    return physical_open(path, mode, *args, **kwargs)

native._PHYSICAL_OPEN = deny_replacement_read
try:
    emit(invoke())
finally:
    native._PHYSICAL_OPEN = physical_open
""")
    assert changed.read_bytes() == OLD["changed.txt"]
    assert manifest.read_bytes() == original_manifest
    assert result["code"] == "file_operation_failed", result
    journal = fixture.target / "runtime/core-update/in-progress.json"
    progress = json.loads(journal.read_bytes())
    assert progress["status"] == "failed"
    assert progress["error"]["errno"] == errno.EACCES
    assert {"op": "write", "path": "changed.txt"} in progress["pending_operations"]

    code, resumed = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 0 and resumed["status"] == "applied" and resumed["resumed"], resumed
    assert resumed["update_id"] == progress["update_id"]
    assert changed.read_bytes() == NEW["changed.txt"]
    with zipfile.ZipFile(fixture.archive) as bundle:
        assert manifest.read_bytes() == bundle.read(manifest.name)
    assert not journal.exists()


def test_recovery_failure_can_be_resumed_without_replacing_backups(
    fixture: Harness,
) -> None:
    """Resume again while preserving the original backups."""
    original = failed_update(fixture)
    result = fixture.run("""
from processforge_core.maintenance.update import resume_file_update
original_replace=file_update.os.replace
def fail(source,destination):
    if Path(destination)==target/"changed.txt":
        raise PermissionError(13,"recovery denial")
    return original_replace(source,destination)
file_update.os.replace=fail
try:
    resume_file_update(target,archive,confirm=True)
except CoreUpdateError as error:
    emit({"code": error.code})
finally:
    file_update.os.replace=original_replace
""")
    assert result["code"] == "file_operation_failed"
    progress = json.loads(
        (fixture.target / "runtime/core-update/in-progress.json").read_bytes()
    )
    assert progress["failure_history"][0] == original["failure_history"][0]
    assert len(progress["failure_history"]) == 2
    code, result = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 0 and len(result["failure_history"]) == 2


def test_actual_preimages_missing_owned_and_private_data_survive(
    fixture: Harness,
) -> None:
    """Preserve private data and record both present and absent preimages."""
    preimages = {
        "same.txt": b"local unchanged release path\n",
        "changed.txt": b"local changed path\n",
        "removed.txt": b"local removed preimage\n",
    }
    for name, raw in preimages.items():
        (fixture.target / name).write_bytes(raw)
    modes = {"changed.txt": 0o751, "same.txt": 0o640}
    if os.name == "posix":
        for name, mode in modes.items():
            (fixture.target / name).chmod(mode)
    (fixture.target / "missing.txt").unlink()
    original_manifest = (
        fixture.target / "processforge-core.manifest.json"
    ).read_bytes()
    result = fixture.run("emit(invoke())")
    assert result["ok"], result
    receipt = result["result"]
    backup = Path(receipt["backup_dir"])
    for name, raw in preimages.items():
        assert (backup / receipt["backed_up"][name]).read_bytes() == raw
    assert receipt["backed_up"]["missing.txt"] is None
    assert (backup / "control/old-manifest.json").read_bytes() == original_manifest
    assert receipt["counts"]["restored"] == 1
    for name, raw in {**NEW, **PRIVATE}.items():
        assert (fixture.target / name).read_bytes() == raw
    if os.name == "posix":
        for name, mode in modes.items():
            assert stat.S_IMODE((fixture.target / name).stat().st_mode) == mode


@pytest.mark.parametrize("stage", ["payload", "manifest", "last_record"])
def test_failed_file_operations_leave_truthful_recovery_journal(
    fixture: Harness, stage: str
) -> None:
    """Record accurate recovery progress when a file operation fails."""
    original_manifest = (
        fixture.target / "processforge-core.manifest.json"
    ).read_bytes()
    (fixture.target / "changed.txt").write_bytes(b"real local preimage\n")
    result = fixture.run(
        """
original_replace=file_update.os.replace
failure={'payload':target/'changed.txt','manifest':target/'processforge-core.manifest.json','last_record':target/'runtime/core-update/last-apply.json'}[STAGE]
def fail(source,destination):
    if Path(destination)==failure:raise PermissionError(13,'controlled owned-fixture denial')
    return original_replace(source,destination)
file_update.os.replace=fail
try:
    result=invoke(force_local_modifications=True)
finally:
    file_update.os.replace=original_replace
result['status']=core_status(target)
result['repair']=repair_status(target)
emit(result)
""".replace("STAGE", repr(stage))
    )
    assert result["code"] == "file_operation_failed"
    progress = result["status"]["in_progress"]
    assert progress["status"] == "failed"
    assert isinstance(progress["pending_operations"], list)
    assert bool(progress["pending_operations"]) is (stage != "last_record")
    assert result["status"]["incomplete_update"] is True
    backup = Path(progress["backup_dir"])
    assert (
        backup / progress["backed_up"]["changed.txt"]
    ).read_bytes() == b"real local preimage\n"
    assert (backup / "control/old-manifest.json").read_bytes() == original_manifest
    assert result["repair"]["status"] == (
        "manual_repair_required" if stage == "last_record" else "safe_to_rollback"
    )
    for relative, raw in PRIVATE.items():
        assert (fixture.target / relative).read_bytes() == raw


@pytest.mark.parametrize("name", ["native-control", "managed-ingress"])
@pytest.mark.parametrize("kind", ["empty_directory", "partial_file"])
def test_historical_enrollment_markers_are_preserved_without_adoption(
    fixture: Harness, name: str, kind: str
) -> None:
    """Keep historical enrollment markers without adopting the target."""
    marker = fixture.target / "runtime" / name
    marker.parent.mkdir(exist_ok=True)
    marker.mkdir() if kind == "empty_directory" else marker.write_bytes(
        b"partial metadata"
    )
    result = fixture.run("emit(invoke())")
    assert result["ok"] and result["result"]["status"] == "applied", result
    assert marker.exists()
    if kind == "partial_file":
        assert marker.read_bytes() == b"partial metadata"


def test_managed_caller_cannot_fall_back_to_unbound_target(fixture: Harness) -> None:
    """Require the managed caller to use its bound update target."""
    before = fixture.snapshot()
    result = fixture.run("""
from dataclasses import replace
guard,epoch=case/'gate',case/'epoch'
guard.write_bytes(b'0');epoch.write_bytes(b'fixture')
native._ENTRY=replace(entry,control=native.NativeControl(guard,epoch,'fixture'))
emit(invoke(force_local_modifications=True))
""")
    assert result["code"] == "plan_blocked"
    fixture.assert_no_apply(before)


def test_archive_path_replacement_cannot_change_frozen_input(
    fixture: Harness, sealed: Any
) -> None:
    """Apply the verified bytes after the original archive path changes."""
    expected_hash = sha(fixture.archive.read_bytes())
    (fixture.root / "replacement.zip").write_bytes(
        archive_bytes(
            sealed["incoming"]({"changed.txt": b"wrong replacement archive\n"})
        )
    )
    result = fixture.run("""
planner=file_update._build_plan
def replace_original_path(*args,**kwargs):
    archive.write_bytes((case/'replacement.zip').read_bytes())
    return planner(*args,**kwargs)
file_update._build_plan=replace_original_path
emit(invoke())
""")
    assert result["ok"]
    assert result["result"]["archive_sha256"] == expected_hash
    assert sha(fixture.archive.read_bytes()) != expected_hash
    assert (fixture.target / "changed.txt").read_bytes() == NEW["changed.txt"]


def test_staged_manifest_must_match_the_captured_archive(
    fixture: Harness, sealed: Any
) -> None:
    """Reject a staged manifest that differs from the verified archive."""
    before = fixture.snapshot()
    replacement = sealed["incoming"]({"changed.txt": b"different release\n"})
    (fixture.root / "alternate.zip").write_bytes(archive_bytes(replacement))
    result = fixture.run("""
        planner = file_update._build_plan
        def replace_staging(root, staged, **options):
            staged.write_bytes((case / "alternate.zip").read_bytes())
            return planner(root, staged, **options)
        file_update._build_plan = replace_staging
        emit(invoke())
    """)
    assert result["code"] == "plan_blocked", result
    fixture.assert_no_apply(before)


@pytest.mark.parametrize(
    "fault", ["not_zip", "tampered_payload", "duplicate_member", "unsealed"]
)
def test_invalid_archive_preserves_target(fixture: Harness, fault: str) -> None:
    """Preserve the target if archive validation fails."""
    if fault == "not_zip":
        fixture.archive.write_bytes(b"not a ZIP")
    elif fault == "unsealed":
        with zipfile.ZipFile(fixture.archive, "w") as bundle:
            bundle.writestr("changed.txt", b"new\n")
            bundle.writestr(
                "processforge-core.manifest.json",
                old_manifest({"changed.txt": b"new\n"}),
            )
    else:
        with zipfile.ZipFile(fixture.archive) as bundle:
            entries = {name: bundle.read(name) for name in bundle.namelist()}
        with zipfile.ZipFile(fixture.archive, "w") as bundle:
            for name, raw in entries.items():
                bundle.writestr(
                    name,
                    b"tampered\n"
                    if fault == "tampered_payload" and name == "changed.txt"
                    else raw,
                )
            if fault == "duplicate_member":
                with pytest.warns(UserWarning, match="Duplicate name"):
                    bundle.writestr("changed.txt", entries["changed.txt"])
    before = fixture.snapshot()
    result = fixture.run("emit(invoke())")
    assert not result["ok"]
    fixture.assert_no_apply(before)


@pytest.mark.parametrize(
    ("which", "relative"),
    [
        (which, relative)
        for which in ("old", "new")
        for relative in (
            "processes/user/private.yaml",
            "processes/custom/private.yaml",
            ".pf/runs/private.yaml",
            "runtime/private.txt",
            "Processes/USER/private.yaml",
        )
    ]
    + [
        ("new", relative)
        for relative in (".pf/AGENTS.md", ".pf/hooks.yaml", ".pf/process-forge.yaml")
    ],
)
def test_manifest_cannot_claim_private_or_runtime_paths(
    fixture: Harness, sealed: Any, relative: str, which: str
) -> None:
    """Reject manifest claims on private and Runtime paths."""
    if which == "old":
        put(fixture.target, relative, b"protected\n")
        (fixture.target / "processforge-core.manifest.json").write_bytes(
            old_manifest({**OLD, relative: b"protected\n"})
        )
    else:
        fixture.archive.write_bytes(
            archive_bytes(
                sealed["incoming"]({relative: b"untrusted private payload\n"})
            )
        )
    before = fixture.snapshot()
    result = fixture.run("emit(invoke())")
    assert result.get("code") == "plan_blocked", result
    fixture.assert_no_apply(before)


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("version", ["1.2.0", "2.7.9"])
def test_old_owned_entry_templates_are_backed_up_and_removed(
    fixture: Harness, missing: bool, version: str
) -> None:
    """Back up and remove obsolete templates owned by the older release."""
    released = {
        ".pf/AGENTS.md": b"public startup template\n",
        ".pf/hooks.yaml": b"schema_version: 1\n",
        ".pf/process-forge.yaml": b"schema_version: 1\n",
    }
    preimages = {**released, ".pf/AGENTS.md": b"locally edited startup template\n"}
    for relative, raw in preimages.items():
        put(fixture.target, relative, raw)
    if missing:
        (fixture.target / ".pf/hooks.yaml").unlink()
    original = old_manifest({**OLD, **released}, version=version)
    (fixture.target / "processforge-core.manifest.json").write_bytes(original)
    result = fixture.run("emit(invoke(force_local_modifications=True))")
    assert result["ok"], result
    receipt = result["result"]
    backup = Path(receipt["backup_dir"])
    assert (backup / "control/old-manifest.json").read_bytes() == original
    for relative, raw in preimages.items():
        assert not (fixture.target / relative).exists()
        if missing and relative == ".pf/hooks.yaml":
            assert receipt["backed_up"][relative] is None
        else:
            assert (backup / receipt["backed_up"][relative]).read_bytes() == raw
    for relative, raw in PRIVATE.items():
        assert (fixture.target / relative).read_bytes() == raw


@pytest.mark.parametrize(
    "relative", [".pf/process-forge.yaml", ".PF/PROCESS-FORGE.YAML"]
)
def test_apply_refuses_legacy_project_manifest_removal_without_workplace(
    fixture: Harness, relative: str
) -> None:
    """Require a Workplace before removing a legacy project manifest."""
    canonical = ".pf/process-forge.yaml"
    manifest = b"schema_version: 1\nproject:\n  id: enrolled-project\n"
    put(fixture.target, canonical, manifest)
    put(fixture.target, relative, manifest)
    local = b"workplace:\n  manifest: ../workplace/workplace.yaml\n"
    put(fixture.target, ".pf/process-forge.local.yaml", local)
    put(
        fixture.root,
        "workplace/workplace.yaml",
        b"schema_version: 1\nworkplace:\n  id: fixture-workplace\n",
    )
    put(
        fixture.target,
        "processforge-core.manifest.json",
        old_manifest({**OLD, relative: manifest}, version="1.2.0"),
    )
    before = fixture.snapshot()
    result = fixture.run("emit(invoke(force_local_modifications=True))")
    assert result.get("code") == "plan_blocked", result
    assert canonical in result["message"]
    assert (fixture.target / canonical).read_bytes() == manifest
    assert (fixture.target / relative).read_bytes() == manifest
    assert (fixture.target / ".pf/process-forge.local.yaml").read_bytes() == local
    fixture.assert_no_apply(before)


def test_resume_refuses_legacy_project_manifest_removal_and_preserves_proof(
    fixture: Harness,
) -> None:
    """Preserve recovery proof when resume cannot remove the old manifest."""
    relative = ".pf/process-forge.yaml"
    manifest = b"schema_version: 1\nproject:\n  id: enrolled-project\n"
    put(fixture.target, relative, manifest)
    put(
        fixture.target,
        "processforge-core.manifest.json",
        old_manifest({**OLD, relative: manifest}, version="1.2.0"),
    )
    # Model the predecessor's missing guard and interrupt its first planned
    # deletion after the real backup, plan and journal have been published.
    interrupted = fixture.run("""
file_update._require_disjoint_legacy_project_manifest = lambda *args: None
original_unlink = Path.unlink
def interrupt(path, *args, **kwargs):
    if path == target / '.pf/process-forge.yaml':
        raise PermissionError(13, 'fixture interruption before unlink')
    return original_unlink(path, *args, **kwargs)
Path.unlink = interrupt
emit(invoke())
""")
    assert interrupted.get("code") == "file_operation_failed", interrupted
    control = fixture.target / "runtime/core-update"
    progress = json.loads((control / "in-progress.json").read_bytes())
    backup = Path(progress["backup_dir"])
    plan = json.loads((backup / "control/plan.json").read_bytes())
    assert relative in plan["removed"]
    assert progress["pending_operations"][0] == {"op": "delete", "path": relative}
    assert (backup / progress["backed_up"][relative]).read_bytes() == manifest
    before = evidence_snapshot(fixture)
    code, result = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 1 and result["error"]["code"] == "plan_blocked", result
    assert ".pf/process-forge.yaml" in result["error"]["message"]
    assert evidence_snapshot(fixture) == before


def test_legacy_template_disjointness_is_rechecked_at_removal(
    fixture: Harness,
) -> None:
    """Recheck project binding before removing a legacy template."""
    earlier = ".pf/AGENTS.md"
    relative = ".pf/process-forge.yaml"
    released = {earlier: b"public startup template\n", relative: b"schema_version: 1\n"}
    for name, raw in released.items():
        put(fixture.target, name, raw)
    put(
        fixture.target,
        "processforge-core.manifest.json",
        old_manifest({**OLD, **released}, version="1.2.0"),
    )
    result = fixture.run("""
original_unlink = Path.unlink
def introduce_enrollment(path, *args, **kwargs):
    if path == target / '.pf/AGENTS.md':
        local = target / '.pf/process-forge.local.yaml'
        local.write_bytes(b'workplace:\\n  manifest: ../workplace/workplace.yaml\\n')
    return original_unlink(path, *args, **kwargs)
Path.unlink = introduce_enrollment
emit(invoke())
""")
    assert result.get("code") == "plan_blocked", result
    assert ".pf/process-forge.yaml" in result["message"]
    assert (fixture.target / relative).read_bytes() == released[relative]
    control = fixture.target / "runtime/core-update"
    progress = json.loads((control / "in-progress.json").read_bytes())
    backup = Path(progress["backup_dir"])
    assert progress["pending_operations"][0] == {"op": "delete", "path": relative}
    assert (backup / progress["backed_up"][relative]).read_bytes() == released[relative]
    assert (backup / "control/recovery-proof.json").is_file()


def prepare_legacy_project_template(fixture: Harness) -> str:
    """Install the old template bytes and register their ownership."""
    relative = ".pf/process-forge.yaml"
    raw = b"schema_version: 1\n"
    put(fixture.target, relative, raw)
    put(
        fixture.target,
        "processforge-core.manifest.json",
        old_manifest({**OLD, relative: raw}, version="1.2.0"),
    )
    return relative


RELEASED_TEMPLATE = (
    b"schema_version: 1\nprocess_forge: {mode: file_only}\n"
    b"project: {id: process-forge}\n"
)


def prepare_release_project_template(
    fixture: Harness, *, owned: bytes = RELEASED_TEMPLATE
) -> tuple[str, str]:
    """Prepare the released project template and its ownership fixture."""
    path = ".pf/process-forge.yaml"
    put(fixture.target, path, RELEASED_TEMPLATE)
    put(
        fixture.target,
        "processforge-core.manifest.json",
        old_manifest({**OLD, path: owned}, version="1.2.0"),
    )
    # The public upgrade workflow runs the production pin against release bytes.
    # This fixture can vary project state while using a small pinned file.
    pin = {"size": len(RELEASED_TEMPLATE), "sha256": sha(RELEASED_TEMPLATE)}
    return path, f"file_update._RELEASED_CORE_TEMPLATE_PIN = {pin!r}\n"


def test_removes_pinned_core_template_and_preserves_loose_history(
    fixture: Harness,
) -> None:
    """Remove the owned release template while preserving loose history."""
    relative, configure = prepare_release_project_template(fixture)
    result = fixture.run(configure + "emit(invoke())")
    assert result["ok"], result
    receipt = result["result"]
    assert not (fixture.target / relative).exists()
    assert (
        Path(receipt["backup_dir"]) / receipt["backed_up"][relative]
    ).read_bytes() == RELEASED_TEMPLATE
    for name, raw in PRIVATE.items():
        assert (fixture.target / name).read_bytes() == raw


@pytest.mark.parametrize(
    "marker",
    (
        "process-forge.local.yaml",
        "maintenance/project-initialization.json",
        "data/storage-identities.json",
        "contexts/project-context.snapshot.yaml",
        "assignments/work.yaml",
        "contexts/assignment-capsules/work.capsule.yaml",
        "runs/work/run.yaml",
        "runtime/events/events.ndjson",
        "runtime/events/events.sqlite3",
        "runtime/events/events.sqlite3-wal",
        "runtime/events/events.sqlite3-shm",
        "runtime/events/events.sqlite3-journal",
    ),
)
def test_pinned_release_template_cannot_remove_project_binding(
    fixture: Harness, marker: str
) -> None:
    """Preserve the live project binding during release template cleanup."""
    relative, configure = prepare_release_project_template(fixture)
    put(fixture.target, f".pf/{marker}", b"")
    before = fixture.snapshot()

    result = fixture.run(configure + "emit(invoke(force_local_modifications=True))")

    assert result.get("code") == "plan_blocked", result
    assert (fixture.target / relative).read_bytes() == RELEASED_TEMPLATE
    assert (fixture.target / ".pf" / marker).read_bytes() == b""
    fixture.assert_no_apply(before)


@pytest.mark.parametrize(
    ("owned", "live"),
    (
        (RELEASED_TEMPLATE + b"# different owner row\n", RELEASED_TEMPLATE),
        (RELEASED_TEMPLATE, RELEASED_TEMPLATE.replace(b"\n", b"\r\n")),
    ),
)
def test_release_template_requires_exact_owned_and_live_bytes(
    fixture: Harness, owned: bytes, live: bytes
) -> None:
    """Require live and recorded bytes to match the release template."""
    relative, configure = prepare_release_project_template(fixture, owned=owned)
    put(fixture.target, relative, live)
    before = fixture.snapshot()

    result = fixture.run(configure + "emit(invoke(force_local_modifications=True))")

    assert result.get("code") == "plan_blocked", result
    assert (fixture.target / relative).read_bytes() == live
    fixture.assert_no_apply(before)


def test_resume_rechecks_saved_release_classification_when_live_path_is_absent(
    fixture: Harness,
) -> None:
    """Recheck saved release ownership even if the live path is absent."""
    relative, configure = prepare_release_project_template(fixture)
    result = fixture.run(
        configure
        + """
from contextlib import contextmanager
from processforge_core.maintenance import project_event_owner as owner
from processforge_core.maintenance.update import resume_file_update

legacy=target/RELATIVE
original_unlink=Path.unlink
def interrupt(path,*args,**kwargs):
    if path==legacy:
        raise PermissionError(13,'fixture interruption before guarded unlink')
    return original_unlink(path,*args,**kwargs)
Path.unlink=interrupt
try:
    assert invoke()['code']=='file_operation_failed'
finally:
    Path.unlink=original_unlink

journal=target/'runtime/core-update/in-progress.json'
prior=json.loads(journal.read_bytes())
backup=Path(prior['backup_dir'])
proof_path=backup/'control/recovery-proof.json'
proof=proof_path.read_bytes()
saved=backup/prior['backed_up'][RELATIVE]
preimage=saved.read_bytes()
legacy.unlink()
receipt=target/'.pf/maintenance/project-initialization.json'
real_guard=owner.project_event_binding_writer_guard

@contextmanager
def guard(root):
    with real_guard(root):
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b'pending project receipt')
        yield

owner.project_event_binding_writer_guard=guard
try:
    resume_file_update(target,archive,confirm=True)
except CoreUpdateError as error:
    assert error.code=='plan_blocked', error.code
else:
    raise AssertionError('resume ignored ownership after preflight')
assert not legacy.exists()
assert proof_path.read_bytes()==proof and saved.read_bytes()==preimage
after=json.loads(journal.read_bytes())
assert after['update_id']==prior['update_id']
assert after['pending_operations']==prior['pending_operations']
assert after['failure_history'][:-1]==prior['failure_history']
emit({'blocked':True})
""".replace("RELATIVE", repr(relative)),
    )
    assert result == {"blocked": True}


def test_absent_legacy_project_template_needs_no_unlink(fixture: Harness) -> None:
    """Treat an absent legacy project template as already removed."""
    relative = prepare_legacy_project_template(fixture)
    (fixture.target / relative).unlink()
    result = fixture.run(
        """
original_unlink=Path.unlink
def unlink(path,*args,**kwargs):
    assert path!=target/RELATIVE,'attempted unlink of absent manifest'
    return original_unlink(path,*args,**kwargs)
Path.unlink=unlink
emit(invoke())
""".replace("RELATIVE", repr(relative))
    )
    assert result["ok"], result
    assert result["result"]["backed_up"][relative] is None


def test_apply_refuses_saved_binding_when_live_manifest_disappears(
    fixture: Harness,
) -> None:
    """Refuse an update if its live bound manifest disappears."""
    relative = prepare_legacy_project_template(fixture)
    manifest = b"schema_version: 1\nproject:\n  id: enrolled-project\n"
    result = fixture.run(
        """
legacy=target/RELATIVE
journal=target/'runtime/core-update/in-progress.json'
original_replace=file_update.os.replace
def capture_binding(source,destination):
    original_replace(source,destination)
    dest=Path(destination)
    if dest==journal and not json.loads(dest.read_bytes())['completed_operations']:
        legacy.write_bytes(BINDING)
    if dest.name==legacy.name and dest.parent.name=='.pf':
        assert dest.read_bytes()==BINDING
        legacy.unlink()
file_update.os.replace=capture_binding
emit(invoke(force_local_modifications=True))
""".replace("RELATIVE", repr(relative)).replace("BINDING", repr(manifest))
    )
    assert result["code"] == "plan_blocked", result
    assert relative in result["message"]
    assert not (fixture.target / relative).exists()
    assert (fixture.target / "removed.txt").read_bytes() == OLD["removed.txt"]
    journal = fixture.target / "runtime/core-update/in-progress.json"
    progress = json.loads(journal.read_bytes())
    assert progress["error"]["code"] == "plan_blocked"
    assert progress["pending_operations"][0] == {"op": "delete", "path": relative}
    backup = Path(progress["backup_dir"])
    assert (backup / progress["backed_up"][relative]).read_bytes() == manifest
    assert (
        relative in json.loads((backup / "control/plan.json").read_bytes())["removed"]
    )
    proof_raw = (backup / "control/recovery-proof.json").read_bytes()
    assert progress["recovery_evidence"]["sha256"] == sha(proof_raw)
    assert json.loads(proof_raw)["initial"][relative]["sha256"] == sha(manifest)
    before = evidence_snapshot(fixture)
    code, assessment = recovery_cli(fixture)
    assert code == 0 and assessment["status"] == "safe_to_rollback"
    assert evidence_snapshot(fixture) == before
    code, refusal = recovery_cli(
        fixture, "--resume", "--archive", str(fixture.archive), "--confirm"
    )
    assert code == 1 and refusal["error"]["code"] == "plan_blocked", refusal
    assert relative in refusal["error"]["message"]
    assert evidence_snapshot(fixture) == before


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("writer_first", [False, True])
def test_binding_writer_and_legacy_unlink_are_serialized(
    fixture: Harness, resume: bool, writer_first: bool
) -> None:
    """Serialize legacy template removal with project binding writes."""
    relative = prepare_legacy_project_template(fixture)
    result = fixture.run(
        """
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, current_thread
from processforge import write_file
from processforge_core.maintenance import project_event_owner as owner
from processforge_core.maintenance.update import resume_file_update

legacy=target/RELATIVE
enrollment=legacy.with_name('process-forge.local.yaml')
stub=legacy.read_bytes()
manifest='schema_version: 1\\nproject:\\n  id: new-owner\\n'
local='workplace:\\n  manifest: ../workplace/workplace.yaml\\n'
original_unlink=Path.unlink
if RESUME:
    def interrupt(path,*args,**kwargs):
        if path==legacy:
            raise PermissionError(13,'stop before guarded unlink')
        return original_unlink(path,*args,**kwargs)
    Path.unlink=interrupt
    try:
        assert invoke()['code']=='file_operation_failed'
    finally:
        Path.unlink=original_unlink

updater=current_thread()
writer_start,writer_locked,contention=Event(),Event(),Event()
sequence=[]
original_lock=owner.registry_file_lock
original_guard=owner.project_event_binding_writer_guard

def observed_lock(path):
    assert path==owner.project_event_binding_path(target)
    return original_lock(path,on_contention=contention.set)

@contextmanager
def observed_guard(root):
    if current_thread() is updater and WRITER_FIRST:
        writer_start.set()
        assert writer_locked.wait(10)
    with original_guard(root):
        yield

def publish():
    assert writer_start.wait(10)
    # Use the binding writer guard and the onboarding file writer on the
    # physical target, with a different spelling of the caller's root.
    with owner.project_event_binding_writer_guard(target/'..'/target.name):
        if WRITER_FIRST:
            writer_locked.set()
            assert contention.wait(10)
            assert legacy.read_bytes()==stub
        else:
            assert not legacy.exists()
        write_file(legacy,manifest,force=True)
        write_file(enrollment,local,force=True)
        sequence.append('writer_published')

def unlink_at_boundary(path,*args,**kwargs):
    if path!=legacy:
        return original_unlink(path,*args,**kwargs)
    assert not WRITER_FIRST,'updater tried to unlink the winning binding'
    writer_start.set()
    assert contention.wait(10)
    assert legacy.read_bytes()==stub and not enrollment.exists()
    original_unlink(path,*args,**kwargs)
    assert not legacy.exists()
    sequence.append('template_unlinked')

owner.registry_file_lock=observed_lock
owner.project_event_binding_writer_guard=observed_guard
Path.unlink=unlink_at_boundary
try:
    with ThreadPoolExecutor(max_workers=1) as pool:
        publication=pool.submit(publish)
        try:
            if RESUME:
                try:
                    result={'ok':True,'result':resume_file_update(target,archive,confirm=True)}
                except CoreUpdateError as error:
                    result={'ok':False,'code':error.code,'message':error.message}
            else:
                result=invoke()
        finally:
            publication.result(timeout=12)
finally:
    Path.unlink=original_unlink
assert legacy.read_text(encoding='utf-8')==manifest
assert enrollment.read_text(encoding='utf-8')==local
emit({'update':result,'sequence':sequence})
""".replace("RELATIVE", repr(relative))
        .replace("WRITER_FIRST", repr(writer_first))
        .replace("RESUME", repr(resume)),
        timeout=55,
    )
    if writer_first:
        assert result["update"]["code"] == "plan_blocked", result
        assert result["sequence"] == ["writer_published"]
        journal = fixture.target / "runtime/core-update/in-progress.json"
        progress = json.loads(journal.read_bytes())
        assert progress["pending_operations"][0] == {"op": "delete", "path": relative}
        assert progress["error"]["code"] == "plan_blocked"
    else:
        assert result["update"]["result"]["status"] == "applied", result
        assert result["sequence"] == ["template_unlinked", "writer_published"]


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("manifest", "plan_blocked"),
        ("enrollment", "plan_blocked"),
        ("guard", "plan_blocked"),
        ("backup", "file_operation_failed"),
        ("unlink", "file_operation_failed"),
    ],
)
def test_legacy_binding_inspection_and_file_io_report_distinct_failures(
    fixture: Harness, fault: str, code: str
) -> None:
    """Report binding inspection and filesystem failures distinctly."""
    relative = prepare_legacy_project_template(fixture)
    result = fixture.run(
        """
from processforge_core.maintenance import project_event_owner as owner
legacy=target/RELATIVE
original_guard=owner.project_event_binding_writer_guard
original_read=native._read_regular
original_lstat=Path.lstat
original_unlink=Path.unlink
original_replace=file_update.os.replace
at_boundary=False
def guard(root):
    global at_boundary
    at_boundary=True
    if FAULT=='guard':
        raise PermissionError(13,'injected guard denial')
    return original_guard(root)
def read(root,relative,limit):
    if at_boundary and FAULT=='manifest' and relative==RELATIVE:
        raise PermissionError(13,'injected manifest read denial')
    return original_read(root,relative,limit)
def lstat(path,*args,**kwargs):
    if at_boundary and FAULT=='enrollment' and path==legacy.with_name('process-forge.local.yaml'):
        raise PermissionError(13,'injected enrollment inspection denial')
    return original_lstat(path,*args,**kwargs)
def unlink(path,*args,**kwargs):
    if FAULT=='unlink' and path==legacy:
        raise PermissionError(13,'injected unlink denial')
    return original_unlink(path,*args,**kwargs)
def replace(source,destination):
    dest=Path(destination)
    if FAULT=='backup' and dest.name==legacy.name and dest.parent.name=='.pf':
        raise PermissionError(13,'injected backup denial')
    return original_replace(source,destination)
owner.project_event_binding_writer_guard=guard
native._read_regular=read
Path.lstat=lstat
Path.unlink=unlink
file_update.os.replace=replace
emit(invoke())
""".replace("RELATIVE", repr(relative)).replace("FAULT", repr(fault))
    )
    assert result["code"] == code, result
    if code == "plan_blocked":
        assert relative in result["message"]
    assert (fixture.target / relative).read_bytes() == b"schema_version: 1\n"
    progress = json.loads(
        (fixture.target / "runtime/core-update/in-progress.json").read_bytes()
    )
    assert progress["error"]["code"] == code
    if code == "file_operation_failed":
        assert progress["error"]["errno"] == 13


@pytest.mark.parametrize(
    "relative", [".pf/contexts/private.yaml", ".pf/configuration.yaml"]
)
def test_public120_manifest_cannot_claim_other_private_state(
    fixture: Harness, relative: str
) -> None:
    """Reject unrelated private state in a public 1.2.0 manifest."""
    put(fixture.target, relative, b"private state\n")
    (fixture.target / "processforge-core.manifest.json").write_bytes(
        old_manifest({**OLD, relative: b"private state\n"}, version="1.2.0")
    )
    before = fixture.snapshot()
    result = fixture.run("emit(invoke())")
    assert result.get("code") == "plan_blocked", result
    fixture.assert_no_apply(before)
    assert (fixture.target / relative).read_bytes() == b"private state\n"


def directory_link(path: Path, target: Path) -> None:
    """Exercise the native directory alias on this OS without crossing hosts."""
    if sys.platform == "win32":
        created = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        assert path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    else:
        path.symlink_to(target, target_is_directory=True)
        assert path.is_symlink()


@pytest.mark.parametrize(
    "kind", ["unowned_file", "unowned_directory", "hardlink", "directory_link"]
)
def test_collisions_and_link_boundaries_preserve_foreign_objects(
    fixture: Harness, kind: str
) -> None:
    """Keep foreign files and links intact when an update collides."""
    if kind == "unowned_file":
        put(fixture.target, "added.txt", b"foreign collision\n")
    elif kind == "unowned_directory":
        put(fixture.target, "added.txt/foreign", b"foreign nested collision\n")
    elif kind == "hardlink":
        os.link(fixture.target / "changed.txt", fixture.root / "external-hardlink")
    else:
        original = fixture.target / "old"
        original.rename(fixture.root / "saved-original")
        external = fixture.root / "external-junction-target"
        put(external, "sub/file.txt", b"foreign junction bytes\n")
        directory_link(original, external)
    before = fixture.snapshot()
    result = fixture.run("emit(invoke())")
    assert not result["ok"]
    fixture.assert_no_apply(before)
    if kind == "hardlink":
        assert (fixture.root / "external-hardlink").read_bytes() == OLD["changed.txt"]
    if kind == "directory_link":
        assert (
            fixture.root / "external-junction-target/sub/file.txt"
        ).read_bytes() == b"foreign junction bytes\n"


def prepare_workplace(fixture: Harness) -> None:
    """Prepare the Workplace manifest for the update fixture."""
    manifest = {
        "schema_version": 1,
        "workplace": {
            "id": "fixture",
            "name": "File update fixture",
            "type": "agent_environment",
            "os": sys.platform,
        },
        "paths": {},
        "policies": {},
    }
    put(fixture.root / "workplace", "workplace.yaml", json.dumps(manifest).encode())


@pytest.mark.parametrize("owner_record", ["state", "matching_lock", "lock_only"])
def test_known_workplace_live_pid_blocks_without_endpoint_contact(
    fixture: Harness, owner_record: str
) -> None:
    """Block a live Workplace PID without contacting its endpoint."""
    prepare_workplace(fixture)
    before = fixture.snapshot()
    result = fixture.run(
        """
workplace=case/'workplace'
import pf_runtime.service as service
from processforge_core.maintenance.update import build_plan
assert not build_plan(target,archive,workplace_root=workplace)['blockers']
state=service.service_path(workplace)
state.parent.mkdir(parents=True)
record={'pid':os.getpid(),'status':'stopped','instance_id':'fixture','endpoint':'http://127.0.0.1:1'}
state.write_text(json.dumps(record))
if OWNER_RECORD!='state':service.lock_path(workplace).write_text(json.dumps(record))
if OWNER_RECORD=='lock_only':state.unlink()
def forbidden(*args,**kwargs):raise AssertionError('endpoint contact during offline refusal')
service.http_json=forbidden
emit(invoke(workplace_root=workplace))
""".replace("OWNER_RECORD", repr(owner_record))
    )
    assert result["code"] == "plan_blocked"
    assert "stop" in result["message"].lower()
    fixture.assert_no_apply(before)


def test_confirmed_runtime_exit_is_not_reinterpreted_after_pid_reuse(
    fixture: Harness,
) -> None:
    """Preserve proof of Runtime exit when the numeric PID is reused."""
    prepare_workplace(fixture)
    result = fixture.run("""
import pf_runtime.service as service
from processforge_core.runtime.observation_inputs import WorkerObservationInputService
workplace=case/'workplace'
state=service.service_path(workplace)
state.parent.mkdir(parents=True)
state.write_text(json.dumps({'pid':12345,'status':'stopped','instance_id':'old'}))
observations=[]
original=WorkerObservationInputService.process_pid_running
def reused(self,pid):
    observations.append(pid)
    return len(observations)>1
WorkerObservationInputService.process_pid_running=reused
try:
    result=invoke(workplace_root=workplace)
finally:
    WorkerObservationInputService.process_pid_running=original
assert observations
emit(result)
""")
    assert result["ok"] and result["result"]["status"] == "applied", result
    for relative, raw in {**NEW, **PRIVATE}.items():
        assert (fixture.target / relative).read_bytes() == raw


def test_runtime_record_change_stops_update_and_retains_reason(
    fixture: Harness,
) -> None:
    """Stop the update and retain the reason if its Runtime record changes."""
    prepare_workplace(fixture)
    result = fixture.run("""
import pf_runtime.service as service
workplace=case/'workplace'
state=service.service_path(workplace)
state.parent.mkdir(parents=True)
state.write_text(json.dumps({'status':'stopped','instance_id':'old'}))
original=file_update.os.replace
def changed(source,destination):
    original(source,destination)
    if Path(destination)==target/'added.txt':
        state.write_text(json.dumps({'pid':os.getpid(),'status':'running','instance_id':'new'}))
file_update.os.replace=changed
try:
    result=invoke(workplace_root=workplace)
finally:
    file_update.os.replace=original
emit(result)
""")
    assert result["code"] == "plan_blocked"
    assert "stop the Workplace App Server" in result["message"]
    progress = json.loads(
        (fixture.target / "runtime/core-update/in-progress.json").read_bytes()
    )
    assert progress["error"]["message"] == result["message"]
    assert progress["failure_history"][-1]["message"] == result["message"]
    assert (fixture.target / "changed.txt").read_bytes() == OLD["changed.txt"]
    assert (fixture.target / "processforge-core.manifest.json").read_bytes() == (
        old_manifest(OLD)
    )


def test_runtime_singleton_mutex_is_held_during_update_and_released(
    fixture: Harness,
) -> None:
    """Hold the Runtime singleton mutex while applying the update."""
    prepare_workplace(fixture)
    result = fixture.run(
        """
import subprocess
import pf_runtime.service as service
workplace=case/'workplace'
contender=case/'runtime-contender.py'
contender.write_text(PREAMBLE_TEXT+'''
from processforge_core.runtime.execution_admission import registry_file_lock
import pf_runtime.service as service
try:
    with registry_file_lock(service.lock_path(case/'workplace'),timeout_seconds=0.2,stale_after_seconds=0):
        acquired=True
except SystemExit as error:
    assert 'registry is locked by another writer' in str(error),error
    acquired=False
print(json.dumps({'acquired':acquired}))
''')
command=[sys.executable,'-I','-B',str(contender),str(manager),str(case),str(target),str(archive)]
def contend():
    result=subprocess.run(command,cwd=case,capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stdout+result.stderr
    return json.loads(result.stdout)['acquired']
planner=file_update._build_plan
def planning(*args,**kwargs):
    assert not contend(),'Runtime could acquire singleton during update'
    return planner(*args,**kwargs)
file_update._build_plan=planning
result=invoke(workplace_root=workplace)
assert result['ok'],result
assert contend(),'Runtime singleton was not released after update'
emit(result)
""".replace("PREAMBLE_TEXT", repr(PREAMBLE))
    )
    assert result["ok"]


@pytest.mark.parametrize(
    "linked", ["directory", "runtime.lock", ".runtime.lock.lock.guard"]
)
def test_update_does_not_lock_a_foreign_runtime_path(
    fixture: Harness, linked: str
) -> None:
    """Preserve an unrelated Runtime lock path during the update."""
    prepare_workplace(fixture)
    workplace = fixture.root / "workplace"
    foreign = fixture.root / "foreign-runtime"
    put(foreign, "keep", b"foreign bytes")
    runtime = workplace / "runtime/pf-runtime"
    runtime.parent.mkdir(parents=True, exist_ok=True)
    if linked == "directory":
        directory_link(runtime, foreign)
    else:
        runtime.mkdir()
        os.link(foreign / "keep", runtime / linked)
    before = fixture.snapshot()
    result = fixture.run("emit(invoke(workplace_root=case/'workplace'))")
    assert result["code"] == "plan_blocked"
    fixture.assert_no_apply(before)
    assert list(foreign.iterdir()) == [foreign / "keep"]
    assert (foreign / "keep").read_bytes() == b"foreign bytes"


@pytest.mark.skipif(os.name != "nt", reason="Windows tasklist observation seam")
@pytest.mark.parametrize(
    "observation", ["present", "nonzero", "launch_denied", "launch_missing", "timeout"]
)
@pytest.mark.parametrize("owner_record", ["state", "matching_lock", "lock_only"])
def test_uncertain_or_active_windows_pid_refuses_before_apply(
    fixture: Harness, observation: str, owner_record: str
) -> None:
    """Refuse a Windows update when the Runtime PID is active or uncertain."""
    prepare_workplace(fixture)
    before = fixture.snapshot()
    result = fixture.run(
        """
import subprocess
from pathlib import Path
import pf_runtime.service as service
from processforge_core.runtime import observation_inputs
workplace=case/'workplace'
from processforge_core.maintenance.update import build_plan
assert not build_plan(target,archive,workplace_root=workplace)['blockers']
state=service.service_path(workplace)
state.parent.mkdir(parents=True)
record={'pid':os.getpid(),'status':'stopped','instance_id':'fixture','endpoint':'http://127.0.0.1:1'}
state.write_text(json.dumps(record))
if OWNER_RECORD!='state':service.lock_path(workplace).write_text(json.dumps(record))
if OWNER_RECORD=='lock_only':state.unlink()
original=observation_inputs.subprocess.run
calls=[]
def observe(command,**kwargs):
    if Path(command[0]).name.casefold() not in ('tasklist','tasklist.exe'):return original(command,**kwargs)
    assert Path(command[0])==observation_inputs.windows_system_directory()/'tasklist.exe'
    assert kwargs['timeout']==5
    calls.append(command)
    if OBSERVATION=='launch_denied':raise PermissionError(13,'controlled observation denial')
    if OBSERVATION=='launch_missing':raise FileNotFoundError(2,'controlled missing tasklist')
    if OBSERVATION=='timeout':raise subprocess.TimeoutExpired(command,kwargs['timeout'])
    if OBSERVATION=='nonzero':return subprocess.CompletedProcess(command,1,b'',b'ERROR: Access denied')
    return subprocess.CompletedProcess(command,0,('"python.exe","%s","Console","1","100 K"\\n'%os.getpid()).encode())
def forbidden(*args,**kwargs):raise AssertionError('endpoint contact during offline refusal')
service.http_json=forbidden
observation_inputs.subprocess.run=observe
try:
    result=invoke(workplace_root=workplace)
finally:
    observation_inputs.subprocess.run=original
assert calls
emit(result)
""".replace("OBSERVATION", repr(observation)).replace(
            "OWNER_RECORD", repr(owner_record)
        )
    )
    assert result["code"] == "plan_blocked"
    assert "stop" in result["message"].lower()
    fixture.assert_no_apply(before)


@pytest.mark.parametrize("known_absent_pid", [False, True])
def test_offline_workplace_with_valid_manifest_can_apply(
    fixture: Harness, known_absent_pid: bool
) -> None:
    """Apply a file update to an offline Workplace with a valid manifest."""
    prepare_workplace(fixture)
    result = fixture.run(
        """
import subprocess
from pathlib import Path
import pf_runtime.service as service
from processforge_core.runtime import observation_inputs
workplace=case/'workplace'
state=service.service_path(workplace)
state.parent.mkdir(parents=True)
record={'status':'stopped','instance_id':'fixture','endpoint':'http://127.0.0.1:1'}
calls=[]
original=observation_inputs.subprocess.run
if KNOWN_ABSENT:
    child=subprocess.Popen([sys.executable,'-I','-B','-c','pass'])
    assert child.wait(timeout=10)==0
    record['pid']=child.pid
    if os.name=='nt':
        # Algorithm control: restricted native tasklist may deny even a dead PID.
        def absent(command,**kwargs):
            if Path(command[0]).name.casefold() not in ('tasklist','tasklist.exe'):return original(command,**kwargs)
            assert Path(command[0])==observation_inputs.windows_system_directory()/'tasklist.exe'
            calls.append(command)
            return subprocess.CompletedProcess(command,0,b'INFO: No tasks are running which match the specified criteria.\\r\\n')
        observation_inputs.subprocess.run=absent
state.write_text(json.dumps(record))
def forbidden(*args,**kwargs):raise AssertionError('endpoint contact during offline update')
service.http_json=forbidden
try:
    result=invoke(workplace_root=workplace)
finally:
    observation_inputs.subprocess.run=original
if KNOWN_ABSENT and os.name=='nt':assert calls
emit(result)
""".replace("KNOWN_ABSENT", repr(known_absent_pid))
    )
    assert result["ok"], result
    assert result["result"]["status"] == "applied"
    assert result["result"]["maintenance_mode"] == "file_only"
    for relative, raw in {**NEW, **PRIVATE}.items():
        assert (fixture.target / relative).read_bytes() == raw
    assert (fixture.target / "runtime/core-update/last-apply.json").is_file()


def test_real_file_mutex_excludes_contender_until_release(fixture: Harness) -> None:
    """Keep a real contender out until the file mutex is released."""
    body = """
import subprocess,time
from processforge_core.runtime.execution_admission import registry_file_lock
lock=target/'runtime/core-update/file-maintenance'
child_script=case/'contender.py'
child_script.write_text(PREAMBLE_TEXT+"\\nprint('attempting',flush=True)\\nemit(invoke())\\n")
command=[sys.executable,'-I','-B',str(child_script),str(manager),str(case),str(target),str(archive)]
(case/'contender.command.json').write_text(json.dumps({'command':command},indent=2))
with registry_file_lock(lock,timeout_seconds=1,stale_after_seconds=0):
    child=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    assert child.stdout.readline().strip()=='attempting'
    time.sleep(0.25)
    assert child.poll() is None
    assert not (target/'runtime/core-update/in-progress.json').exists()
    assert (target/'changed.txt').read_bytes()==b'old\\n'
stdout,stderr=child.communicate(timeout=20)
(case/'contender.stdout.log').write_text(stdout)
(case/'contender.stderr.log').write_text(stderr)
assert child.returncode==0,stdout+stderr
result=json.loads((case/'probe-result.json').read_text())
assert result['ok'],result
emit({'serialized':True,'result':result['result']})
""".replace("PREAMBLE_TEXT", repr(PREAMBLE))
    assert fixture.run(body)["serialized"]


def test_actual_same_root_cli_refuses_without_mutation(fixture: Harness) -> None:
    """Refuse a same-root update through the actual CLI."""
    fixture.target = fixture.manager
    before = fixture.snapshot()
    result = fixture.run("""
import subprocess
command=[sys.executable,'-I','-B',str(manager/'bin/pf.py'),'core-update','apply','--core-root',str(manager),'--archive',str(archive),'--confirm']
result=subprocess.run(command,cwd=case,capture_output=True,text=True,timeout=30)
(case/'same-root-cli.stdout.log').write_text(result.stdout)
(case/'same-root-cli.stderr.log').write_text(result.stderr)
(case/'same-root-cli.command.json').write_text(json.dumps({'command':command,'exit_code':result.returncode},indent=2))
assert result.returncode==1,result.stdout+result.stderr
emit(json.loads(result.stdout)['error'])
""")
    assert result["code"] == "plan_blocked"
    fixture.assert_no_apply(before)


@pytest.mark.parametrize("name", ["native-control", "managed-ingress"])
def test_update_does_not_consult_retired_enrollment_metadata(
    fixture: Harness, name: str
) -> None:
    """Keep update selection independent of retired enrollment metadata."""
    result = fixture.run(
        """
original=Path.lstat
def inaccessible(path,*args,**kwargs):
    if path==target/'runtime'/MARKER:raise PermissionError(13,'fixture marker inaccessible')
    return original(path,*args,**kwargs)
Path.lstat=inaccessible
try:result=invoke()
finally:Path.lstat=original
emit(result)
""".replace("MARKER", repr(name))
    )
    assert result["ok"] and result["result"]["status"] == "applied", result


@pytest.mark.parametrize("collision", ["frozen_archive", "staging"])
def test_foreign_control_file_collision_is_never_deleted(
    fixture: Harness, collision: str
) -> None:
    """Preserve a foreign file that collides with an update control file."""
    token = "f" * 32
    relative = (
        f"runtime/core-update/archive-{token}.zip"
        if collision == "frozen_archive"
        else f"runtime/core-update/.in-progress.json.{token}.pf-update-tmp"
    )
    put(fixture.target, relative, b"foreign collision evidence\n")
    before = fixture.snapshot()
    result = fixture.run("""
from types import SimpleNamespace
file_update.uuid=SimpleNamespace(uuid4=lambda:SimpleNamespace(hex='f'*32))
native._update_now=lambda:'fixture'
emit(invoke())
""")
    assert result["code"] == "plan_blocked"
    assert fixture.snapshot() == before
    assert (fixture.target / relative).read_bytes() == b"foreign collision evidence\n"
    assert not (fixture.target / "runtime/core-update/in-progress.json").exists()


def test_linked_update_control_directory_refuses_cleanly(fixture: Harness) -> None:
    """Refuse a linked control directory while preserving its destination."""
    foreign = fixture.root / "foreign-control"
    put(foreign, "keep", b"foreign control evidence\n")
    link = fixture.target / "runtime/core-update"
    directory_link(link, foreign)
    before = fixture.snapshot()
    result = fixture.run("emit(invoke())")
    assert result["code"] == "plan_blocked"
    fixture.assert_no_apply(before)
    assert list(foreign.iterdir()) == [foreign / "keep"]
    assert (foreign / "keep").read_bytes() == b"foreign control evidence\n"
