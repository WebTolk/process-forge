#!/usr/bin/env python3
"""Garage snapshot composition, compatibility and live-read regression checks."""

from __future__ import annotations

import argparse
import copy
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# Capture the trusted entry before Core imports in this adapter smoke.
import processforge  # noqa: E402, F401

from processforge_core import composition, garage
from processforge_core.common import request_scope
from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.process_catalog import summary
from processforge_core.project import mode, reports, snapshot
from processforge_core.project.metadata import ProjectMetadataReader
from processforge_core.project.snapshot import ProjectSnapshotReadService
from processforge_core.work import boundary_advisory

ROOT = Path(__file__).resolve().parents[1]

BASELINE = None
SCRATCH = None


class Core:
    """Supply Garage snapshot paths and controllable read outcomes."""

    def __init__(self, document=None, *, paths=None, path_error=None, load_error=None):
        """Configure snapshot paths, content and optional path or load errors."""
        self.document = document
        self.paths = (
            paths if paths is not None else (Path("snapshot.yaml"), Path("snapshot.md"))
        )
        self.path_error, self.load_error = path_error, load_error
        self.calls = []

    def project_context_snapshot_paths(self, root):
        """Record the requested root and return the configured snapshot paths."""
        self.calls.append(("path", root))
        if self.path_error:
            raise self.path_error("path-error")
        return self.paths

    def load_yaml_document(self, path):
        """Record the document path and return or raise the configured result."""
        self.calls.append(("load", path))
        if self.load_error:
            raise self.load_error("load-error")
        return self.document


class FixtureSnapshots:
    """Injected test port for policy traces; never the production default."""

    def __init__(self, paths, load):
        """Record policy reads using the supplied path and load callbacks."""
        self.paths, self.read = paths, load

    def load(self, path=None):
        """Read an explicitly supplied snapshot or resolve its default path."""
        if path is None:
            path, _ = self.paths(Path("p"))
        return self.read(path)

    def checksum(self, path):
        """Fail when a Garage snapshot projection tries to compute a checksum."""
        raise AssertionError("Policy snapshot reads must not hash")


class MemorySnapshots:
    """Provide an injected Garage snapshot with retained extra fields."""

    def __init__(self):
        """Start with a trace-free snapshot containing an unknown field."""
        self.calls = []
        self.document = {"snapshot": {"id": "memory"}, "unknown": ["retained"]}

    def __bool__(self):
        """Exercise a supplied Garage snapshot loader whose truth value is false."""
        return False

    def load(self, path=None):
        """Record the requested path and return the stored snapshot."""
        self.calls.append(("load", path))
        return self.document

    def checksum(self, path):
        """Reject checksum calls on the injected Garage snapshot reader."""
        raise AssertionError("Garage snapshot reads must not hash")


def old_load(root, core):
    """Read the snapshot through the retained facade call sequence."""
    path, _markdown = core.project_context_snapshot_paths(root)
    return core.load_yaml_document(path)


def outcome(fn):
    """Capture the return or the exception class and arguments."""
    try:
        return ("return", fn())
    except (Exception, SystemExit) as exc:
        return ("error", type(exc).__name__, exc.args)


