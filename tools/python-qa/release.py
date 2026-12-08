"""Run the complete Python quality checks for a clean PF release source tree."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404
import sys
from collections import Counter
from pathlib import Path
from platform import release, system
from tempfile import mkdtemp
from typing import Any
from xml.etree import ElementTree  # nosec B405

from qa import QualityError, QualityRunner

_PLATFORM_SKIPS = {
    "Windows": {
        "Linux PID namespace backend",
        "Linux native errors",
        "Linux procfs identity",
        "POSIX replacement case",
        "Real Linux namespaces",
        "Real fork only",
        "Real fork unlock only",
        "Real root-owned Linux cohort required",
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
        "Windows native handle regression",
        "Windows private DACL creation",
        "Windows tasklist observation seam",
        "native Windows Job proof",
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
    "PF_PRIVATE_PROCESS_TEST_ROOT",
    "PF_W4_TEST_ROOT",
    "PF_RELEASE_REPORT_TEST_ROOT",
    "W52_TMP",
    "TMPDIR",
    "TEMP",
    "TMP",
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
            "--basetemp=" + str(directory / "pytest"),
            "--junitxml=" + str(directory / "pytest.xml"),
            "--cov=processforge_core",
            "--cov=pf_cli",
            "--cov=pf_runtime",
            "--cov=processforge",
            "--cov-branch",
            "--cov-report=term",
            "--cov-report=json:" + str(directory / "coverage.json"),
            "tests",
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
    report = ElementTree.parse(directory / "pytest.xml")  # nosec B314
    counts: dict[str, int] = dict.fromkeys(
        ("passed", "failures", "errors", "inapplicable", "unqualified_skips"), 0
    )
    skipped: list[str] = []
    failed: set[str] = set()
    errors: set[str] = set()
    allowed = _PLATFORM_SKIPS.get(system(), set())
    for case in report.iter("testcase"):
        skip = case.find("skipped")
        # Parameter representations and tracebacks can contain private fixture data.
        classname = case.get("classname", "")
        function = re.match(r"[^\W\d]\w*", case.get("name", ""))
        test_id = (
            classname + "::" + function[0]
            if function and re.fullmatch(r"\w+(?:\.\w+)*", classname)
            else "unknown_test"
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
                skipped.append(test_id)
        else:
            counts["passed"] += 1
    coverage = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    return {
        **counts,
        "failed_test_ids": sorted(failed),
        "error_test_ids": sorted(errors),
        "unqualified_test_ids": sorted(set(skipped)),
        "branch_coverage": coverage["meta"]["branch_coverage"],
        "coverage": coverage["totals"],
    }


def _evidence(
    operation: str, directory: Path, log: Path, expected_audit: dict[str, str]
) -> dict[str, Any]:
    if operation == "test":
        return _test_evidence(directory)
    output = log.read_text(encoding="utf-8")
    if operation in {"lint", "docstrings"}:
        findings = json.loads(output)
        return {
            "findings": len(findings),
            "rules": dict(Counter(item["code"] for item in findings)),
        }
    if operation == "security":
        summary = json.loads(output[output.index("{") :])
        return {"severity": summary["metrics"]["_totals"]}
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
    command_file = directory / f"{operation}.argv.json"
    expected_audit: dict[str, str] = {}
    try:
        if operation == "audit":
            paths, expected_audit = _audit_inventory(runner, root, environment)
            arguments += paths
        plan = runner.plan(root, operation, arguments, python=sys.executable)
        command_file.write_text(json.dumps(plan.command) + "\n", encoding="utf-8")
        with log.open("wb") as output:
            completed = subprocess.run(  # nosec B603
                plan.command,
                cwd=plan.directory,
                env=plan.environment | environment,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
            )
    except (QualityError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        log.write_text(str(exc) + "\n", encoding="utf-8")
        return {"status": "unavailable", "exit_code": None, "log": log.name}
    status = "passed" if completed.returncode == 0 else "failed"
    result: dict[str, Any] = {
        "status": status,
        "exit_code": completed.returncode,
        "log": log.name,
    }
    try:
        evidence = _evidence(operation, directory, log, expected_audit)
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError):
        result["evidence"] = {"status": "unavailable"}
        if status == "passed":
            result["status"] = "invalid_report"
        return result
    if evidence:
        result["evidence"] = evidence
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
    environment = {
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join(
            str(root / part)
            for part in (
                ".",
                "src",
                "tools",
                "tests",
                # Unqualified imports in these suites still need their own directories.
                "tests/project_hooks",
                "tests/refactoring_contracts",
            )
        ),
        "MYPYPATH": os.pathsep.join(
            str(root / part) for part in ("src", "tools", "tools/python-qa")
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
