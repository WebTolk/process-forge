#!/usr/bin/env python3
"""Characterize the current-work reader and its explicit dependency composition."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from processforge_core.common import yaml_io
from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.work.records import CurrentWorkService

ROOT = Path(__file__).resolve().parents[1]


class FakeDocuments(YamlDocumentReader):
    """Record document reads while using the real YAML parser."""

    def __init__(self):
        """Initialize the native YAML reader and an empty call trace."""
        super().__init__(yaml_io._parse_simple_yaml)
        self.calls = []

    def load(self, path: Path) -> dict:
        """Record the requested path and read its real document."""
        self.calls.append(path)
        return super().load(path)


class Fixture(unittest.TestCase):
    """Provide a disposable project and current Work reader."""

    def setUp(self):
        """Create an isolated project with an instrumented document reader."""
        self.temp = tempfile.TemporaryDirectory(prefix="pf-read-composition-")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.documents = FakeDocuments()
        self.service = CurrentWorkService(self.project, self.documents)

    def document(self, relative: str, data: object) -> Path:
        """Write a fixture document at a path relative to the project flow root."""
        path = self.project / ".pf" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_document(self, run_id="r1", **extra):
        """Write a Run document with the requested identifier and fixture fields."""
        return self.document(
            f"runs/{run_id}/run.yaml", {"id": run_id, "status": "in_progress", **extra}
        )


class CurrentWorkCharacterization(Fixture):
    """Characterize public Work reads using disposable project documents."""

    def test_no_legacy_module_import(self):
        """Keep Work reads independent of the legacy ProcessForge module."""
        self.assertNotIn("processforge", sys.modules)
        self.assertNotIn("processforge_core._legacy_processforge", sys.modules)

    def test_missing_root(self):
        """Return an empty Work projection for a missing project root."""
        self.assertEqual(
            self.service.summary(),
            {
                "governed": False,
                "active_runs": [],
                "active_work": [],
                "recommendation": "start_work",
            },
        )

    def test_live_sorted_runs(self):
        """Read current Runs from disk in stable sorted order."""
        self.run_document("z")
        self.run_document("a")
        self.assertEqual([r["run_id"] for r in self.service.items()], ["a", "z"])

    def test_run_id_fallback(self):
        """Use the directory name when the Run document omits an identifier."""
        self.document("runs/directory-id/run.yaml", {"status": "in_progress"})
        self.assertEqual(self.service.items()[0]["run_id"], "directory-id")

    def test_missing_assignment_fallback(self):
        """Use the Run objective when the selected assignment is missing."""
        self.run_document(tasks=[{"id": "t1", "status": "open"}], objective="from run")
        (row,) = self.service.items()
        self.assertEqual(
            (row["assignment_id"], row["objective"], row["status"]),
            ("t1", "from run", "open"),
        )

    def test_assignment_wins_and_same_run_compacted(self):
        """Prefer assignment details and compact multiple items from one Run."""
        self.run_document(tasks=[{"id": "t1"}, {"id": "t2"}], objective="from run")
        for task in ("t1", "t2"):
            self.document(
                f"assignments/{task}.yaml",
                {"id": task, "status": "open", "objective": "from assignment"},
            )
        summary = self.service.summary()
        self.assertEqual(len(summary["active_work"]), 2)
        self.assertEqual(len(summary["active_runs"]), 1)
        self.assertEqual(summary["active_work"][0]["objective"], "from assignment")

    def test_first_assignment_placeholder(self):
        """Use the first assignment as a placeholder when appropriate."""
        self.document(
            "assignments/first-assignment.yaml",
            {"id": "first-assignment", "status": "open", "objective": "bootstrap"},
        )
        self.assertTrue(self.service.items()[0]["bootstrap_placeholder"])
        self.assertFalse(self.service.summary()["governed"])

    def test_objective_placeholder(self):
        """Keep the objective as a placeholder when no assignment can supply it."""
        self.run_document(
            tasks=[{"id": "t1"}],
            objective="Verify ProcessForge project onboarding checks",
        )
        self.assertEqual(self.service.active_items(), [])

    def test_objective_matching_and_history(self):
        """Match normalized objectives and preserve the prior Work history."""
        self.run_document("a", objective="Same  Objective")
        self.run_document("b", status="completed", objective="same objective")
        result = self.service.find_by_objective(" SAME\nOBJECTIVE ")
        self.assertEqual(result["active"]["run_id"], "a")
        self.assertEqual(result["historical"][0]["run_id"], "b")

    def test_non_mapping_task_ignored(self):
        """Ignore non-mapping entries in the Run task list."""
        self.run_document(tasks=[None, "bad", 123])
        self.assertEqual(self.service.items(), [])

    def test_invalid_yaml_preserves_read_behavior(self):
        """Preserve Work read behavior for invalid YAML."""
        path = self.run_document()
        path.write_text("key: [", encoding="utf-8")
        self.assertIn("__yaml_error__", self.documents.load(path))
        self.assertEqual(self.service.items()[0]["run_id"], "r1")

    def test_scalar_yaml(self):
        """Handle a YAML sequence in place of a Run mapping."""
        self.document("runs/r1/run.yaml", [1, 2])
        self.assertEqual(self.service.items()[0]["state"], "other")

    def test_no_shared_cache_between_calls(self):
        """Read changes to the Run document on the next request."""
        path = self.run_document()
        self.assertTrue(self.service.summary()["governed"])
        path.write_text(
            json.dumps({"id": "r1", "status": "completed"}), encoding="utf-8"
        )
        self.assertFalse(self.service.summary()["governed"])

    def test_existing_facade_parity(self):
        """Match the current Work projection through the existing factory."""
        self.run_document()
        from processforge_core.composition import build_current_work_service

        self.assertEqual(
            build_current_work_service(
                self.project, documents=self.documents
            ).summary(),
            self.service.summary(),
        )


class CompositionTests(Fixture):
    """Check dependency injection and independent Work composition."""

    def setUp(self):
        """Bind the real composition factory to the disposable test project."""
        super().setUp()
        from processforge_core.composition import build_current_work_service

        self.build = build_current_work_service

    def test_factory_has_no_io_and_injects_exact_port(self):
        """Inject the exact reader without making a document read during composition."""
        service = self.build(self.project, documents=self.documents)
        self.assertEqual(self.documents.calls, [])
        self.assertIs(service.documents, self.documents)
        self.assertEqual(service.summary(), self.service.summary())
        self.assertNotIn("processforge", sys.modules)

    def test_independent_instances(self):
        """Keep independently composed readers and their dependencies distinct."""
        first = self.build(self.project, documents=self.documents)
        other = FakeDocuments()
        second = self.build(self.project, documents=other)
        self.assertIsNot(first, second)
        self.assertIs(second.documents, other)

    def test_default_core_documents_are_live_and_preserve_parser_errors(self):
        """Read current Core documents and retain YAML parser errors."""
        service = self.build(self.project)
        path = self.run_document()
        self.assertTrue(service.summary()["governed"])
        path.write_text("key: [", encoding="utf-8")
        self.assertIn("__yaml_error__", service.documents.load(path))
        path.unlink()
        self.assertFalse(service.summary()["governed"])

    def test_bootstrap_additive_method_and_fields(self):
        """Preserve the Runtime bootstrap fields and additive Work factory."""
        from processforge_core.bootstrap import RuntimeBootstrap

        module = ModuleType("fake_legacy")

        def denied(*args):
            raise AssertionError("Work reader must not call legacy Core")

        module.__dict__.update(locate_flow_root=denied, load_yaml_document=denied)
        runtime = RuntimeBootstrap(
            self.project, module, ModuleType("host"), ModuleType("service")
        )
        self.assertEqual(
            [f.name for f in fields(runtime)], ["repo_root", "core", "host", "service"]
        )
        self.assertEqual(
            runtime.current_work_service(self.project).summary(), self.service.summary()
        )
        self.assertIs(runtime.core, module)
        self.assertNotIn("processforge", sys.modules)

    def test_default_record_reader_owns_core_documents(self):
        """Use Core-owned document and flow-root dependencies by default."""
        from processforge_core.work.records import YamlWorkRecordReader

        reader = YamlWorkRecordReader(self.project)
        self.assertEqual(reader.flow_root, self.project / ".pf")
        self.assertIsInstance(reader.documents, YamlDocumentReader)
        self.assertNotIn("core", {f.name for f in fields(reader)})

    def test_installed_shaped_package_without_cli(self):
        """Read Work using an installed-shaped Core package without the CLI."""
        self.run_document("copied")
        target = self.project / "installed" / "src" / "processforge_core"
        shutil.copytree(
            ROOT / "src" / "processforge_core",
            target,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        script = "\n".join(
            [
                "import sys",
                f"sys.path.insert(0, {str(target.parent)!r})",
                "from pathlib import Path",
                "from processforge_core.composition import build_current_work_service",
                f"service = build_current_work_service(Path({str(self.project)!r}))",
                "assert service.summary()['governed']",
                "assert service.summary()['active_work'][0]['run_id'] == 'copied'",
                "assert 'processforge' not in sys.modules",
                "assert 'pf_runtime.host' not in sys.modules",
            ]
        )
        # Check the disposable package with the current interpreter and a controlled script.
        completed = subprocess.run(  # nosec B603
            [sys.executable, "-I", "-B", "-c", script],
            cwd=target.parent,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


def main() -> int:
    """Select and run the installed-shaped Work composition checks."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--characterize-only", action="store_true")
    args = parser.parse_args()
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromTestCase(CurrentWorkCharacterization)
    if not args.characterize_only:
        suite.addTests(loader.loadTestsFromTestCase(CompositionTests))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
