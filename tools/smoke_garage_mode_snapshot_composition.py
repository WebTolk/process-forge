#!/usr/bin/env python3
"""Garage mode snapshot injection and retained-body behavior checks."""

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
from dataclasses import MISSING, fields
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from processforge_core import composition, garage
from processforge_core.common import request_scope
from processforge_core.process_catalog import summary
from processforge_core.project import mode, reports
from processforge_core.project.metadata import ProjectMetadataReader
from processforge_core.work import boundary_advisory

if TYPE_CHECKING:
    from processforge_core.documents.reader import YamlDocumentReader

ROOT = Path(__file__).resolve().parents[1]

BASELINE = None
SCRATCH = None


UNSET = object()
DEFAULT_DOCUMENT = {
    "workplace_coordination": {"effective_mode": "simple"},
    "unknown": ["retained"],
}


def outcome(call):
    """Capture a returned result or its public exception identity."""
    try:
        return ("return", call())
    except (Exception, SystemExit) as exc:
        return ("error", type(exc).__name__, getattr(exc, "code", None), str(exc))


def scenario(
    service_type,
    *,
    document=UNSET,
    supplied=UNSET,
    session_id="",
    error="",
    snapshots=None,
    document_path=None,
):
    """Trace Garage mode projection using controlled snapshot inputs."""
    events = []
    document = copy.deepcopy(DEFAULT_DOCUMENT if document is UNSET else document)

    def paths(root):
        events.append(("path", str(root)))
        if error == "path":
            raise OSError("snapshot-path-failure")
        return Path("snapshot.yaml"), Path("snapshot.md")

    def load(path):
        events.append(("load", str(path)))
        if error == "load":
            raise ValueError("snapshot-load-failure")
        if document_path is not None:
            from processforge_core.common.request_scope import safe_load

            return safe_load(document_path.read_text(encoding="utf-8"))
        return copy.deepcopy(document)

    core = SimpleNamespace(
        project_context_snapshot_paths=paths, load_yaml_document=load
    )
    if BASELINE and service_type is BASELINE["GarageModeService"]:
        service = service_type(
            Path("p"),
            Path("w"),
            core,
            **({"snapshots": snapshots} if snapshots is not None else {}),
        )
    else:
        if snapshots is None:
            snapshots = FixtureSnapshots(paths, load)
        service = service_type(Path("p"), Path("w"), snapshots=snapshots)
    options = {"session_id": session_id}
    if supplied is not UNSET:
        options["snapshot"] = copy.deepcopy(supplied)
    return outcome(lambda: service.status(**options)), events


def context_scenario(
    service_type,
    *,
    document=UNSET,
    broken=False,
    memory=None,
    namespace=None,
    error="",
    mode_fallback=True,
):
    """Exercise context consumers with a controlled mode and snapshot source."""
    events = []
    document = copy.deepcopy(DEFAULT_DOCUMENT if document is UNSET else document)

    def load(path):
        events.append(("load", str(path)))
        if path.name == "snapshot.yaml":
            if error:
                raise OSError("snapshot-error")
            return copy.deepcopy(document)
        return {"project": {"id": "fixture"}, "manifest": "retained"}

    documents = cast("YamlDocumentReader", SimpleNamespace(load=load))
    metadata = ProjectMetadataReader(Path("p"), documents)
    core = SimpleNamespace(
        project_id=lambda root: metadata.project_id(),
        locate_flow_root=lambda root: metadata.flow_root(),
        project_context_snapshot_paths=lambda root: (
            Path("snapshot.yaml"),
            Path("snapshot.md"),
        ),
        load_yaml_document=load,
        project_context_check_result=lambda *a, **k: {
            "status": "broken" if broken else "fresh",
            "broken": broken,
            "snapshot_id": "fixture",
            "policy_action": "continue",
        },
    )
    substitutes = {
        "ResourceSearchService": lambda *a: SimpleNamespace(
            readiness=lambda **kw: {"status": "ready"}
        ),
        "CurrentWorkService": lambda *a: SimpleNamespace(summary=lambda: {}),
        "resource_selection_summary": lambda *a: {"selection": "same"},
    }

    def report_service(*args, **kwargs):
        return SimpleNamespace(status=lambda **kwargs: {"status": "ok"})

    def process_result(*args, **kwargs):
        return {"process": "same"}

    def process_service(*args, **kwargs):
        return SimpleNamespace(summary=process_result)

    def boundary_result(*args):
        return None

    def boundary_service(*args, **kwargs):
        return SimpleNamespace(read=boundary_result)

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                reports, "DerivedReportLifecycleService", side_effect=report_service
            )
        )
        stack.enter_context(
            patch.object(
                summary, "ProcessSummaryReadService", side_effect=process_service
            )
        )
        stack.enter_context(
            patch.object(
                boundary_advisory,
                "FreshSessionBoundaryReadService",
                side_effect=boundary_service,
            )
        )
        if namespace is None and mode_fallback:
            stack.enter_context(
                patch.object(
                    composition,
                    "build_garage_mode_service",
                    side_effect=lambda root, workplace, given_core: (
                        mode.GarageModeService(
                            root,
                            workplace,
                            snapshots=FixtureSnapshots(
                                given_core.project_context_snapshot_paths, load
                            ),
                        )
                    ),
                )
            )
        if namespace is not None:
            stack.enter_context(
                patch.dict(
                    namespace,
                    {
                        "DerivedReportLifecycleService": report_service,
                        "process_summary": process_result,
                        "fresh_session_continuation": boundary_result,
                    },
                )
            )
        for name, value in substitutes.items():
            if namespace is None:
                stack.enter_context(
                    patch.object(
                        composition if name == "CurrentWorkService" else garage,
                        name,
                        value,
                    )
                )
            else:
                stack.enter_context(patch.dict(namespace, {name: value}))
        options = {
            "snapshots": memory
            if memory is not None
            else FixtureSnapshots(core.project_context_snapshot_paths, load)
        }
        if namespace is None:
            options["metadata"] = metadata
        result = outcome(
            lambda: service_type(Path("p"), Path("w"), core, **options).context(
                session_id="s"
            )
        )
    return result, events


