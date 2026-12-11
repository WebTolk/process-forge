#!/usr/bin/env python3
"""Resource resolve snapshot injection and retained-service compatibility."""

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
from contextlib import chdir
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# Capture the trusted entry before Core imports in this adapter smoke.
import processforge  # noqa: E402, F401

from processforge_core import composition, garage
from processforge_core.common import request_scope
from processforge_core.resources import access

ROOT = Path(__file__).resolve().parents[1]

BASELINE = None
SCRATCH = None


RESOURCE_ID = "fixture.knowledge:root"
DEFAULT_DOCUMENT = {
    "resolved": {
        "knowledge_resources": [
            {
                "id": RESOURCE_ID,
                "resource_id": "root",
                "instance_id": RESOURCE_ID + "@current",
                "package_id": "fixture.knowledge",
                "kind": "documentation",
                "path_ref": {
                    "registry": "roots",
                    "id": "fixture",
                    "relative_path": "docs",
                },
                "unknown": ["retained"],
            }
        ]
    },
    "unknown": {"preserved": True},
}


def outcome(call):
    """Capture a resource resolution result or public error identity."""
    try:
        return ("return", call())
    except (Exception, SystemExit) as exc:
        return ("error", type(exc).__name__, getattr(exc, "code", None), str(exc))


def scenario(
    service_type,
    *,
    document=None,
    resource_id=RESOURCE_ID,
    error="",
    resolution_status="resolved",
    snapshots=None,
    namespace=None,
    document_path=None,
):
    """Trace resource resolution using selected snapshot and resolver fixtures."""
    events: list[tuple[object, ...]] = []
    document = copy.deepcopy(DEFAULT_DOCUMENT if document is None else document)

    def project_id(root):
        events.append(("project_id", str(root)))
        if error == "project_id":
            raise ValueError("project-id-failure")
        return "fixture-project"

    def paths(root):
        events.append(("path", str(root)))
        if error == "path":
            raise OSError("snapshot-path-failure")
        return Path("snapshot.yaml"), Path("snapshot.md")

    def load(path):
        events.append(("load", str(path)))
        if error == "load":
            raise OSError("yaml-load-failure")
        if document_path is not None:
            from processforge_core.common.request_scope import safe_load

            return safe_load(document_path.read_text(encoding="utf-8"))
        return copy.deepcopy(document)

    def resolve(root, reference, **kw):
        events.append(
            ("resolve", copy.deepcopy(reference), {k: str(v) for k, v in kw.items()})
        )
        if error == "resolve":
            raise ValueError("reference-resolution-failure")
        return {
            "status": resolution_status,
            "path": "fixture-root" if resolution_status == "resolved" else "",
        }

    core = SimpleNamespace(
        project_id=project_id,
        project_context_snapshot_paths=paths,
        load_yaml_document=load,
        resolve_workspace_path_ref=resolve,
        locate_flow_root=lambda root: root / ".pf",
    )
    if service_type is access.ResourceResolveService:

        class FixtureReads:
            def project_id(self):
                return project_id(Path("p"))

            def read_snapshot(self, injected):
                return (
                    injected.load()
                    if injected is not None
                    else FixtureSnapshots(paths, load).load()
                )

            def path_ref_resolver(self):
                return lambda reference: resolve(
                    Path("p"), reference, explicit_workplace=str(Path("w"))
                )

        service = access.ResourceResolveService(
            Path("p"), Path("w"), FixtureReads(), snapshots=snapshots
        )
    else:
        service = service_type(
            Path("p"),
            Path("w"),
            core,
            **({"snapshots": snapshots} if snapshots is not None else {}),
        )
    return outcome(lambda: service.resolve(resource_id=resource_id)), events


class FixtureSnapshots:
    """Injected test port for policy traces; never the production default."""

    def __init__(self, paths, load):
        """Use the supplied callbacks to resolve and load the resource snapshot."""
        self.paths, self.read = paths, load

    def load(self, path=None):
        """Load the requested document through the injected snapshot resolver."""
        if path is None:
            path, _ = self.paths(Path("p"))
        return self.read(path)

    def checksum(self, path):
        """Fail if the resource resolution port requests a checksum."""
        raise AssertionError("Policy snapshot reads must not hash")


