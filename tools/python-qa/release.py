"""Run the complete Python quality checks for a clean PF release source tree."""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404
import sys
from pathlib import Path
from platform import release, system
from tempfile import mkdtemp
from typing import Any

from qa import QualityError, QualityRunner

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
    try:
        if operation == "audit":
            tested = runner.interpreter_info(Path(sys.executable))
            arguments += ("--path", tested["site"])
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
        return {
            "status": "passed" if completed.returncode == 0 else "failed",
            "exit_code": completed.returncode,
            "log": log.name,
        }
    except (QualityError, OSError) as exc:
        log.write_text(str(exc) + "\n", encoding="utf-8")
        return {"status": "unavailable", "exit_code": None, "log": log.name}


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