class FixtureSnapshots:
    """Injected test port for policy traces; never the production default."""

    def __init__(self, paths, load):
        """Use the supplied path resolver and loader for policy reads."""
        self.paths, self.read = paths, load

    def load(self, path=None):
        """Load one snapshot through the injected path resolver."""
        if path is None:
            path, _ = self.paths(Path("p"))
        return self.read(path)

    def checksum(self, path):
        """Fail if a Garage mode projection tries to hash its snapshot."""
        raise AssertionError("Policy snapshot reads must not hash")


class MemorySnapshots:
    """Supply an in-memory Garage snapshot and record the reads."""

    def __init__(self, document=None):
        """Retain the chosen policy document and start an empty access trace."""
        self.document = DEFAULT_DOCUMENT if document is None else document
        self.calls = []

    def __bool__(self):
        """Exercise an injected Garage context dependency whose truth value is false."""
        return False

    def load(self, path=None):
        """Record the request and return the supplied policy document."""
        self.calls.append(path)
        return self.document

    def checksum(self, path):
        """Fail if mode composition requests a snapshot checksum."""
        raise AssertionError("Mode must not hash snapshots")


class ModeSnapshotTests(unittest.TestCase):
    """Check Garage mode selection against snapshot and session inputs."""

    def test_retained_mode_policy_and_errors(self):
        """Compare mode projections across supported document shapes and failures."""
        options: list[dict[str, Any]] = [
            {},
            {"session_id": "s"},
            {"supplied": {}},
            {"supplied": {"unknown": "kept"}, "error": "load"},
            {"document": {}},
            {"document": []},
            {"document": None},
            {"document": {"workplace_coordination": {"effective_mode": "organized"}}},
            {"document": {"workplace_coordination": {"director_required": True}}},
            {
                "document": {
                    "workplace_coordination": {
                        "effective_mode": "organized",
                        "director_required": False,
                    }
                }
            },
            {
                "document": {
                    "workplace_coordination": {
                        "effective_mode": "organized",
                        "director_office_exists": True,
                    }
                }
            },
            {"error": "path"},
            {"error": "load"},
        ]
        for config in options:
            actual = scenario(mode.GarageModeService, **config)
            if BASELINE:
                self.assertEqual(
                    actual, scenario(BASELINE["GarageModeService"], **config), config
                )
        for session in ("", "bound"):
            result, _ = scenario(
                mode.GarageModeService,
                session_id=session,
                document={
                    "workplace_coordination": {
                        "effective_mode": "simple",
                        "director_available_at_workplace": True,
                    }
                },
            )
            self.assertEqual(result[1]["mode"], "garage")
            self.assertFalse(result[1]["blockers"])
        result, _ = scenario(
            mode.GarageModeService,
            document={"workplace_coordination": {"effective_mode": "organized"}},
        )
        self.assertEqual(
            result[1]["blockers"][0]["code"], "forge_runtime_required_but_unavailable"
        )

    def test_falsey_injection_and_supplied_snapshot_semantics(self):
        """Keep a falsey injected port and honor an explicitly supplied snapshot."""
        memory = MemorySnapshots(
            {
                "workplace_coordination": {
                    "effective_mode": "organized",
                    "director_office_exists": True,
                },
                "unknown": ["kept"],
            }
        )
        for supplied in (UNSET, None, {}):
            result, events = scenario(
                mode.GarageModeService,
                snapshots=memory,
                supplied=supplied,
                error="load",
            )
            self.assertEqual(result[1]["mode"], "forge")
            self.assertFalse(events)
        self.assertEqual(memory.calls, [None] * 3)
        memory.calls.clear()
        result, events = scenario(
            mode.GarageModeService,
            snapshots=memory,
            supplied={"unknown": "override"},
            error="load",
        )
        self.assertEqual(result[1]["mode"], "garage")
        self.assertFalse(events or memory.calls)
        result, _ = scenario(mode.GarageModeService, snapshots=MemorySnapshots({}))
        self.assertEqual(result[1]["mode"], "garage")

    def test_retained_director_availability_distinguishes_absence_from_false(self):
        """Distinguish unknown director availability from confirmed absence."""
        for availability, blocked in ((None, False), (False, True), (True, False)):
            coordination = {
                "effective_mode": "organized",
                "director_office_exists": True,
            }
            if availability is not None:
                coordination["director_available_at_workplace"] = availability
            result, _ = scenario(
                mode.GarageModeService,
                document={"workplace_coordination": coordination},
            )
            self.assertEqual(result[1]["mode"], "forge")
            self.assertEqual(bool(result[1]["blockers"]), blocked)

    def test_constructor_factory_no_io_and_default_substitution(self):
        """Verify no-I/O composition and the injected default factory path."""

        def fail(*args, **kwargs):
            self.fail("Factory must not call Core")

        core = SimpleNamespace(
            project_context_snapshot_paths=fail, load_yaml_document=fail
        )
        memory = MemorySnapshots()
        direct = mode.GarageModeService(Path("p"), Path("w"), snapshots=memory)
        built = composition.build_garage_mode_service(
            Path("p"), Path("w"), core, snapshots=memory
        )
        self.assertIs(built.snapshots, memory)
        self.assertEqual(direct, built)
        self.assertEqual(repr(direct), repr(built))
        self.assertEqual(outcome(lambda: hash(direct)), outcome(lambda: hash(built)))
        self.assertEqual(direct.__match_args__, ("project_root", "workplace_root"))
        field = next(item for item in fields(built) if item.name == "snapshots")
        self.assertTrue(field.kw_only)
        self.assertFalse(field.compare or field.repr)
        self.assertIs(field.default, MISSING)
        constructor: Callable[..., mode.GarageModeService] = mode.GarageModeService
        with self.assertRaises(TypeError):
            constructor(Path("p"), Path("w"), memory)
        calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def substitute(*args: object, **kwargs: object) -> str:
            calls.append((args, kwargs))
            return "substitute"

        with (
            patch.object(
                composition,
                "build_project_context_snapshot_read_service",
                return_value=memory,
            ) as reader_factory,
            patch.object(
                mode,
                "GarageModeService",
                side_effect=substitute,
            ),
        ):
            self.assertEqual(
                composition.build_garage_mode_service(Path("p"), Path("w"), core),
                "substitute",
            )
        reader_factory.assert_called_once_with(Path("p"))
        self.assertEqual(calls, [((Path("p"), Path("w")), {"snapshots": memory})])

    def test_context_consumer_retained_payload_and_fallback(self):
        """Preserve the retained context projection and mode fallback."""
        options: list[dict[str, Any]] = [
            {},
            {"document": {}},
            {"broken": True},
            {"broken": True, "error": "load"},
            {"document": {"workplace_coordination": {"effective_mode": "organized"}}},
        ]
        for config in options:
            actual = context_scenario(
                composition.build_project_context_service, **config
            )
            if BASELINE and "ProjectContextService" in BASELINE:
                self.assertEqual(
                    actual,
                    context_scenario(
                        BASELINE["ProjectContextService"], namespace=BASELINE, **config
                    ),
                    config,
                )
            if not config.get("error"):
                self.assertEqual(actual[0][0], "return")
            self.assertIsNone(request_scope._CURRENT.get())
        memory = MemorySnapshots({})
        document = {"workplace_coordination": {"effective_mode": "organized"}}
        result, events = context_scenario(
            composition.build_project_context_service, document=document, memory=memory
        )
        self.assertEqual(memory.calls, [None])
        self.assertEqual(result[1]["mode"], "forge")
        manifest_event = ("load", str(Path("p") / ".pf/process-forge.yaml"))
        self.assertEqual(
            events, [manifest_event, ("load", "snapshot.yaml"), manifest_event]
        )
        memory.calls.clear()
        result, events = context_scenario(
            composition.build_project_context_service,
            document=document,
            broken=True,
            memory=memory,
        )
        self.assertEqual(result[1]["mode"], "forge")
        self.assertFalse(memory.calls)
        self.assertEqual(
            events, [manifest_event, ("load", "snapshot.yaml"), manifest_event]
        )

    def test_real_yaml_live_reads_and_scope_isolation(self):
        """Observe live YAML changes in separate request scopes."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            path = Path(directory) / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            text = (
                "workplace_coordination: {effective_mode: simple}\nunknown: retained\n"
            )
            path.write_text(text, encoding="utf-8")

            def load(*args):
                self.fail("Default reader must not call the legacy loader or paths")

            core = SimpleNamespace(
                project_context_snapshot_paths=load, load_yaml_document=load
            )
            service = composition.build_garage_mode_service(
                Path(directory), Path("w"), core
            )
            stat = path.stat()
            with request_scope.request_scope() as scope:
                first = service.status()
                first["coordination"]["effective_mode"] = "caller-mutation"
                self.assertEqual(
                    service.status()["coordination"]["effective_mode"], "simple"
                )
                path.write_text(text.replace("simple", "manual"), encoding="utf-8")
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(path.stat().st_size, stat.st_size)
                self.assertEqual(
                    service.status()["coordination"]["effective_mode"], "manual"
                )
                self.assertEqual((scope.loads, scope.parses, scope.hits), (3, 2, 1))
            self.assertIsNone(request_scope._CURRENT.get())
            with request_scope.request_scope() as scope:
                self.assertEqual(
                    service.status()["coordination"]["effective_mode"], "manual"
                )
                # A new request reloads bytes and reuses the shared parse.
                self.assertEqual((scope.loads, scope.parses, scope.hits), (1, 0, 1))
            path.write_text("coordination: [\n", encoding="utf-8")
            with request_scope.request_scope():
                self.assertEqual(service.status()["mode"], "garage")
            self.assertIsNone(request_scope._CURRENT.get())

    def test_context_calls_factory_with_legacy_arguments(self):
        """Keep the legacy arguments at the context-to-mode factory boundary."""
        factory = composition.build_garage_mode_service
        calls = []

        def observed(*args, **kwargs):
            calls.append((args, kwargs))
            return factory(*args, **kwargs)

        with patch.object(
            composition, "build_garage_mode_service", side_effect=observed
        ):
            result, _ = context_scenario(
                composition.build_project_context_service, mode_fallback=False
            )
        self.assertEqual(result[0], "return")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0][0]), 3)
        self.assertFalse(calls[0][1])

    def test_package_without_cli(self):
        """Run Garage mode against an installed-shaped package without CLI modules."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            shutil.copytree(
                ROOT / "src/processforge_core",
                root / "processforge_core",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            code = "from pathlib import Path; from processforge_core.composition import build_garage_mode_service; from types import SimpleNamespace; assert build_garage_mode_service(Path('p'),Path('w'),SimpleNamespace()).status(snapshot={'unknown':True})['mode'] == 'garage'"
            # Check the disposable package with the current interpreter and a controlled script.
            result = subprocess.run(  # nosec B603
                [sys.executable, "-B", "-c", code],
                cwd=root,
                capture_output=True,
                text=True,
                env=dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1"),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def main():
    """Run Garage mode checks with an optional historical implementation."""
    global BASELINE, SCRATCH
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--context-baseline", type=Path)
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
        if args.context_baseline:
            # Load the context source selected with --context-baseline.
            exec(  # nosec B102
                compile(
                    args.context_baseline.read_text(encoding="utf-8"),
                    str(args.context_baseline),
                    "exec",
                ),
                BASELINE,
            )
    if args.scratch_root:
        args.scratch_root.mkdir(parents=True, exist_ok=True)
        SCRATCH = args.scratch_root
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ModeSnapshotTests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