class GarageSnapshotTests(unittest.TestCase):
    """Check snapshot reading and injected dependencies in Garage."""

    def test_no_io_constructor_and_falsey_injection(self):
        """Keep construction free of I/O and preserve a falsey injected reader."""
        core = Core()
        reader = composition.build_project_context_snapshot_read_service(Path("p"))
        self.assertIsInstance(reader, ProjectSnapshotReadService)
        memory = MemorySnapshots()
        old = composition.build_project_context_service(Path("p"), Path("w"), core)
        built = composition.build_project_context_service(
            Path("p"), Path("w"), core, snapshots=memory
        )
        self.assertFalse(core.calls)
        self.assertEqual(old, built)
        self.assertEqual(repr(old), repr(built))
        self.assertEqual(old.__match_args__, ("project_root", "workplace_root"))
        dependency = next(field for field in fields(built) if field.name == "snapshots")
        self.assertTrue(dependency.kw_only)
        self.assertFalse(dependency.compare or dependency.repr)
        self.assertIs(built.snapshot(), memory.document)
        self.assertIs(
            snapshot.load_snapshot(Path("p"), snapshots=memory), memory.document
        )
        self.assertEqual(memory.calls, [("load", None)] * 2)
        self.assertFalse(core.calls)
        constructor: Callable[..., object] = composition.build_project_context_service
        with self.assertRaises(TypeError):
            constructor(Path("p"), Path("w"), core, memory)

    def test_default_parity_return_identity_and_errors(self):
        """Compare live default snapshot reads with the retained implementation."""
        from processforge_core.common.yaml_io import _parse_simple_yaml

        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            loader = YamlDocumentReader(_parse_simple_yaml)
            old_core = SimpleNamespace(
                project_context_snapshot_paths=lambda r: (
                    path,
                    path.with_suffix(".md"),
                ),
                load_yaml_document=loader.load,
            )

            def fail(*args):
                self.fail("Default snapshot read must be owned by Core")

            unused_core = SimpleNamespace(
                project_context_snapshot_paths=fail, load_yaml_document=fail
            )
            for raw in (
                None,
                b"",
                b"unknown: {value: [1, 2]}\n",
                b"null\n",
                b"[raw]\n",
                b"raw\n",
                b"broken: [\n",
                b"\xef\xbb\xbfvalue: bom\n",
            ):
                if path.exists():
                    path.unlink()
                if raw is not None:
                    path.write_bytes(raw)
                expected = old_load(root, old_core)
                self.assertEqual(snapshot.load_snapshot(root), expected)
                service = composition.build_project_context_service(
                    root, Path("w"), unused_core
                )
                self.assertEqual(service.snapshot(), expected)
                if "unknown" in expected:
                    result = service.snapshot()
                    result["unknown"]["value"].append("caller mutation")
                    self.assertEqual(service.snapshot(), expected)
        # Raw values and failures remain properties of explicit injected ports.
        for document in (None, ["raw"], "raw"):
            core = Core(document)
            reader = FixtureSnapshots(
                core.project_context_snapshot_paths, core.load_yaml_document
            )
            self.assertIs(snapshot.load_snapshot(Path("p"), snapshots=reader), document)
        for error in (OSError, ValueError, TypeError, SystemExit):
            core = Core(load_error=error)
            reader = FixtureSnapshots(
                core.project_context_snapshot_paths, core.load_yaml_document
            )
            self.assertEqual(
                outcome(lambda: old_load(Path("p"), core)),
                outcome(lambda: snapshot.load_snapshot(Path("p"), snapshots=reader)),
            )

    def test_live_path_changes_and_deferred_hash(self):
        """Follow changed snapshot paths and defer hashing until requested."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("value: a\n", encoding="utf-8")
            reader = composition.build_project_context_snapshot_read_service(root)
            with patch.object(
                type(reader.digests),
                "sha256_file",
                side_effect=AssertionError("Snapshot load must not hash"),
            ):
                self.assertEqual(reader.load(), {"value": "a"})
                other = root / "other.yaml"
                other.write_text("value: b\n", encoding="utf-8")
                self.assertEqual(reader.load(other), {"value": "b"})
                self.assertEqual(reader.load(), {"value": "a"})

    def test_read_after_write_same_size_mtime_and_request_isolation(self):
        """Read same-size updates with restored times in independent requests."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            path = Path(directory) / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("value: aa\n", encoding="utf-8")

            def load(*args):
                self.fail("Default reader must not call the legacy loader or paths")

            core = SimpleNamespace(
                project_context_snapshot_paths=load, load_yaml_document=load
            )
            service = composition.build_project_context_service(
                Path(directory), Path("w"), core
            )
            stat = path.stat()
            with request_scope.request_scope() as scope:
                first = service.snapshot()
                first["value"] = "caller mutation"
                self.assertEqual(service.snapshot(), {"value": "aa"})
                path.write_text("value: bb\n", encoding="utf-8")
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(path.stat().st_size, stat.st_size)
                self.assertEqual(service.snapshot(), {"value": "bb"})
                self.assertEqual((scope.loads, scope.parses, scope.hits), (3, 2, 1))
            self.assertIsNone(request_scope._CURRENT.get())
            with request_scope.request_scope() as second:
                self.assertEqual(service.snapshot(), {"value": "bb"})
                # A new request reloads bytes and reuses the shared parse.
                self.assertEqual((second.loads, second.parses, second.hits), (1, 0, 1))
            path.write_text("value: [\n", encoding="utf-8")
            with request_scope.request_scope():
                self.assertIn("__yaml_error__", service.snapshot())
            self.assertIsNone(request_scope._CURRENT.get())

    def test_runtime_snapshot_uses_injected_document(self):
        """Resolve runtime search roots using the exact injected snapshot."""
        memory = MemorySnapshots()
        core = Core()
        service = composition.build_project_context_service(
            Path("p"), Path("w"), core, snapshots=memory
        )
        with patch.object(
            garage,
            "snapshot_with_resolved_search_roots",
            return_value={"runtime": "same"},
        ) as resolve:
            self.assertEqual(service.runtime_snapshot(), {"runtime": "same"})
            resolve.assert_called_once_with(Path("p"), memory.document, Path("w"))
        self.assertFalse(core.calls)

    def test_context_payload_broken_branch_and_scope_cleanup(self):
        """Preserve broken-context behavior and clean up its read scope."""
        constructors: list[Callable[..., Any]] = [
            composition.build_project_context_service
        ]
        if BASELINE:
            constructors.insert(0, BASELINE["ProjectContextService"])
        for broken in [False, True]:
            for failure in [False, True]:
                results = []
                for constructor in constructors:
                    core = Core({"unknown": ["kept"]})
                    snapshot_load = core.load_yaml_document

                    def load(path):
                        if path.name == "process-forge.yaml":
                            core.calls.append(("load", path))
                            return {"project": {"id": "p"}, "unknown": ["kept"]}
                        return snapshot_load(path)

                    documents = cast(YamlDocumentReader, SimpleNamespace(load=load))
                    metadata = ProjectMetadataReader(Path("p"), documents)
                    core.__dict__.update(
                        project_id=lambda root: metadata.project_id(),
                        locate_flow_root=lambda root: metadata.flow_root(),
                        load_yaml_document=load,
                        project_context_check_result=lambda *args, **kwargs: {
                            "broken": broken,
                            "status": "broken" if broken else "fresh",
                            "snapshot_id": "s",
                        },
                    )
                    seen = []

                    def readiness(*, snapshot, check):
                        self.assertIsNotNone(request_scope._CURRENT.get())
                        seen.append(copy.deepcopy(snapshot))
                        if failure:
                            raise ValueError("readiness-error")
                        return {"status": "ready", "resource_count": 1}

                    replacements = {
                        "ResourceSearchService": lambda *a: SimpleNamespace(
                            readiness=readiness
                        ),
                        "CurrentWorkService": lambda *a: SimpleNamespace(
                            summary=lambda: {"active_work": []}
                        ),
                        "resource_selection_summary": lambda snapshot: {
                            "document": snapshot
                        },
                        "diagnostics_from_check": lambda *a: [],
                    }

                    def process_result(snapshot, manifest, **kwargs):
                        return {"snapshot": snapshot, "manifest": manifest}

                    def process_service(*args, **kwargs):
                        return SimpleNamespace(summary=process_result)

                    def boundary_result(*args):
                        return {"id": "continued"}

                    def boundary_service(*args, **kwargs):
                        return SimpleNamespace(read=boundary_result)

                    def mode_service(*args, **kwargs):
                        return SimpleNamespace(
                            status=lambda **kwargs: {
                                "mode": "garage",
                                "session": {"id": kwargs["session_id"]},
                            }
                        )

                    def report_service(*args, **kwargs):
                        return SimpleNamespace(
                            status=lambda **kwargs: {
                                "status": "same",
                                "document": kwargs["snapshot"],
                            }
                        )

                    with ExitStack() as stack:
                        stack.enter_context(
                            patch.object(
                                reports,
                                "DerivedReportLifecycleService",
                                side_effect=report_service,
                            )
                        )
                        stack.enter_context(
                            patch.object(
                                summary,
                                "ProcessSummaryReadService",
                                side_effect=process_service,
                            )
                        )
                        stack.enter_context(
                            patch.object(
                                boundary_advisory,
                                "FreshSessionBoundaryReadService",
                                side_effect=boundary_service,
                            )
                        )
                        stack.enter_context(
                            patch.object(
                                mode, "GarageModeService", side_effect=mode_service
                            )
                        )
                        stack.enter_context(
                            patch.object(
                                composition,
                                "CurrentWorkService",
                                replacements["CurrentWorkService"],
                            )
                        )
                        stack.enter_context(
                            patch.dict(
                                garage.__dict__,
                                {
                                    k: v
                                    for k, v in replacements.items()
                                    if k != "CurrentWorkService"
                                },
                            )
                        )
                        if BASELINE:
                            stack.enter_context(
                                patch.dict(
                                    BASELINE,
                                    {
                                        **replacements,
                                        "GarageModeService": mode_service,
                                        "DerivedReportLifecycleService": report_service,
                                        "process_summary": process_result,
                                        "fresh_session_continuation": boundary_result,
                                    },
                                )
                            )
                        options: dict[str, Any] = {
                            "snapshots": FixtureSnapshots(
                                core.project_context_snapshot_paths,
                                core.load_yaml_document,
                            )
                        }
                        if constructor is composition.build_project_context_service:
                            options["metadata"] = metadata
                        result = outcome(
                            lambda: constructor(
                                Path("p"), Path("w"), core, **options
                            ).context(session_id="session")
                        )
                    self.assertIsNone(request_scope._CURRENT.get())
                    self.assertEqual(seen, [{}] if broken else [{"unknown": ["kept"]}])
                    self.assertEqual(
                        sum(row[0] == "path" for row in core.calls), 0 if broken else 1
                    )
                    self.assertEqual(
                        core.calls.count(
                            ("load", Path("p") / ".pf/process-forge.yaml")
                        ),
                        1 if failure else 2,
                    )
                    results.append((result, core.calls))
                self.assertTrue(all(result == results[0] for result in results))
                if not failure:
                    self.assertEqual(
                        results[0][0][1]["work"]["recommendation"],
                        "continue_from_handoff",
                    )
                else:
                    self.assertEqual(
                        results[0][0], ("error", "ValueError", ("readiness-error",))
                    )

    def test_mcp_factory_after_guards_and_existing_projection(self):
        """Apply MCP preflight guards before composing the context service."""
        sys.path.insert(0, str(ROOT / "tools"))
        from pf_runtime import mcp_server, session_read

        fixture_root = Path(
            self.enterContext(tempfile.TemporaryDirectory(dir=SCRATCH))
        ).resolve()
        project_root = fixture_root / "bound"
        workplace_root = fixture_root / "workplace"
        calls = []
        context = {
            "project": {"id": "p"},
            "work": {"active_work": []},
            "context": {"status": "fresh"},
            "session": {"id": "s"},
        }
        service = SimpleNamespace(
            context=lambda **k: copy.deepcopy(context),
            snapshot=lambda: {
                "knowledge_resources": {"selected": [{"id": "fixture.knowledge:root"}]}
            },
        )
        core = SimpleNamespace(project_id=lambda root: str(root))
        host = SimpleNamespace(
            resolve_project=lambda reference, core: Path(reference),
            project_for_session=lambda *a: project_root,
        )
        runtime = SimpleNamespace(host=host, core=core)

        def factory(root, workplace, given_core, *, work_metadata=None):
            if work_metadata is not None:
                self.assertEqual(work_metadata().project_root, root)
            calls.append((root, workplace, given_core))
            return service

        with (
            patch.object(
                composition, "build_project_context_service", side_effect=factory
            ),
            patch.object(
                composition,
                "build_process_execution_service",
                return_value=SimpleNamespace(
                    state=lambda **k: {"action": "start_recommended"}
                ),
            ),
        ):
            for name in ["pf.context", "pf.work_state"]:
                for arguments, session, code in [
                    (
                        {"project_root": str(project_root), "session_id": "other"},
                        "s",
                        "session_mismatch",
                    ),
                    (
                        {"project_root": str(fixture_root / "other")},
                        "s",
                        "session_project_mismatch",
                    ),
                    ({}, "", "missing_project_root"),
                ]:
                    with self.assertRaises(session_read.SessionReadError) as caught:
                        mcp_server.tool_result(
                            name, arguments, workplace_root, session, runtime
                        )
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(calls)
            result = mcp_server.tool_result(
                "pf.work_state",
                {"project_root": str(project_root)},
                workplace_root,
                "s",
                runtime,
            )
            self.assertEqual(result, context)
            result = mcp_server.tool_result(
                "pf.context",
                {"project_root": str(project_root)},
                workplace_root,
                "s",
                runtime,
            )
            self.assertEqual(
                result["resources"]["authorized_knowledge_ids"],
                ["fixture.knowledge:root"],
            )
            self.assertEqual(result["work"]["current"], {"action": "start_recommended"})
            self.assertEqual(result["project"], context["project"])
        self.assertEqual(len(calls), 2)
        self.assertIsNone(request_scope._CURRENT.get())

    def test_package_without_cli(self):
        """Run the Garage snapshot service without installed CLI modules."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            shutil.copytree(
                ROOT / "src/processforge_core",
                root / "processforge_core",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            path = root / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("value: 1\n", encoding="utf-8")
            code = "import sys; from pathlib import Path; sys.path.insert(0,str(Path.cwd())); from processforge_core.composition import build_project_context_service; assert build_project_context_service(Path.cwd(),Path('w'),object()).snapshot()=={'value':1}; assert 'processforge_core._legacy_processforge' not in sys.modules"
            # Check the disposable package with the current interpreter and a controlled script.
            result = subprocess.run(  # nosec B603
                [sys.executable, "-I", "-B", "-c", code],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def main():
    """Run Garage snapshot tests with optional retained-source comparisons."""
    global BASELINE, SCRATCH
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--scratch-root", type=Path)
    args = parser.parse_args()
    if args.baseline:
        BASELINE = dict(garage.__dict__)
        # Run the historical source chosen for this offline comparison.
        exec(  # nosec B102
            compile(
                args.baseline.read_text(encoding="utf-8"), str(args.baseline), "exec"
            ),
            BASELINE,
        )
    if args.scratch_root:
        args.scratch_root.mkdir(parents=True, exist_ok=True)
        SCRATCH = args.scratch_root
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(GarageSnapshotTests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
