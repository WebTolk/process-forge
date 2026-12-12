"""Run the complete Python quality checks for a clean PF release source tree."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess  # nosec B404
import sys
from collections import Counter
from collections.abc import Iterator
from itertools import chain
from pathlib import Path, PurePosixPath
from platform import release, system
from tempfile import mkdtemp
from typing import Any
from xml.etree import ElementTree  # nosec B405

from qa import QualityError, QualityRunner

_PLATFORM_SKIPS = {
    "Windows": {
        "Linux PID namespace backend",
        "Linux boot identity",
        "Linux native errors",
        "Linux procfs identity",
        "Linux wrapper mode scenario",
        "POSIX replacement case",
        "Real Linux namespaces",
        "Real fork only",
        "Real fork unlock only",
        "Real root-owned Linux cohort required",
        "native Linux required",
        "requires Linux namespaces and DAC",
        "requires POSIX staging mode preservation",
    },
    "Linux": {
        "Non-Linux refusal only",
        "Real Windows Job regression",
        "The bundled hook command currently uses the Windows py launcher",
        "Windows Job qualification",
        "Windows alternate data streams",
        "Windows creation-time stat semantics",
        "Windows device-name semantics",
        "Windows held process handles",
        "Windows junction behavior is specific to NTFS.",
        "Windows junction boundary",
        "Windows lifetime only",
        "Windows move consumes the staging name",
        "Windows native handle regression",
        "Windows private DACL creation",
        "Windows tasklist observation seam",
        "native Windows Job proof",
        "native Windows required",
        "real Windows handle identity",
        "real Windows sharing boundary",
    },
}
_PARAMETER_SKIPS = {
    (
        "tests.native_metadata.test_native_metadata_staging",
        "capture admission applies only to worker input",
    ),
    (
        "tests.native_metadata.test_native_metadata_staging",
        "writer has no explicit flush/fsync operation",
    ),
}

_PRIVATE_SCRATCH_VARIABLES = (
    "W3_FIXTURE_ROOT",
    "PF_TEST_SCRATCH_ROOT",
    "PF_COMPACT_TEST_ROOT",
    "PF_PRIVATE_PROCESS_TEST_ROOT",
    "PF_W4_TEST_ROOT",
    "PF_RELEASE_REPORT_TEST_ROOT",
    "W52_TMP",
    "TMPDIR",
    "TEMP",
    "TMP",
)

# These suites activate the captured image before the first Core import.
_COLD_START_SUITES = (
    "tests/native_control/test_private_processes.py",
    "tests/native_control/test_release_reports.py",
)


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(  # nosec B603, B607
        ["git", *arguments], cwd=root, encoding="utf-8"
    ).strip()


def _checks(directory: Path) -> dict[str, tuple[str, ...]]:
    return {
        "versions": (),
        "lint": ("--no-cache", "--output-format", "json", "."),
        "format": ("--no-cache", "--output-format", "concise", "."),
        "docstrings": ("--no-cache", "--output-format", "json", "."),
        "typecheck": (
            "--explicit-package-bases",
            # Check the explicit roots once, even when a script also imports
            # a sibling by its standalone module name.
            "--follow-imports=skip",
            "--cache-dir",
            str(directory / "mypy-cache"),
            "bin",
            "src",
            "tools",
            "tests",
        ),
        "security": ("-f", "json", "bin", "src", "tools"),
        "audit": ("-f", "json"),
        "test": (
            "-q",
            "-ra",
            "--import-mode=importlib",
            "-p",
            "no:cacheprovider",
            "--cov=processforge_core",
            "--cov=pf_cli",
            "--cov=pf_runtime",
            "--cov=processforge",
            "--cov-branch",
            "--cov-report=term",
            "--cov-report=json:" + str(directory / "coverage.json"),
        ),
    }


def _batches(
    directory: Path, operation: str, arguments: tuple[str, ...]
) -> dict[str, tuple[str, ...]]:
    """Run cold-start suites before their interpreter has imported Core."""
    if operation != "test":
        return {operation: arguments}
    ignored = tuple(f"--ignore={suite}" for suite in _COLD_START_SUITES)
    return {
        "test": (
            *arguments,
            f"--basetemp={directory / 'pytest'}",
            f"--junitxml={directory / 'pytest.xml'}",
            *ignored,
            "tests",
        ),
        "test-native": (
            *arguments,
            f"--basetemp={directory / 'pytest-native'}",
            f"--junitxml={directory / 'pytest-native.xml'}",
            "--cov-append",
            *_COLD_START_SUITES,
        ),
    }


def _audit_inventory(
    runner: QualityRunner, root: Path, environment: dict[str, str]
) -> tuple[tuple[str, ...], dict[str, str]]:
    script = (
        "import json,site,sys; from importlib.metadata import distributions; "
        "site.addsitedir(sys.argv[1]); "
        "print(json.dumps([(str(item.locate_file('')), item.metadata['Name'], item.version) "
        "for item in distributions() if item.metadata['Name']]))"
    )
    # Match the additional site initialized by QualityRunner for pytest.
    shared_site = runner.interpreter_info(runner.python)["site"]
    inventory = json.loads(
        subprocess.check_output(  # nosec B603
            [sys.executable, "-B", "-c", script, shared_site],
            cwd=root,
            env=os.environ | environment,
            encoding="utf-8",
        )
    )
    if not inventory:
        raise QualityError("The project interpreter exposes no installed distributions")
    locations = list(dict.fromkeys(path for path, _, _ in inventory))
    arguments = tuple(argument for path in locations for argument in ("--path", path))
    active: dict[str, str] = {}
    for _, name, version in inventory:
        active.setdefault(_distribution_name(name), version)
    return arguments, active


def _distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _test_evidence(directory: Path) -> dict[str, Any]:
    # This JUnit file is generated by the local test process.
    reports = (
        ElementTree.parse(directory / name)  # nosec B314
        for name in ("pytest.xml", "pytest-native.xml")
    )
    counts: dict[str, int] = dict.fromkeys(
        ("passed", "failures", "errors", "inapplicable", "unqualified_skips"), 0
    )
    skipped: set[str] = set()
    failed: set[str] = set()
    errors: set[str] = set()
    allowed = _PLATFORM_SKIPS.get(system(), set())
    for case in chain.from_iterable(report.iter("testcase") for report in reports):
        skip = case.find("skipped")
        # Parameters and tracebacks can contain private fixture data.
        classname = case.get("classname", "")
        name = case.get("name", "").partition("[")[0]
        test_id = (
            f"{classname}::{name}"
            if name.isidentifier()
            and all(part.isidentifier() for part in classname.split("."))
            else "unidentified test"
        )
        if case.find("failure") is not None:
            counts["failures"] += 1
            failed.add(test_id)
        elif case.find("error") is not None:
            counts["errors"] += 1
            errors.add(test_id)
        elif skip is not None:
            reason = skip.get("message", "")
            if skip.get("type") == "pytest.skip" and (
                reason in allowed or (classname, reason) in _PARAMETER_SKIPS
            ):
                counts["inapplicable"] += 1
            else:
                counts["unqualified_skips"] += 1
                skipped.add(test_id)
        else:
            counts["passed"] += 1
    coverage = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    return {
        **counts,
        "failed_test_ids": sorted(failed),
        "error_test_ids": sorted(errors),
        "unqualified_test_ids": sorted(skipped),
        "branch_coverage": coverage["meta"]["branch_coverage"],
        "coverage": coverage["totals"],
    }


_BanditKey = tuple[str, str, int, int, str, str]
_DocstringKey = tuple[str, str, int, int]


def _reviewed_transform_files(
    root: Path, review_name: str, *descriptors: str
) -> Iterator[tuple[str, dict[str, str], list[dict[str, Any]]]]:
    review_path = root / "tools/python-qa" / review_name
    if not review_path.exists():
        return
    review = json.loads(review_path.read_bytes())
    if (
        not isinstance(review, dict)
        or review.get("schema_version") != 1
        or not isinstance(review.get("files"), list)
    ):
        raise ValueError("Invalid frozen transform reviews")
    published: dict[str, str] = {}
    for descriptor in descriptors:
        manifest = json.loads((root / "schemas" / descriptor).read_bytes())
        for item in manifest["transform_files"]:
            relative, digest = item["relative_path"], item["sha256"]
            if published.setdefault(relative, digest) != digest:
                raise ValueError("Conflicting published transform hashes")
    repository = root.resolve()
    for item in review["files"]:
        relative, digest, reason = item["path"], item["sha256"], item["reason"]
        path = PurePosixPath(relative)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.as_posix() != relative
            or published.get(relative) != digest
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(item["findings"], list)
            or not item["findings"]
        ):
            raise ValueError("Invalid frozen transform reference")
        transform = (root / relative).resolve()
        if (
            not transform.is_relative_to(repository)
            or "sha256:" + hashlib.sha256(transform.read_bytes()).hexdigest() != digest
        ):
            raise ValueError("Frozen transform differs from its reviewed bytes")
        yield relative, {"sha256": digest, "reason": reason}, item["findings"]


def _windows_admission_review(
    root: Path, review: dict[str, Any]
) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
    relative = "src/processforge_core/runtime/execution_admission.py"
    predecessor = "schemas/project-event-migration-v2.json"
    descriptor = "schemas/project-event-migration-v3.json"
    transforms = (
        "src/processforge_core/runtime/__init__.py",
        relative,
        "src/processforge_core/runtime/windows_admission.py",
        "src/processforge_core/common/windows_system.py",
    )
    repository = root.resolve()

    def read(name: str) -> bytes:
        path = (root / name).resolve()
        if not path.is_relative_to(repository):
            raise ValueError("Windows admission review path escapes the source tree")
        return path.read_bytes()

    raw_descriptor = read(descriptor)
    digest = "sha256:" + hashlib.sha256(raw_descriptor).hexdigest()
    reason = review["reason"]
    findings = review["findings"]
    if (
        review["descriptor_sha256"] != digest
        or not isinstance(reason, str)
        or not reason.strip()
        or not isinstance(findings, list)
        or not findings
    ):
        raise ValueError("Windows admission review does not match the v3 descriptor")
    manifest = json.loads(raw_descriptor)
    actual = {
        name: "sha256:" + hashlib.sha256(read(name)).hexdigest() for name in transforms
    }
    files = [{"relative_path": name, "sha256": actual[name]} for name in transforms]
    canonical = json.dumps(
        files, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if (
        type(manifest["descriptor_version"]) is not int
        or manifest["descriptor_version"] != 3
        or manifest["migration_id"] != "r02-project-events-v2"
        or manifest["legacy_descriptor_checksum"]
        != "sha256:" + hashlib.sha256(read(predecessor)).hexdigest()
        or manifest["transform_files"] != files
        or manifest["transform_checksum"]
        != "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    ):
        raise ValueError("Reviewed Windows admission sources have changed")
    return (
        relative,
        {"sha256": actual[relative], "reason": reason, "descriptor_sha256": digest},
        findings,
    )


def _frozen_bandit_reviews(root: Path) -> dict[_BanditKey, dict[str, str]]:
    approved: dict[_BanditKey, dict[str, str]] = {}

    def add(
        relative: str,
        review: dict[str, str],
        findings: list[dict[str, Any]],
        severities: dict[str, str],
    ) -> None:
        for finding in findings:
            rule, line, column = finding["rule"], finding["line"], finding["column"]
            severity, confidence = finding["severity"], finding["confidence"]
            if (
                not isinstance(rule, str)
                or rule not in severities
                or severity != severities[rule]
                or confidence not in {"LOW", "MEDIUM", "HIGH"}
                or type(line) is not int
                or line < 1
                or type(column) is not int
                or column < 0
            ):
                raise ValueError("Invalid frozen Bandit finding")
            key = (relative, rule, line, column, severity, confidence)
            if key in approved:
                raise ValueError("Duplicate frozen Bandit finding")
            approved[key] = review

    review_name = "frozen-transform-bandit.json"
    review_path = root / "tools/python-qa" / review_name
    if not review_path.exists():
        return approved
    descriptors = ["storage-migration-v1.json"]
    if (root / "schemas/project-event-migration-v2.json").is_file():
        descriptors.append("project-event-migration-v2.json")
    for relative, review, findings in _reviewed_transform_files(
        root, review_name, *descriptors
    ):
        add(relative, review, findings, {"B608": "MEDIUM", "B101": "LOW"})
    windows_review = json.loads(review_path.read_bytes()).get("windows_admission")
    if windows_review is not None:
        if not isinstance(windows_review, dict):
            raise ValueError("Invalid Windows admission review")
        relative, review, findings = _windows_admission_review(root, windows_review)
        add(relative, review, findings, {"B404": "LOW", "B603": "LOW", "B607": "LOW"})
    return approved


def _security_evidence(root: Path, log: Path) -> dict[str, Any]:
    output = log.read_text(encoding="utf-8")
    summary = json.loads(output[output.index("{") :])
    results, errors = summary["results"], summary["errors"]
    if not isinstance(results, list) or not isinstance(errors, list):
        raise ValueError("Invalid Bandit results")
    reviews = _frozen_bandit_reviews(root)
    findings = []
    for item in results:
        filename, column, line = (
            item["filename"],
            item["col_offset"],
            item["line_number"],
        )
        if (
            not isinstance(filename, str)
            or type(line) is not int
            or type(column) is not int
        ):
            raise ValueError("Invalid Bandit finding location")
        path = filename.replace("\\", "/").removeprefix("./")
        rule, severity, confidence = (
            item["test_id"],
            item["issue_severity"],
            item["issue_confidence"],
        )
        review = reviews.pop((path, rule, line, column, severity, confidence), None)
        if review is not None:
            findings.append(
                {
                    "path": path,
                    "rule": rule,
                    "line": line,
                    "column": column,
                    "severity": severity,
                    "confidence": confidence,
                    **review,
                }
            )
    return {
        "severity": summary["metrics"]["_totals"],
        "findings": len(results),
        "approved_findings": findings,
        "remaining_findings": len(results) - len(findings),
        "scan_errors": len(errors),
    }


def _frozen_docstring_reviews(root: Path) -> dict[_DocstringKey, dict[str, str]]:
    approved: dict[_DocstringKey, dict[str, str]] = {}
    for relative, review, findings in _reviewed_transform_files(
        root,
        "frozen-transform-docstrings.json",
        "execution-migration-v1.json",
        "project-event-migration-v2.json",
        "storage-migration-v1.json",
    ):
        for finding in findings:
            rule, line, column = finding["rule"], finding["line"], finding["column"]
            if (
                rule not in {"D102", "D103", "D107", "D202"}
                or type(line) is not int
                or line < 1
                or type(column) is not int
                or column < 1
            ):
                raise ValueError("Invalid frozen Ruff finding")
            key = (relative, rule, line, column)
            if key in approved:
                raise ValueError("Duplicate frozen Ruff finding")
            approved[key] = review
    return approved


def _ruff_summary(findings: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(findings, list):
        raise ValueError("Invalid Ruff findings")
    return {
        "findings": len(findings),
        "rules": dict(Counter(item["code"] for item in findings)),
    }


def _docstring_evidence(root: Path, log: Path) -> dict[str, Any]:
    findings = json.loads(log.read_text(encoding="utf-8"))
    summary = _ruff_summary(findings)
    reviews = _frozen_docstring_reviews(root)
    approved = []
    repository = root.resolve()
    for item in findings:
        path = (root / item["filename"]).resolve()
        if not path.is_relative_to(repository):
            continue
        location = item["location"]
        rule, line, column = item["code"], location["row"], location["column"]
        if type(line) is not int or type(column) is not int:
            raise ValueError("Invalid Ruff finding location")
        relative = path.relative_to(repository).as_posix()
        review = reviews.pop((relative, rule, line, column), None)
        if review is not None:
            approved.append(
                {
                    "path": relative,
                    "rule": rule,
                    "line": line,
                    "column": column,
                    **review,
                }
            )
    return {
        **summary,
        "approved_findings": approved,
        "remaining_findings": len(findings) - len(approved),
    }


def _frozen_mypy_reviews(root: Path) -> dict[tuple[str, int, str], dict[str, str]]:
    attributes = {"WinDLL", "WinError", "get_last_error", "open_osfhandle", "O_BINARY"}
    reviews: dict[tuple[str, int, str], dict[str, str]] = {}
    for path, review, findings in _reviewed_transform_files(
        root, "frozen-transform-mypy.json", "project-event-migration-v2.json"
    ):
        for finding in findings:
            line, attribute = finding["line"], finding["attribute"]
            if type(line) is not int or line < 1 or attribute not in attributes:
                raise ValueError("Invalid frozen mypy finding")
            key = (path, line, attribute)
            if key in reviews:
                raise ValueError("Duplicate frozen mypy finding")
            reviews[key] = review
    return reviews


def _typecheck_evidence(root: Path, log: Path) -> dict[str, Any]:
    lines = log.read_text(encoding="utf-8").strip().splitlines()
    errors = [line for line in lines if line.startswith("error:") or ": error:" in line]
    approved = []
    summary = re.fullmatch(
        r"Found (\d+) errors? in \d+ files? \(checked \d+ source files?\)",
        lines[-1] if lines else "",
    )
    if system() == "Linux" and summary and int(summary[1]) == len(errors):
        repository = root.resolve()
        reviews = _frozen_mypy_reviews(root)
        for error in errors:
            match = re.fullmatch(
                r'(.+?\.py):(\d+): error: Module has no attribute "(\w+)"\s+\[attr-defined\]',
                error,
            )
            if match is None:
                continue
            path = (root / match[1]).resolve()
            if not path.is_relative_to(repository):
                continue
            relative = path.relative_to(repository).as_posix()
            line, attribute = int(match[2]), match[3]
            review = reviews.pop((relative, line, attribute), None)
            if review is not None:
                approved.append(
                    {
                        "path": relative,
                        "rule": "attr-defined",
                        "line": line,
                        "attribute": attribute,
                        **review,
                    }
                )
    return {
        "findings": len(errors),
        "approved_findings": approved,
        "remaining_findings": len(errors) - len(approved),
    }


def _evidence(
    operation: str, directory: Path, log: Path, expected_audit: dict[str, str]
) -> dict[str, Any]:
    if operation == "test":
        return _test_evidence(directory)
    output = log.read_text(encoding="utf-8")
    if operation == "lint":
        return _ruff_summary(json.loads(output))
    if operation == "audit":
        summary = json.loads(output[output.index("{") :])
        found = summary["dependencies"]
        audited = {
            (_distribution_name(item["name"]), item.get("version")) for item in found
        }
        return {
            "dependencies": len(found),
            "missing_dependencies": len(expected_audit.items() - audited),
            "vulnerabilities": sorted(
                {entry["id"] for item in found for entry in item.get("vulns", [])}
            ),
            "unaudited_dependencies": sum(
                bool(item.get("skip_reason")) for item in found
            ),
        }
    if operation in {"format", "typecheck"}:
        # Only a recognized aggregate line is safe to retain in public CI.
        for line in reversed(output.splitlines()):
            if re.fullmatch(
                r"\d+ files? (?:would be reformatted(?:, \d+ files? already formatted)?|already formatted)"
                r"|Found \d+ errors? in \d+ files? \((?:checked \d+ source files?|errors prevented further checking)\)"
                r"|Success: no issues found in \d+ source files?",
                line,
            ):
                return {"summary": line}
        return {"summary": "See the local check log"}
    return {}


def _check(
    runner: QualityRunner,
    root: Path,
    directory: Path,
    operation: str,
    arguments: tuple[str, ...],
    environment: dict[str, str],
) -> dict[str, Any]:
    log = directory / f"{operation}.log"
    expected_audit: dict[str, str] = {}
    try:
        if operation == "audit":
            paths, expected_audit = _audit_inventory(runner, root, environment)
            arguments += paths
        exit_code = 0
        with log.open("wb") as output:
            for name, batch in _batches(directory, operation, arguments).items():
                plan = runner.plan(root, operation, batch, python=sys.executable)
                (directory / f"{name}.argv.json").write_text(
                    json.dumps(plan.command) + "\n", encoding="utf-8"
                )
                completed = subprocess.run(  # nosec B603
                    plan.command,
                    cwd=plan.directory,
                    env=plan.environment | environment,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                exit_code = exit_code or completed.returncode
    except (QualityError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        with log.open("a", encoding="utf-8") as output_error:
            output_error.write(str(exc) + "\n")
        return {"status": "unavailable", "exit_code": None, "log": log.name}
    status = "passed" if exit_code == 0 else "failed"
    result: dict[str, Any] = {
        "status": status,
        "exit_code": exit_code,
        "log": log.name,
    }
    try:
        if operation == "security":
            evidence = _security_evidence(root, log)
        elif operation == "docstrings":
            evidence = _docstring_evidence(root, log)
        elif operation == "typecheck":
            evidence = _typecheck_evidence(root, log)
        else:
            evidence = _evidence(operation, directory, log, expected_audit)
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError):
        result["evidence"] = {"status": "unavailable"}
        if status == "passed":
            result["status"] = "invalid_report"
        return result
    if evidence:
        result["evidence"] = evidence
    if operation == "security" and evidence["scan_errors"]:
        result["status"] = "incomplete"
    elif operation in {"docstrings", "security", "typecheck"}:
        if evidence["remaining_findings"]:
            result["status"] = "failed"
        elif exit_code == 1 and evidence["approved_findings"]:
            result["status"] = "passed"
    if (
        status == "passed"
        and operation == "test"
        and (
            not evidence["passed"]
            or evidence["failures"]
            or evidence["errors"]
            or evidence["unqualified_skips"]
            or not evidence["branch_coverage"]
        )
    ):
        result["status"] = "incomplete"
    if (
        status == "passed"
        and operation == "audit"
        and (evidence["missing_dependencies"] or evidence["unaudited_dependencies"])
    ):
        result["status"] = "incomplete"
    return result


def run(root: Path, tools_root: Path) -> int:
    """Run every check and report whether the exact source is ready."""
    root = root.resolve()
    if not (root / ".git").exists() or not (root / "tests").is_dir():
        raise QualityError("Python release QA requires a ProcessForge source checkout")
    commit = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        raise QualityError("Python release QA requires a clean source checkout")

    destination = root / ".pf" / "tmp" / "release-source-quality"
    destination.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="source-", dir=destination))
    # These test suites import helpers from their own directories.
    test_roots = ("tests", "tests/project_hooks", "tests/refactoring_contracts")
    environment = {
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join(
            str(root / part) for part in (".", "src", "tools", *test_roots)
        ),
        "MYPYPATH": os.pathsep.join(
            str(root / part)
            for part in ("src", "tools", "tools/python-qa", *test_roots)
        ),
        "COVERAGE_FILE": str(directory / "coverage.data"),
        "PF_CONTRACT_PROFILE": "candidate",
        "PF_CONTRACT_ROOT": str(root),
        "PF_CONTRACT_EXPECTED_COMMIT": commit,
    }
    for name in _PRIVATE_SCRATCH_VARIABLES:
        path = directory / name.lower()
        path.mkdir()
        environment[name] = str(path)

    runner = QualityRunner(tools_root.resolve())
    report: dict[str, Any] = {
        "schema_version": 1,
        "source_commit": commit,
        "source_tree": tree,
        "platform": system(),
        "platform_release": release(),
        "project_python": sys.version.split()[0],
        "result": "incomplete",
        "checks": {},
    }
    report_path = directory / "report.json"
    print(f"Python release QA evidence: {report_path}", flush=True)
    for operation, arguments in _checks(directory).items():
        print(f"RUN Python QA {operation}", flush=True)
        result = _check(runner, root, directory, operation, arguments, environment)
        report["checks"][operation] = result
        print(
            f"Python QA {operation}: {result['status']} ({result['exit_code']})",
            flush=True,
        )
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if report["checks"]["versions"]["status"] == "passed":
        try:
            report["tool_versions"] = json.loads(
                (directory / "versions.log").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            report["checks"]["versions"]["status"] = "invalid_report"
    report["source_unchanged"] = _git(root, "rev-parse", "HEAD") == commit and not _git(
        root, "status", "--porcelain", "--untracked-files=all"
    )
    ready = report["source_unchanged"] and all(
        item["status"] == "passed" for item in report["checks"].values()
    )
    report["result"] = "passed" if ready else "failed"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if ready else 1


def main() -> int:
    """Select the source and the registered shared Python QA bundle."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--tools-root", type=Path, default=os.environ.get("PF_PYTHON_QA_ROOT")
    )
    args = parser.parse_args()
    if args.tools_root is None:
        parser.error(
            "select the installed Python QA bundle with PF_PYTHON_QA_ROOT or --tools-root"
        )
    try:
        return run(args.root, args.tools_root)
    except (QualityError, OSError, subprocess.CalledProcessError) as exc:
        print("Python release QA: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
