"""Exercise source quality outcome and evidence for all registered checks."""

from __future__ import annotations

import hashlib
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

    def _bandit_review_fixture(self) -> tuple[Path, dict[str, Any]]:
        transform = self.source / "src/frozen.py"
        transform.parent.mkdir()
        transform.write_bytes(b"SCHEMA = 1\n")
        relative = transform.relative_to(self.source).as_posix()
        digest = "sha256:" + hashlib.sha256(transform.read_bytes()).hexdigest()

        descriptor = self.source / "schemas/storage-migration-v1.json"
        descriptor.parent.mkdir()
        descriptor.write_text(
            json.dumps(
                {"transform_files": [{"relative_path": relative, "sha256": digest}]}
            ),
            encoding="utf-8",
        )
        review = self.source / "tools/python-qa/frozen-transform-bandit.json"
        review.parent.mkdir(parents=True)
        review.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [
                        {
                            "path": relative,
                            "sha256": digest,
                            "reason": "The reviewed query uses fixed SQL fragments.",
                            "findings": [
                                {
                                    "rule": "B608",
                                    "line": 1,
                                    "column": 4,
                                    "severity": "MEDIUM",
                                    "confidence": "LOW",
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return transform, {
            "filename": relative.replace("/", "\\"),
            "test_id": "B608",
            "line_number": 1,
            "col_offset": 4,
            "issue_severity": "MEDIUM",
            "issue_confidence": "LOW",
        }

    def _security_check(
        self,
        findings: list[dict[str, Any]],
        *,
        exit_code: int = 1,
        errors: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return self._check_json(
            "security",
            {
                "results": findings,
                "errors": errors,
                "metrics": {"_totals": {"SEVERITY.MEDIUM": len(findings)}},
            },
            exit_code,
        )

    def _check_json(
        self, operation: str, diagnostic_output: object, exit_code: int
    ) -> dict[str, Any]:
        return self._check_output(operation, json.dumps(diagnostic_output), exit_code)

    def _check_output(
        self, operation: str, diagnostic_output: str, exit_code: int
    ) -> dict[str, Any]:
        runner = Mock()
        runner.plan.return_value = Mock(
            command=(operation,), directory=self.source, environment={}
        )

        def scan(command, *, stdout, **_kwargs):
            stdout.write(diagnostic_output.encode("utf-8"))
            return CompletedProcess(command, exit_code)

        with patch.object(release_quality.subprocess, "run", side_effect=scan):
            return release_quality._check(
                runner, self.source, self.source, operation, (), {}
            )

    def test_security_accepts_one_exact_frozen_transform_finding(self) -> None:
        """Retain the scanner result and the exact reviewed finding in evidence."""
        _, finding = self._bandit_review_fixture()
        result = self._security_check([finding])
        self.assertEqual((result["status"], result["exit_code"]), ("passed", 1))
        evidence = result["evidence"]
        self.assertEqual(evidence["severity"]["SEVERITY.MEDIUM"], 1)
        self.assertEqual(evidence["remaining_findings"], 0)
        self.assertEqual(evidence["approved_findings"][0]["path"], "src/frozen.py")

    def test_security_rejects_unreviewed_or_repeated_findings(self) -> None:
        """Require one reviewed path, position, rule, severity and confidence."""
        _, finding = self._bandit_review_fixture()
        for change in (
            {"filename": "src/other.py"},
            {"line_number": 2},
            {"col_offset": 5},
            {"test_id": "B102"},
            {"issue_severity": "HIGH"},
            {"issue_confidence": "MEDIUM"},
            {},
        ):
            with self.subTest(change=change):
                result = self._security_check([finding, {**finding, **change}])
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["evidence"]["remaining_findings"], 1)

    def test_security_requires_the_published_transform_bytes(self) -> None:
        """Reject approval when the source bytes differ from the published hash."""
        transform, finding = self._bandit_review_fixture()
        transform.write_bytes(b"SCHEMA = 2\n")
        result = self._security_check([finding])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def test_security_requires_exact_windows_admission_binding(self) -> None:
        """Accept only the reviewed historical command with its verified v3 binding."""
        _, finding = self._bandit_review_fixture()
        relative = "src/processforge_core/runtime/execution_admission.py"
        adapter = "src/processforge_core/runtime/windows_admission.py"
        files = []
        for name in (
            "src/processforge_core/runtime/__init__.py",
            relative,
            adapter,
            "src/processforge_core/common/windows_system.py",
        ):
            source = self.source / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"# reviewed fixture\n")
            files.append(
                {
                    "relative_path": name,
                    "sha256": "sha256:"
                    + hashlib.sha256(source.read_bytes()).hexdigest(),
                }
            )
        predecessor = self.source / "schemas/project-event-migration-v2.json"
        predecessor.write_bytes(b'{"transform_files":[]}')
        descriptor = predecessor.with_name("project-event-migration-v3.json")
        canonical = json.dumps(files, sort_keys=True, separators=(",", ":"))
        manifest = {
            "migration_id": "r02-project-events-v2",
            "descriptor_version": 3,
            "legacy_descriptor_checksum": "sha256:"
            + hashlib.sha256(predecessor.read_bytes()).hexdigest(),
            "transform_files": files,
            "transform_checksum": "sha256:"
            + hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        }
        descriptor.write_text(json.dumps(manifest), encoding="utf-8")
        review_file = self.source / "tools/python-qa/frozen-transform-bandit.json"
        review = json.loads(review_file.read_bytes())
        review["windows_admission"] = {
            "descriptor_sha256": "sha256:"
            + hashlib.sha256(descriptor.read_bytes()).hexdigest(),
            "reason": "The bound Windows runner uses the system executable.",
            "findings": [
                {
                    "rule": "B607",
                    "line": 112,
                    "column": 21,
                    "severity": "LOW",
                    "confidence": "HIGH",
                }
            ],
        }
        review_file.write_text(json.dumps(review), encoding="utf-8")
        historical = {
            **finding,
            "filename": relative,
            "line_number": 112,
            "col_offset": 21,
            "test_id": "B607",
            "issue_severity": "LOW",
            "issue_confidence": "HIGH",
        }
        self.assertEqual(self._security_check([historical])["status"], "passed")
        self.assertEqual(
            self._security_check([{**historical, "line_number": 113}])["status"],
            "failed",
        )
        (self.source / adapter).write_bytes(b"# changed binding\n")
        result = self._security_check([historical])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def test_security_requires_the_digest_in_the_published_descriptor(self) -> None:
        """Bind the approval to the published transform inventory as well as the file."""
        _, finding = self._bandit_review_fixture()
        published = self.source / "schemas/storage-migration-v1.json"
        published.write_text('{"transform_files":[]}', encoding="utf-8")
        result = self._security_check([finding])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def test_security_review_cannot_accept_a_scanner_error(self) -> None:
        """Preserve scan errors and unexpected tool exit codes."""
        _, finding = self._bandit_review_fixture()
        self.assertEqual(
            self._security_check([finding], errors=("scan error",))["status"],
            "incomplete",
        )
        self.assertEqual(
            self._security_check([finding], exit_code=2)["status"], "failed"
        )

    def _frozen_transform_fixture(self) -> tuple[Path, str]:
        transform = self.source / "src/frozen.py"
        transform.parent.mkdir()
        transform.write_bytes(b"def transform():\n    return 'legacy'\n")
        relative = transform.relative_to(self.source).as_posix()
        digest = "sha256:" + hashlib.sha256(transform.read_bytes()).hexdigest()

        schema = self.source / "schemas"
        schema.mkdir()
        for descriptor, files in (
            ("execution-migration-v1.json", []),
            (
                "project-event-migration-v2.json",
                [{"relative_path": relative, "sha256": digest}],
            ),
            ("storage-migration-v1.json", []),
        ):
            (schema / descriptor).write_text(
                json.dumps({"transform_files": files}), encoding="utf-8"
            )
        return transform, digest

    def _docstring_review_fixture(self) -> tuple[Path, dict[str, Any]]:
        transform, digest = self._frozen_transform_fixture()
        relative = transform.relative_to(self.source).as_posix()
        review = self.source / "tools/python-qa/frozen-transform-docstrings.json"
        review.parent.mkdir(parents=True)
        review.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [
                        {
                            "path": relative,
                            "sha256": digest,
                            "reason": "The project event migration pins this transform.",
                            "findings": [{"rule": "D103", "line": 1, "column": 5}],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return transform, {
            "filename": str(transform),
            "code": "D103",
            "location": {"row": 1, "column": 5},
        }

    def test_docstrings_accepts_only_the_reviewed_finding(self) -> None:
        """Preserve Ruff diagnostics while accepting a reviewed historical file."""
        _, finding = self._docstring_review_fixture()
        result = self._check_json("docstrings", [finding], 1)
        self.assertEqual((result["status"], result["exit_code"]), ("passed", 1))
        evidence = result["evidence"]
        self.assertEqual(evidence["rules"], {"D103": 1})
        self.assertEqual(evidence["remaining_findings"], 0)
        self.assertEqual(evidence["approved_findings"][0]["path"], "src/frozen.py")

    def test_docstrings_rejects_unreviewed_or_repeated_findings(self) -> None:
        """Keep distinct rules, positions, paths and duplicates in the gate total."""
        _, finding = self._docstring_review_fixture()
        for change in (
            {"filename": str(self.source / "src/other.py")},
            {"location": {"row": 2, "column": 5}},
            {"location": {"row": 1, "column": 6}},
            {"code": "D102"},
            {},
        ):
            with self.subTest(change=change):
                result = self._check_json(
                    "docstrings", [finding, {**finding, **change}], 1
                )
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["evidence"]["remaining_findings"], 1)

    def test_docstrings_requires_the_published_transform_bytes(self) -> None:
        """Invalidate the review if the transform's actual bytes change."""
        transform, finding = self._docstring_review_fixture()
        transform.write_bytes(b"def transform():\n    return 'different'\n")
        result = self._check_json("docstrings", [finding], 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def test_docstrings_requires_the_digest_in_a_published_descriptor(self) -> None:
        """Require a descriptor pin in addition to the file hash in the review."""
        _, finding = self._docstring_review_fixture()
        descriptor = self.source / "schemas/project-event-migration-v2.json"
        descriptor.write_text('{"transform_files":[]}', encoding="utf-8")
        result = self._check_json("docstrings", [finding], 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def test_docstrings_review_preserves_tool_errors(self) -> None:
        """Preserve Ruff's error exit even when the reported finding matches."""
        _, finding = self._docstring_review_fixture()
        self.assertEqual(
            self._check_json("docstrings", [finding], 2)["status"], "failed"
        )

    def _typecheck_review_fixture(self) -> tuple[Path, str]:
        transform, digest = self._frozen_transform_fixture()
        relative = transform.relative_to(self.source).as_posix()
        review = self.source / "tools/python-qa/frozen-transform-mypy.json"
        review.parent.mkdir(parents=True)
        review.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [
                        {
                            "path": relative,
                            "sha256": digest,
                            "reason": "The POSIX path returns before this Win32 call.",
                            "findings": [{"line": 1, "attribute": "WinDLL"}],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return transform, (
            f'{relative}:1: error: Module has no attribute "WinDLL"  [attr-defined]\n'
        )

    def test_typecheck_review_applies_only_to_exact_linux_finding(self) -> None:
        """Preserve the exact diagnostic and accept its reviewed Linux occurrence."""
        _, finding = self._typecheck_review_fixture()
        summary = "Found 1 error in 1 file (checked 1 source file)\n"
        with patch.object(release_quality, "system", return_value="Linux"):
            result = self._check_output("typecheck", finding + summary, 1)
        self.assertEqual((result["status"], result["exit_code"]), ("passed", 1))
        evidence = result["evidence"]
        self.assertEqual((evidence["findings"], evidence["remaining_findings"]), (1, 0))
        self.assertEqual(evidence["approved_findings"][0]["attribute"], "WinDLL")

        with patch.object(release_quality, "system", return_value="Windows"):
            result = self._check_output("typecheck", finding + summary, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"]["remaining_findings"], 1)

    def test_typecheck_review_keeps_new_diagnostics_and_incomplete_scans(self) -> None:
        """Leave other mypy diagnostics, duplicates, and incomplete scans open."""
        _, finding = self._typecheck_review_fixture()
        summary = "Found 1 error in 1 file (checked 1 source file)\n"
        scenarios = (
            (finding.replace("WinDLL", "WinError") + summary, 1),
            (finding.replace(":1:", ":2:") + summary, 1),
            (finding + finding + summary.replace("1 error", "2 errors"), 1),
            (finding, 1),
            (finding + summary, 2),
        )
        with patch.object(release_quality, "system", return_value="Linux"):
            for output, exit_code in scenarios:
                with self.subTest(output=output, exit_code=exit_code):
                    result = self._check_output("typecheck", output, exit_code)
                    self.assertEqual(result["status"], "failed")

    def test_typecheck_review_requires_the_published_bytes(self) -> None:
        """Refuse a review after the protected source bytes change."""
        transform, finding = self._typecheck_review_fixture()
        transform.write_bytes(b"def transform():\n    return 'different'\n")
        summary = "Found 1 error in 1 file (checked 1 source file)\n"
        with patch.object(release_quality, "system", return_value="Linux"):
            result = self._check_output("typecheck", finding + summary, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["evidence"], {"status": "unavailable"})

    def _qualify(
        self, *, step_result: str, final_status: str = ""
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
        (self.source / "pytest-native.xml").write_text(
            '<testsuites><testsuite><testcase classname="tests.native_control.test_release_reports" '
            'name="test_exact_outputs[fixture]"><error/></testcase></testsuite></testsuites>',
            encoding="utf-8",
        )
        with patch.object(release_quality, "system", return_value="Windows"):
            evidence = release_quality._test_evidence(self.source)
        self.assertEqual(evidence["passed"], 1)
        self.assertEqual(evidence["errors"], 1)
        self.assertEqual(
            evidence["error_test_ids"],
            ["tests.native_control.test_release_reports::test_exact_outputs"],
        )
        self.assertEqual(evidence["inapplicable"], 1)
        self.assertEqual(evidence["unqualified_skips"], 1)
        self.assertEqual(
            evidence["unqualified_test_ids"],
            ["tests.runtime.test_switch::test_required"],
        )
        self.assertEqual(evidence["coverage"]["num_branches"], 31)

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
