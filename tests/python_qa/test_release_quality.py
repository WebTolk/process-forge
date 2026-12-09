"""Exercise source quality outcome and evidence for all registered checks."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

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
        self,
        *,
        step_result: str,
        final_status: str = "",
        test_result: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        def check(
            _runner: Any,
            _root: Path,
            directory: Path,
            operation: str,
            _arguments: tuple[str, ...],
            environment: dict[str, str],
        ) -> dict[str, object]:
            if operation == "test":
                compact_root = Path(environment["PF_COMPACT_TEST_ROOT"])
                self.assertTrue(compact_root.is_dir())
                self.assertEqual(compact_root.parent, directory)
                if test_result is not None:
                    return test_result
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
            <testcase classname="tests.runtime.test_switch" name="test_history[fixture]">
                <failure>private detail</failure>
            </testcase>
            <testcase classname="tests.runtime.test_switch" name="test_enrollment (fixture='private')">
                <error>private detail</error>
            </testcase>
            <testcase classname="tests.runtime.test_switch" name="test_linux">
                <skipped type="pytest.skip" message="Linux procfs identity"/>
            </testcase>
            <testcase classname="tests.runtime.test_switch" name="test_required[data]">
                <skipped type="pytest.skip" message="missing fixture"/>
            </testcase>
            </testsuite></testsuites>""",
            encoding="utf-8",
        )
        (self.source / "pytest-native.xml").write_text(
            '<testsuites><testsuite><testcase classname="tests.native_control.test_release_reports" '
            'name="test_exact_outputs"><error/></testcase></testsuite></testsuites>',
            encoding="utf-8",
        )
        (self.source / "coverage.json").write_text(
            '{"meta":{"branch_coverage":true},"totals":{"num_branches":31}}',
            encoding="utf-8",
        )
        with patch.object(release_quality, "system", return_value="Windows"):
            evidence = release_quality._test_evidence(self.source)
        self.assertEqual(evidence["passed"], 1)
        self.assertEqual(evidence["failures"], 1)
        self.assertEqual(evidence["errors"], 2)
        self.assertEqual(
            evidence["failed_test_ids"], ["tests.runtime.test_switch::test_history"]
        )
        self.assertEqual(
            evidence["error_test_ids"],
            [
                "tests.native_control.test_release_reports::test_exact_outputs",
                "tests.runtime.test_switch::test_enrollment",
            ],
        )
        self.assertEqual(evidence["inapplicable"], 1)
        self.assertEqual(evidence["unqualified_skips"], 1)
        self.assertEqual(
            evidence["unqualified_test_ids"],
            ["tests.runtime.test_switch::test_required"],
        )
        self.assertEqual(evidence["coverage"]["num_branches"], 31)

    def test_release_native_cases_are_inapplicable_on_the_other_platform(self) -> None:
        """Only exempt a platform-specific case on the complementary system."""
        (self.source / "pytest.xml").write_text(
            """<testsuites><testsuite>
            <testcase classname="tests.maintenance.test_file_update"
                      name="test_channel_apply_timeout_stops_writer_before_resume[previous-boot]">
                <skipped type="pytest.skip" message="Linux boot identity"/>
            </testcase>
            <testcase classname="tests.execution_migration.test_project_event_publication"
                      name="test_windows_consumed_staging_name_is_never_unlinked">
                <skipped type="pytest.skip" message="Windows move consumes the staging name"/>
            </testcase>
            </testsuite></testsuites>""",
            encoding="utf-8",
        )
        (self.source / "pytest-native.xml").write_text(
            "<testsuites/>", encoding="utf-8"
        )
        (self.source / "coverage.json").write_text(
            '{"meta":{"branch_coverage":true},"totals":{}}',
            encoding="utf-8",
        )
        for system_name, applicable_test_id in (
            (
                "Linux",
                "tests.maintenance.test_file_update::"
                "test_channel_apply_timeout_stops_writer_before_resume",
            ),
            (
                "Windows",
                "tests.execution_migration.test_project_event_publication::"
                "test_windows_consumed_staging_name_is_never_unlinked",
            ),
        ):
            with self.subTest(system=system_name):
                with patch.object(release_quality, "system", return_value=system_name):
                    evidence = release_quality._test_evidence(self.source)
                self.assertEqual(evidence["inapplicable"], 1)
                self.assertEqual(evidence["unqualified_skips"], 1)
                self.assertEqual(evidence["unqualified_test_ids"], [applicable_test_id])

    def test_applicable_boot_variant_skip_blocks_release_quality(self) -> None:
        """A Linux-only reason only applies to the previous boot case on Windows."""
        (self.source / "pytest.xml").write_text(
            """<testsuites><testsuite>
            <testcase classname="tests.maintenance.test_file_update" name="test_control"/>
            <testcase classname="tests.maintenance.test_file_update"
                      name="test_channel_apply_timeout_stops_writer_before_resume[previous-boot]">
                <skipped type="pytest.skip" message="Linux boot identity"/>
            </testcase>
            <testcase classname="tests.maintenance.test_file_update"
                      name="test_channel_apply_timeout_stops_writer_before_resume[confirmed]">
                <skipped type="pytest.skip" message="Linux boot identity"/>
            </testcase>
            </testsuite></testsuites>""",
            encoding="utf-8",
        )
        (self.source / "pytest-native.xml").write_text(
            "<testsuites/>", encoding="utf-8"
        )
        (self.source / "coverage.json").write_text(
            '{"meta":{"branch_coverage":true},"totals":{}}',
            encoding="utf-8",
        )
        runner = Mock()
        runner.plan.return_value.command = ("python", "-m", "pytest")
        runner.plan.return_value.directory = self.source
        runner.plan.return_value.environment = {}
        with (
            patch.object(release_quality, "system", return_value="Windows"),
            patch.object(
                release_quality.subprocess, "run", return_value=CompletedProcess([], 0)
            ),
        ):
            result = release_quality._check(
                runner, self.source, self.source, "test", ("--cov-branch",), {}
            )
        self.assertEqual(result["evidence"]["inapplicable"], 1)
        self.assertEqual(result["evidence"]["unqualified_skips"], 1)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["status"], "incomplete")
        code, report = self._qualify(step_result="passed", test_result=result)
        self.assertEqual(code, 1)
        self.assertEqual(report["result"], "failed")

    def test_cold_start_suites_run_once_even_if_the_main_tests_fail(self) -> None:
        """Exercise both registered pytest invocations and preserve the first failure."""
        runner = Mock()
        runner.plan.return_value.command = ("python", "-m", "pytest")
        runner.plan.return_value.directory = self.source
        runner.plan.return_value.environment = {}
        with (
            patch.object(release_quality, "_evidence", return_value={}),
            patch.object(
                release_quality.subprocess,
                "run",
                side_effect=[CompletedProcess([], 1), CompletedProcess([], 0)],
            ),
        ):
            result = release_quality._check(
                runner, self.source, self.source, "test", ("--cov-branch",), {}
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        main, cold = (call.args[2] for call in runner.plan.call_args_list)
        excluded = {
            arg.removeprefix("--ignore=") for arg in main if arg.startswith("--ignore=")
        }
        self.assertEqual(excluded, {path for path in cold if path.startswith("tests/")})
        self.assertIn("tests", main)
        self.assertNotIn("--cov-append", main)
        self.assertIn("--cov-append", cold)
        self.assertIn(f"--junitxml={self.source / 'pytest-native.xml'}", cold)

    def test_audit_includes_all_visible_distribution_locations(self) -> None:
        """Detect a package visible only after pytest's shared site initialization."""
        shared_site = self.source / "shared-site"
        dist = shared_site / "pf_qa_audit_probe-1.0.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: pf-qa-audit-probe\nVersion: 1.0\n",
            encoding="utf-8",
        )
        runner = release_quality.QualityRunner(self.source)
        with patch.object(
            runner, "interpreter_info", return_value={"site": str(shared_site)}
        ):
            arguments, names = release_quality._audit_inventory(runner, self.source, {})
        self.assertIn(str(shared_site), arguments)
        self.assertEqual(names["pf-qa-audit-probe"], "1.0")

        log = self.source / "audit.log"
        log.write_text('{"dependencies":[]}', encoding="utf-8")
        evidence = release_quality._evidence(
            "audit", self.source, log, {"pf-qa-audit-probe": "1.0"}
        )
        self.assertEqual(evidence["missing_dependencies"], 1)

        log.write_text(
            '{"dependencies":[{"name":"pf_qa_audit_probe","version":"0.9"}]}',
            encoding="utf-8",
        )
        evidence = release_quality._evidence(
            "audit", self.source, log, {"pf-qa-audit-probe": "1.0"}
        )
        self.assertEqual(evidence["missing_dependencies"], 1)

        log.write_text(
            '{"dependencies":[{"name":"pf_qa_audit_probe","version":"1.0"}]}',
            encoding="utf-8",
        )
        evidence = release_quality._evidence(
            "audit", self.source, log, {"pf-qa-audit-probe": "1.0"}
        )
        self.assertEqual(evidence["missing_dependencies"], 0)
