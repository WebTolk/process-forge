#!/usr/bin/env python3
"""Snapshot injection, live reads and retained-method behavior parity."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import os
import shutil
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from textwrap import dedent
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from processforge_core import process_execution as execution
from processforge_core.bootstrap import RuntimeBootstrap
from processforge_core.composition import (
    build_process_execution_service,
    build_project_snapshot_read_service,
)
from processforge_core.process_execution import ProcessExecutionService
from processforge_core.project.snapshot import ProjectSnapshotReadService
from processforge_core.work.context import ContextContractError

ROOT = Path(__file__).resolve().parents[1]

BASELINE = None
SCRATCH = None


class MemorySnapshots:
    """Supply a project snapshot with repeated resource declarations."""

    def __init__(self):
        """Initialize repeated and unsorted resource declarations for the fixture."""
        self.document = {
            "snapshot": {"id": "memory"},
            "resolved": {"knowledge_resources": ["z", "a", "a"]},
        }
        self.calls = []

    def __bool__(self):
        """Exercise a supplied project snapshot loader whose truth value is false."""
        return False

    def load(self, path=None):
        """Check load for the project snapshot read composition scenario."""
        self.calls.append(("load", path))
        return self.document

    def checksum(self, path):
        """Return the test digest and record the requested path."""
        self.calls.append(("checksum", path))
        return "sha256:memory"


def outcome(call):
    """Capture the fixture result for behavior comparison."""
    try:
        return ("return", call())
    except (Exception, SystemExit) as exc:
        return ("error", type(exc).__name__, str(exc))


class SnapshotTests(unittest.TestCase):
    """Check project snapshot construction, loading and reference reads."""

    def test_construction_and_forwarding_without_io(self):
        """Verify construction and forwarding without io."""

        def fail(*args):
            self.fail("Construction must not perform I/O")

        core = SimpleNamespace(load_yaml_document=fail, locate_flow_root=fail)
        reader = build_project_snapshot_read_service(Path("p"))
        self.assertIsInstance(reader, ProjectSnapshotReadService)
        memory = MemorySnapshots()
        old = ProcessExecutionService(Path("p"), None, core)
        direct = ProcessExecutionService(Path("p"), None, core, snapshots=memory)
        built = build_process_execution_service(Path("p"), None, core, snapshots=memory)
        # Only the Core fixture is needed to compose the execution service.
        boot = RuntimeBootstrap(
            Path("distribution"),
            cast(ModuleType, core),
            cast(ModuleType, None),
            cast(ModuleType, None),
        ).process_execution_service(Path("p"), None, snapshots=memory)
        self.assertIs(built.snapshots, memory)
        self.assertIs(boot.snapshots, memory)
        self.assertEqual(old, direct)
        self.assertEqual(repr(old), repr(direct))
        self.assertEqual(
            ProcessExecutionService.__match_args__,
            ("project_root", "workplace_root", "core"),
        )
        field = next(item for item in fields(direct) if item.name == "snapshots")
        self.assertTrue(field.kw_only)
        self.assertFalse(field.compare or field.repr)
        self.assertEqual(
            inspect.signature(ProcessExecutionService).parameters["snapshots"].kind,
            inspect.Parameter.KEYWORD_ONLY,
        )
        self.assertEqual(memory.calls, [])
        self.assertIs(direct._snapshot_reader(), memory)

    def test_injected_pin_and_resources(self):
        """Verify injected pin and resources."""
        reader = MemorySnapshots()
        core = SimpleNamespace(locate_flow_root=lambda root: root / ".pf")
        service = ProcessExecutionService(Path("p"), None, core, snapshots=reader)
        import processforge_core.common.clock as _core_common_clock

        object.__setattr__(service, "_clock", _core_common_clock.now_utc)
        pin = service._process_pin(
            {"id": "p"},
            Path("p/process.yaml"),
            active_specializations=[],
            selected_resource_ids=[],
            allowed_processes=["p"],
        )
        self.assertEqual(
            (pin["snapshot_id"], pin["snapshot_checksum"]), ("memory", "sha256:memory")
        )
        self.assertEqual(service._selected_resource_ids(), ["a", "z"])
        path = Path("p/.pf/contexts/project-context.snapshot.yaml")
        self.assertEqual(
            reader.calls, [("load", path), ("checksum", path), ("load", None)]
        )

    def test_capsule_immutable_guard_before_load_and_capture_injection(self):
        """Verify capsule immutable guard before load and capture injection."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            root = Path(folder)
            reader = MemorySnapshots()
            service = ProcessExecutionService(
                root,
                None,
                SimpleNamespace(locate_flow_root=lambda _: root),
                snapshots=reader,
            )
            path = root / ".pf/contexts/assignment-capsules/a.capsule.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("immutable", encoding="utf-8")
            with self.assertRaises(ContextContractError) as raised:
                service._write_capsule({}, {"id": "a"}, {})
            self.assertEqual(raised.exception.code, "immutable_context_exists")
            self.assertEqual(reader.calls, [])
            path.unlink()
            with patch(
                "processforge_core.work.context.build_context_fields",
                side_effect=RuntimeError("capture-stop"),
            ) as capture:
                with self.assertRaisesRegex(RuntimeError, "capture-stop"):
                    service._write_capsule({}, {"id": "a"}, {})
                self.assertIs(capture.call_args.args[3], reader.document)
            self.assertEqual(reader.calls, [("load", None)])
            self.assertFalse(path.exists())

    def test_start_preflight_uses_injection_before_capsule(self):
        """Verify start preflight uses injection before capsule."""
        reader = MemorySnapshots()
        core = SimpleNamespace(
            now_utc=lambda: "now",
            safe_id=lambda *args: "a",
            project_id=lambda _: "p",
            validate_assignment_scope_overlaps=lambda *args, **kwargs: {
                "status": "pass"
            },
        )
        service = ProcessExecutionService(Path("p"), None, core, snapshots=reader)
        resolve = Mock(
            return_value=SimpleNamespace(process={"id": "p"}, path=Path("p.yaml"))
        )
        object.__setattr__(service, "_resolve_definition", resolve)
        object.__setattr__(service, "_clock", vars(core)["now_utc"])
        pin = dict(
            process_id="p",
            process_version="1",
            process_fingerprint="sha256:p",
            snapshot_id="s",
            snapshot_checksum="sha256:s",
        )
        with (
            patch.object(
                ProcessExecutionService,
                "_context_check",
                return_value={"status": "fresh"},
            ),
            patch(
                "processforge_core.work.start_intent.find_pending", return_value=None
            ),
            patch.object(
                ProcessExecutionService, "_find_by_objective", return_value={}
            ),
            patch.object(
                ProcessExecutionService,
                "_project_process_selection",
                return_value={"allowed": ["p"]},
            ),
            patch.object(
                ProcessExecutionService, "_select_process", return_value=("p", {})
            ),
            patch.object(
                ProcessExecutionService, "_flow_root", return_value=Path("p/.pf")
            ),
            patch.object(ProcessExecutionService, "_unique_id", return_value="a"),
            patch.object(ProcessExecutionService, "_manifest", return_value={}),
            patch.object(
                ProcessExecutionService, "_selected_resource_ids", return_value=[]
            ),
            patch.object(ProcessExecutionService, "_process_pin", return_value=pin),
            patch.object(
                ProcessExecutionService,
                "_with_creation_scope",
                side_effect=lambda assignment, scope: assignment,
            ),
            patch.object(
                ProcessExecutionService,
                "_write_capsule",
                side_effect=AssertionError("Preflight first"),
            ),
            patch.object(
                execution.CreationScopeService,
                "validate",
                side_effect=lambda scope: scope,
            ),
            patch.object(execution, "executable_stages", return_value=[{"id": "s"}]),
            patch.object(execution, "initial_stage_id", return_value="s"),
            patch.object(execution, "normalized_outcomes", return_value=[]),
            patch.object(
                execution,
                "project_specialization_selection",
                return_value={"active": []},
            ),
            patch(
                "processforge_core.work.context.normalized_assignment_contract",
                return_value={"scope": {"allowed_actions": []}},
            ),
            patch(
                "processforge_core.work.context.build_context_fields",
                side_effect=RuntimeError("preflight-stop"),
            ) as capture,
        ):
            with self.assertRaisesRegex(RuntimeError, "preflight-stop"):
                service._start_locked(
                    objective="snapshot slice", scope_intent={"assignment": {}}
                )
            resolve.assert_called_once_with(Path("p"), "p")
            self.assertIs(capture.call_args.args[3], reader.document)
            for error in (
                OSError("missing"),
                SystemExit("inactive"),
                ValueError("invalid"),
            ):
                resolve.side_effect = error
                result = service._start_locked(objective="snapshot slice")
                self.assertEqual(result["reason"], "process_definition_unavailable")
            failure = RuntimeError("resolver failure")
            resolve.side_effect = failure
            with self.assertRaises(RuntimeError) as raised:
                service._start_locked(objective="snapshot slice")
            self.assertIs(raised.exception, failure)
            self.assertEqual(capture.call_count, 1)
        self.assertEqual(reader.calls, [("load", None)])

    def test_live_reads_and_raw_checksums_equal_size_mtime(self):
        """Verify live reads and raw checksums equal size mtime."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            root = Path(folder)
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"snapshot: {id: a}\n")
            reader = ProjectSnapshotReadService(root)
            stamp = path.stat().st_mtime_ns
            first = reader.checksum(path)
            self.assertEqual(reader.load()["snapshot"]["id"], "a")
            path.write_bytes(b"snapshot: {id: b}\n")
            os.utime(path, ns=(stamp, stamp))
            self.assertEqual(reader.load()["snapshot"]["id"], "b")
            self.assertNotEqual(first, reader.checksum(path))
            self.assertEqual(
                reader.checksum(path),
                "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            path.unlink()
            self.assertEqual(reader.checksum(path), "")
            self.assertEqual(reader.load(), {})

    def test_default_core_hash_and_single_pin_path(self):
        """Verify default Core hash and single pin path."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            root = Path(folder)
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("snapshot: {id: s}\n", encoding="utf-8")

            def fail(*args):
                self.fail("Default snapshot reader must not call old Core")

            core = SimpleNamespace(
                load_yaml_document=fail, locate_flow_root=fail, sha256_file=fail
            )
            service = ProcessExecutionService(root, None, core)
            with (
                patch.object(
                    ProcessExecutionService,
                    "_flow_root",
                    side_effect=[root / ".pf", AssertionError("Repeated root")],
                ) as flow,
                patch.object(
                    ProcessExecutionService, "_sha256_file", side_effect=fail
                ) as digest,
            ):
                pin = service._process_pin(
                    {},
                    Path("p.yaml"),
                    active_specializations=[],
                    selected_resource_ids=[],
                    allowed_processes=[],
                )
            self.assertEqual(flow.call_count, 1)
            digest.assert_not_called()
            self.assertEqual(pin["snapshot_id"], "s")
            self.assertEqual(
                pin["snapshot_checksum"],
                "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            )

    def test_imports_and_isolated_package_without_cli(self):
        """Verify imports and isolated package without CLI."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            target = Path(folder)
            shutil.copytree(
                ROOT / "src/processforge_core",
                target / "processforge_core",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            path = target / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(
                "snapshot: {id: copied}\nresolved: {knowledge_resources: [b, a]}\n",
                encoding="utf-8",
            )
            code = """
    import sys, hashlib
    from pathlib import Path
    sys.path.insert(0, str(Path.cwd()))
    from processforge_core.composition import build_process_execution_service
    service = build_process_execution_service(Path.cwd(), None, object())
    assert service._selected_resource_ids() == ['a', 'b']
    pin = service._process_pin({'id':'p'}, Path('p.yaml'), active_specializations=[], selected_resource_ids=[], allowed_processes=[])
    assert pin['snapshot_id'] == 'copied'
    assert pin['snapshot_checksum'] == 'sha256:' + hashlib.sha256(Path('.pf/contexts/project-context.snapshot.yaml').read_bytes()).hexdigest()
    assert not any(name in sys.modules for name in ('processforge', 'processforge_core._legacy_processforge', 'pf_cli', 'pf_runtime'))
    """
            # The Python interpreter executes source defined by this fixture.
            result = subprocess.run(  # nosec B603
                [sys.executable, "-I", "-B", "-c", dedent(code)],
                cwd=target,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_original_method_differential(self):
        """Verify original method differential."""
        if BASELINE is None:
            self.skipTest("No retained baseline supplied")
        from processforge_core.common.yaml_io import _parse_simple_yaml
        from processforge_core.documents.reader import YamlDocumentReader

        documents = [
            None,
            b"",
            b"{}\n",
            b"snapshot: null\n",
            b"snapshot: []\n",
            b"snapshot: {id: 0}\n",
            b"snapshot: {id: s}\nresolved: {knowledge_resources: [z, a, a]}\nunknown: retained\n",
            b"resolved: []\n",
            b"resolved: {knowledge_resources: [{id: r}, x]}\n",
            b"[]\n",
            b"null\n",
            b"marker: [\n",
            b"\xef\xbb\xbfsnapshot: {id: bom}\n",
            b"marker: \xff\n",
        ]
        count = 0
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            root = Path(folder)
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            loader = YamlDocumentReader(_parse_simple_yaml)
            old_core = SimpleNamespace(load_yaml_document=loader.load)
            for raw in documents:
                if path.exists():
                    path.unlink()
                if raw is not None:
                    path.write_bytes(raw)
                for process in ({"id": "p", "future": ["x"]}, {"invalid": object()}):
                    kwargs = dict(
                        active_specializations=["x"],
                        selected_resource_ids=["r"],
                        allowed_processes=["p"],
                    )
                    expected = outcome(
                        lambda: BASELINE(root, None, old_core)._process_pin(
                            process, Path("external.yaml"), **kwargs
                        )
                    )
                    actual = outcome(
                        lambda: ProcessExecutionService(
                            root, None, object()
                        )._process_pin(process, Path("external.yaml"), **kwargs)
                    )
                    self.assertEqual(expected, actual, raw)
                    count += 1
                expected = outcome(
                    lambda: BASELINE(root, None, old_core)._selected_resource_ids()
                )
                actual = outcome(
                    lambda: ProcessExecutionService(
                        root, None, object()
                    )._selected_resource_ids()
                )
                self.assertEqual(expected, actual, raw)
                count += 1
        print("Original snapshot filesystem comparisons:", count)


def main():
    """Verify injected snapshot reads and retained-reader behavior parity."""
    global BASELINE, SCRATCH
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--scratch-root", type=Path)
    args = parser.parse_args()
    SCRATCH = args.scratch_root
    if SCRATCH:
        SCRATCH.mkdir(parents=True, exist_ok=True)
    if args.baseline:
        namespace = dict(vars(execution))
        # Run the historical source chosen for this offline comparison.
        exec(  # nosec B102
            compile(
                args.baseline.read_text(encoding="utf-8"), str(args.baseline), "exec"
            ),
            namespace,
        )
        BASELINE = namespace["OriginalProcessExecutionService"]
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SnapshotTests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
