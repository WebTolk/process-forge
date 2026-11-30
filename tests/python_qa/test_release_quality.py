"""Exercise source quality outcome and evidence for all registered checks."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TOOL_SOURCES = ROOT / "tools/python-qa"
SPEC = importlib.util.spec_from_file_location(
    "processforge_release_quality", TOOL_SOURCES / "release.py"
)
assert SPEC is not None and SPEC.loader is not None
release_quality = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(TOOL_SOURCES), *sys.path]):
    SPEC.loader.exec_module(release_quality)


class ReleaseQualityTests(unittest.TestCase):
    """Check reporting and failure behavior independently from installed tools."""

    def setUp(self) -> None:
        """Build an isolated directory with the source checkout markers."""
        scratch = ROOT / ".pf/tmp/release-qa-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        (self.source / ".git").touch()
        (self.source / "tests").mkdir()

    def _qualify(
        self, *, step_result: str, final_status: str = ""
    ) -> tuple[int, dict[str, Any]]:
        def check(
            _runner: Any,
            _root: Path,
            directory: Path,
            operation: str,
            *_arguments: Any,
        ) -> dict[str, object]:
            if operation == "versions":
                (directory / "versions.log").write_text(
                    '{"tools":{"ruff":"example"}}', encoding="utf-8"
                )
            status = step_result if operation == "lint" else "passed"
            code = {"passed": 0, "failed": 1, "unavailable": None}[status]
            return {"status": status, "exit_code": code, "log": operation + ".log"}

        with (
            patch.object(
                release_quality,
                "_git",
                side_effect=["commit", "tree", "", "commit", final_status],
            ),
            patch.object(release_quality, "_check", side_effect=check) as tool,
        ):
            code = release_quality.run(self.source, self.source / "registered")
        report_file = next(
            (self.source / ".pf/tmp/release-source-quality").glob(
                "source-*/report.json"
            )
        )
        data = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual(tool.call_count, 8)
        self.assertEqual(
            set(data["checks"]),
            {
                "versions",
                "lint",
                "format",
                "docstrings",
                "typecheck",
                "security",
                "audit",
                "test",
            },
        )
        self.assertEqual(
            (data["source_commit"], data["source_tree"]), ("commit", "tree")
        )
        return code, data

    def test_unavailable_tool_blocks_acceptance_and_other_checks_run(self) -> None:
        """Keep later results when one tool cannot start."""
        code, report = self._qualify(step_result="unavailable")
        self.assertEqual(code, 1)
        self.assertEqual(report["result"], "failed")
        self.assertIsNone(report["checks"]["lint"]["exit_code"])
        self.assertEqual(report["checks"]["test"]["status"], "passed")

    def test_failed_tool_blocks_acceptance(self) -> None:
        """Preserve the tool exit code in the failing report."""
        code, report = self._qualify(step_result="failed")
        self.assertEqual(code, 1)
        self.assertEqual(report["checks"]["lint"]["exit_code"], 1)

    def test_source_change_blocks_acceptance(self) -> None:
        """Reject quality evidence if the source changes during the run."""
        code, report = self._qualify(step_result="passed", final_status=" M VERSION")
        self.assertEqual(code, 1)
        self.assertFalse(report["source_unchanged"])

    def test_complete_clean_result_passes(self) -> None:
        """Accept a clean tree once every check has passed."""
        code, report = self._qualify(step_result="passed")
        self.assertEqual(code, 0)
        self.assertEqual(report["result"], "passed")

    def test_pytest_evidence_distinguishes_platform_and_unqualified_skips(self) -> None:
        """Keep skipped applicable tests distinct from complementary platform cases."""
        (self.source / "pytest.xml").write_text(
            """<testsuites><testsuite>
            <testcase classname="tests.runtime.test_switch" name="test_success"/>
            <testcase classname="tests.runtime.test_switch" name="test_linux">
                <skipped type="pytest.skip" message="Linux procfs identity"/>
            </testcase>
            <testcase classname="tests.runtime.test_switch" name="test_required[data]">
                <skipped type="pytest.skip" message="missing fixture"/>
            </testcase>
            </testsuite></testsuites>""",
            encoding="utf-8",
        )
        (self.source / "coverage.json").write_text(
            '{"meta":{"branch_coverage":true},"totals":{"num_branches":31}}',
            encoding="utf-8",
        )
        with patch.object(release_quality, "system", return_value="Windows"):
            evidence = release_quality._test_evidence(self.source)
        self.assertEqual(evidence["passed"], 1)
        self.assertEqual(evidence["inapplicable"], 1)
        self.assertEqual(evidence["unqualified_skips"], 1)
        self.assertEqual(
            evidence["unqualified_test_ids"],
            ["tests.runtime.test_switch::test_required"],
        )
        self.assertEqual(evidence["coverage"]["num_branches"], 31)

    def test_audit_includes_all_visible_distribution_locations(self) -> None:
        """Pass each discovered project dependency location to the audit."""
        locations = [str(self.source / "project"), str(self.source / "base")]
        with patch.object(
            release_quality.subprocess,
            "check_output",
            return_value=json.dumps(locations),
        ) as command:
            arguments = release_quality._audit_paths(self.source, {})
        self.assertEqual(arguments, ("--path", locations[0], "--path", locations[1]))
        self.assertEqual(command.call_args.args[0][0], sys.executable)