class MemorySnapshots:
    """Provide resource resolution snapshots and record their use."""

    def __init__(self, document=None):
        """Select the policy document and start recording resolution reads."""
        self.document = DEFAULT_DOCUMENT if document is None else document
        self.calls = []

    def __bool__(self):
        """Exercise an injected resource resolution loader whose truth value is false."""
        return False

    def load(self, path=None):
        """Record the path and return the stored resolution snapshot."""
        self.calls.append(path)
        return self.document

    def checksum(self, path):
        """Fail if resource resolution tries to hash the snapshot."""
        raise AssertionError("Resolve must not hash snapshots")


class ResolveSnapshotTests(unittest.TestCase):
    """Check resource resolution policies, results and failure order."""

    def test_retained_resolver_and_failure_order(self):
        """Preserve resource resolution results and failure order."""
        options: list[dict[str, Any]] = [
            {},
            {"resource_id": None},
            {"resource_id": ""},
            {"resource_id": "absent"},
            {"resource_id": "root"},
            {"resource_id": RESOURCE_ID + "@current"},
            {"resolution_status": "missing"},
            {"resolution_status": "unresolved"},
            {"document": {}},
            {"document": []},
            *({"error": name} for name in ("project_id", "path", "load", "resolve")),
        ]
        for config in options:
            actual = scenario(access.ResourceResolveService, **config)
            if BASELINE:
                self.assertEqual(
                    actual,
                    scenario(BASELINE["ResourceResolveService"], **config),
                    config,
                )
            if "resource_id" in config and not config["resource_id"]:
                self.assertEqual([event[0] for event in actual[1]], ["project_id"])
            if config.get("error") == "project_id":
                self.assertEqual([event[0] for event in actual[1]], ["project_id"])

    def test_selection_order_aliases_and_raw_values(self):
        """Preserve selection order, alias matching and raw snapshot values."""
        record = {
            "id": RESOURCE_ID,
            "path": "first",
            "application": {"marker": "kept"},
            "unknown": [1],
        }
        document = {
            "resolved": {"knowledge_resources": [None, "bad", record]},
            "local_search_resources": [{"id": RESOURCE_ID, "path": "second"}],
            "unknown": True,
        }
        result, _ = scenario(access.ResourceResolveService, document=document)
        self.assertEqual(result[1]["resource"]["reference"], "first")
        if BASELINE:
            self.assertEqual(
                (result, _),
                scenario(BASELINE["ResourceResolveService"], document=document),
            )
        for alias in ("id", "resource_id", "instance_id"):
            doc = {
                "local_search_resources": [
                    {
                        alias: RESOURCE_ID,
                        "path": "local",
                        "package_id": "fixture",
                        "kind": "documentation",
                    }
                ]
            }
            result, _ = scenario(access.ResourceResolveService, document=doc)
            self.assertEqual(
                result[1]["resource"]["application"],
                {"package_id": "fixture", "kind": "documentation"},
            )
            self.assertEqual(result[1]["resource"]["reference"], "local")
        memory = MemorySnapshots(document)
        result, events = scenario(access.ResourceResolveService, snapshots=memory)
        self.assertIs(result[1]["resource"]["application"], record["application"])
        self.assertEqual(memory.calls, [None])
        self.assertFalse(any(event[0] in ("path", "load") for event in events))
        memory.calls.clear()
        for resource_id in ("", None):
            self.assertEqual(
                scenario(
                    access.ResourceResolveService,
                    snapshots=memory,
                    resource_id=resource_id,
                )[0][0],
                "return",
            )
        self.assertFalse(memory.calls)
        self.assertEqual(
            scenario(access.ResourceResolveService, snapshots=MemorySnapshots({}))[0][
                1
            ]["resource"]["status"],
            "denied",
        )

    def test_constructor_factory_without_io(self):
        """Compose the resolver without I/O and enforce keyword-only injection."""
        memory = MemorySnapshots()
        old = composition.build_resource_resolve_service(Path("p"), Path("w"))
        built = composition.build_resource_resolve_service(
            Path("p"), Path("w"), snapshots=memory
        )
        self.assertIs(built.snapshots, memory)
        self.assertEqual(old, built)
        self.assertEqual(repr(old), repr(built))
        self.assertEqual(outcome(lambda: hash(old)), outcome(lambda: hash(built)))
        self.assertEqual(
            old.__match_args__, ("project_root", "workplace_root", "reads")
        )
        field = next(item for item in fields(built) if item.name == "snapshots")
        self.assertTrue(field.kw_only)
        self.assertFalse(field.compare or field.repr)
        constructor: Callable[..., access.ResourceResolveService] = (
            access.ResourceResolveService
        )
        with self.assertRaises(TypeError):
            constructor(Path("p"), Path("w"), old.reads, memory)

    def test_real_yaml_live_reads_and_request_isolation(self):
        """Observe live resource changes with isolated YAML request scopes."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            path = Path(directory) / ".pf/contexts/project-context.snapshot.yaml"
            path.parent.mkdir(parents=True)
            text = "local_search_resources:\n- id: fixture.knowledge:root\n  path: aa\n  application: {marker: aa}\n"
            path.write_text(text, encoding="utf-8")

            service = composition.build_resource_resolve_service(
                Path(directory), Path("w")
            )
            stat = path.stat()
            with request_scope.request_scope() as scope:
                first = service.resolve(resource_id=RESOURCE_ID)["resource"]
                first["application"]["marker"] = "mutated"
                self.assertEqual(
                    service.resolve(resource_id=RESOURCE_ID)["resource"]["application"],
                    {"marker": "aa"},
                )
                path.write_text(text.replace("aa", "bb"), encoding="utf-8")
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(path.stat().st_size, stat.st_size)
                self.assertEqual(
                    service.resolve(resource_id=RESOURCE_ID)["resource"]["reference"],
                    "bb",
                )
                self.assertEqual((scope.loads, scope.parses, scope.hits), (3, 2, 1))
            self.assertIsNone(request_scope._CURRENT.get())
            with request_scope.request_scope() as scope:
                self.assertEqual(
                    service.resolve(resource_id=RESOURCE_ID)["resource"]["reference"],
                    "bb",
                )
                # A new request reloads bytes and reuses the shared parse.
                self.assertEqual((scope.loads, scope.parses, scope.hits), (1, 0, 1))
            path.write_text("marker: [\n", encoding="utf-8")
            with request_scope.request_scope():
                self.assertEqual(
                    service.resolve(resource_id=RESOURCE_ID)["resource"]["status"],
                    "denied",
                )
            self.assertIsNone(request_scope._CURRENT.get())

    def test_mcp_guards_precede_factory(self):
        """Run MCP preflight checks before constructing a resource resolver."""
        sys.path.insert(0, str(ROOT / "tools"))
        from pf_runtime import mcp_server, session_read

        fixture_root = Path(
            self.enterContext(tempfile.TemporaryDirectory(dir=SCRATCH))
        ).resolve()
        project_root = fixture_root / "bound"
        workplace_root = fixture_root / "workplace"
        status = ["fresh"]
        events = []

        def check(root, **kw):
            events.append("check")
            return {"status": status[0]}

        core = SimpleNamespace(
            project_id=lambda root: str(root), project_context_check_result=check
        )
        host = SimpleNamespace(
            resolve_project=lambda reference, core: Path(reference),
            project_for_session=lambda *a: project_root,
        )
        runtime = SimpleNamespace(core=core, host=host)

        def factory(root, workplace):
            events.append("factory")
            return SimpleNamespace(resolve=lambda **kw: kw)

        with patch.object(
            composition, "build_resource_resolve_service", side_effect=factory
        ):
            for arguments, session, reason in [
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
                        "pf.resolve", arguments, workplace_root, session, runtime
                    )
                self.assertEqual(caught.exception.code, reason)
                self.assertFalse(events)
            status[0] = "stale"
            with self.assertRaises(session_read.SessionReadError) as caught:
                mcp_server.tool_result(
                    "pf.resolve",
                    {"project_root": str(project_root), "resource_id": RESOURCE_ID},
                    workplace_root,
                    "s",
                    runtime,
                )
            self.assertEqual(caught.exception.code, "snapshot_not_fresh")
            self.assertEqual(events, ["check"])
            for accepted in ("fresh", "fresh_with_updates"):
                status[0] = accepted
                for resource_id, expected in [
                    ("", None),
                    (RESOURCE_ID, RESOURCE_ID),
                    (42, "42"),
                ]:
                    events.clear()
                    result = mcp_server.tool_result(
                        "pf.resolve",
                        {"project_root": str(project_root), "resource_id": resource_id},
                        workplace_root,
                        "s",
                        runtime,
                    )
                    self.assertEqual(result, {"resource_id": expected})
                    self.assertEqual(events, ["check", "factory"])
        self.assertIsNone(request_scope._CURRENT.get())

    def test_host_keeps_shared_constructor_payload(self):
        """Preserve the shared constructor payload across Host composition."""
        sys.path.insert(0, str(ROOT / "tools"))
        from pf_runtime import host as pf_host

        reads: list[Path] = []

        def load(path: Path) -> dict[str, Any]:
            reads.append(path)
            return copy.deepcopy(DEFAULT_DOCUMENT)

        core = SimpleNamespace(
            project_id=lambda root: "fixture",
            project_context_snapshot_paths=lambda root: (
                Path("snapshot.yaml"),
                Path("snapshot.md"),
            ),
            load_yaml_document=load,
            resolve_workspace_path_ref=lambda *a, **kw: {
                "status": "resolved",
                "path": "fixture-root",
            },
        )
        injected = FixtureSnapshots(
            core.project_context_snapshot_paths, core.load_yaml_document
        )

        class FixtureReads:
            def project_id(self):
                return "fixture"

            def read_snapshot(self, snapshots):
                return snapshots.load()

            def path_ref_resolver(self):
                return lambda reference: {"status": "resolved", "path": "fixture-root"}

        with (
            patch.object(pf_host, "project_for_session", return_value=Path("bound")),
            patch.object(pf_host, "route_project", return_value={"id": "fixture"}),
            patch.object(
                composition,
                "build_resource_resolve_service",
                side_effect=lambda project, workplace: access.ResourceResolveService(
                    project, workplace, FixtureReads(), snapshots=injected
                ),
            ),
        ):

            def call():
                return pf_host.resolve_payload(
                    Path("w"), core, session="s", resource_id=RESOURCE_ID
                )

            actual = call()
            self.assertEqual(
                actual["resource"]["navigation"], "private_runtime_authorized"
            )
            self.assertEqual(len(reads), 1)
            if BASELINE:
                with patch.object(
                    composition,
                    "build_resource_resolve_service",
                    side_effect=lambda project, workplace: BASELINE[
                        "ResourceResolveService"
                    ](project, workplace, core),
                ):
                    self.assertEqual(call(), actual)
            reads.clear()
            self.assertNotIn(
                "resource", pf_host.resolve_payload(Path("w"), core, session="s")
            )
            self.assertFalse(reads)
        with patch.object(
            pf_host, "project_for_session", side_effect=ValueError("binding-denied")
        ):
            with self.assertRaises(ValueError):
                pf_host.resolve_payload(
                    Path("w"), core, session="s", resource_id=RESOURCE_ID
                )
            self.assertFalse(reads)

    def test_package_without_cli(self):
        """Run the resource resolver from a package with no CLI."""
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            shutil.copytree(
                ROOT / "src/processforge_core",
                root / "processforge_core",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            code = "from pathlib import Path; from processforge_core.composition import build_resource_resolve_service; assert build_resource_resolve_service(Path('p'),Path('w')).resolve() == {'schema_version':1,'kind':'pf.resolve','scope':'project_context','project':{'id':'p','root':'p'}}"
            # Check the disposable package with the current interpreter and a controlled script.
            result = subprocess.run(  # nosec B603
                [sys.executable, "-B", "-c", code],
                cwd=root,
                capture_output=True,
                text=True,
                env=dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1"),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def main() -> int:
    """Run the snapshot fixtures with a disposable consumer working directory."""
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
    scratch_root = args.scratch_root.resolve() if args.scratch_root else None
    if scratch_root is not None:
        scratch_root.mkdir(parents=True, exist_ok=True)
    # Relative fixture paths such as the Workplace belong to the consumer,
    # even when the release runner starts inside a protected Core.
    with tempfile.TemporaryDirectory(dir=scratch_root) as directory, chdir(directory):
        SCRATCH = Path(directory)
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ResolveSnapshotTests)
        return (
            0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
        )


if __name__ == "__main__":
    raise SystemExit(main())
