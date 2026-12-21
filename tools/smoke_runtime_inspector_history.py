#!/usr/bin/env python3
"""Measure native Inspector passes against real prepared worker captures."""

from __future__ import annotations

import argparse
import json
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from platform import machine, python_version, system
from typing import Any
from unittest.mock import patch

import processforge as core
from pf_runtime import host
from pf_runtime.service import RuntimeProcess
from process_execution_smoke_support import PROCESS
from smoke_prepared_execution_context import make_shell_driver, pf, setup_basic_project

from processforge_core.common.yaml_io import read_yaml_file, write_yaml_file
from processforge_core.prepared.collection import CapturedAttemptReader
from processforge_core.prepared.input import verify_accepted_collection
from processforge_core.runtime.schedule import RuntimeSchedule
from processforge_core.work.paths import WorkPaths
from processforge_core.work.worker_assignment import WorkerAssignmentService

PROOF_NAMES = (
    "prepared-input.json",
    "collection-receipt.json",
    "collection-complete.json",
    "capsule",
)


@dataclass(frozen=True)
class Work:
    """Run and task identifiers for one prepared worker execution."""

    run: str
    task: str


@dataclass(frozen=True)
class Fixture:
    """Prepared worker runs and paths for Inspector measurements."""

    workplace: Path
    project: Path
    driver: Path
    works: tuple[Work, ...]


def make_fixture(root: Path, active_runs: int) -> Fixture:
    """Populate an isolated SQL project using the maintained offline smoke fixture."""
    workplace, project = setup_basic_project(root, "p", garage_hooks=False)
    process = str(PROCESS["id"])
    write_yaml_file(project / "processes/custom" / f"{process}.yaml", PROCESS)
    manifest = project / ".pf/process-forge.yaml"
    write_yaml_file(manifest, {**read_yaml_file(manifest), "process": process})
    pf(
        "project-context-refresh",
        "--project-root",
        str(project),
        "--workplace",
        str(workplace),
        "--reason",
        "Inspector fixture process",
        "--apply",
    )
    driver = make_shell_driver(project)
    scope = root / "scope.json"
    works = []
    for number in range(active_runs):
        report = f".pf/artifacts/capture-{number:02d}.md"
        scope.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "assignment": {
                        "allowed_files": [report],
                        "expected_report": {"artifact": report, "format": "markdown"},
                        "required_outputs": [
                            {"id": "report", "path": report, "required": True}
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        work = json.loads(
            pf(
                "work-start",
                "--project-root",
                str(project),
                "--workplace",
                str(workplace),
                "--objective",
                f"Inspector {number:02d}",
                "--process-id",
                process,
                "--scope-file",
                str(scope),
                "--json",
            )
        )
        assert work["action"] == "created_new", work["action"]
        works.append(Work(work["run_id"], work["assignment_id"]))

    state = host.load_state(workplace)
    host.remember_project(state, host.route_project(str(project), workplace, core))
    host.save_state(workplace, state, core)
    # Prime the independent temporary-file policy before timing Inspector.
    runtime = RuntimeProcess(workplace, core, interval=1)
    roots = runtime.known_project_roots()
    if roots != [project]:
        raise AssertionError("Inspector fixture project registration failed")
    runtime.observe_temporary_files(roots)
    return Fixture(workplace, project, driver, tuple(works))


def capture_worker(fixture: Fixture, work: Work) -> tuple[Path, ...]:
    """Run and collect a native offline worker and verify its persisted proof."""
    project = fixture.project
    args = ("--project-root", str(project), "--task", work.task)
    pf("worker-run", "start", *args, "--driver", str(fixture.driver), "--wait")
    pf("worker-run", "collect", *args)
    task = WorkerAssignmentService().load(project, work.task)
    state = core.load_agent_run_state(project, work.run, work.task)
    assert state["status"] == "completed"
    assert task["status"] in {"open", "in_progress", "review", "blocked"}
    assert (
        verify_accepted_collection(project, task, state, core)["status"] == "accepted"
    )
    run_path = WorkPaths().run_document(project, work.run)
    assert read_yaml_file(run_path)["status"] in {"open", "in_progress", "review"}
    prepared = project / state["prepared_input"]["path"]
    return (
        run_path,
        WorkPaths().assignment_document(project, work.task),
        core.assignment_capsule_path(project, work.task),
        prepared,
        prepared.with_name("collection-receipt.json"),
        prepared.with_name("collection-complete.json"),
    )


def add_closed_runs(project: Path, start: int, stop: int) -> None:
    """Provide terminal run documents for active-run discovery to filter."""
    paths = WorkPaths()
    for number in range(start, stop):
        run = f"closed-{number:06d}"
        write_yaml_file(
            paths.run_document(project, run),
            {
                "schema_version": 1,
                "id": run,
                "status": "completed",
                "process": PROCESS["id"],
                "tasks": [],
            },
        )


class Inspector:
    """Drive the normal scheduler pass with only Inspector due."""

    def __init__(self, workplace: Path, project: Path) -> None:
        """Construct a fixture runtime with a controlled Inspector clock."""
        self.runtime = RuntimeProcess(workplace, core, interval=1)
        self.now = 0.0
        schedule = RuntimeSchedule(
            clock=lambda: self.now,
            periods={
                job: 1.0 if job == "inspector" else 1_000_000.0
                for job in RuntimeSchedule.PERIODS
            },
        )
        schedule.complete("ledger")
        for job in ("director", "projection"):
            schedule.complete(job, str(project))
        self.runtime._schedule = schedule

    def tick(self) -> dict[str, Any]:
        """Advance the fixture clock and run one Inspector scheduler pass."""
        self.now += 1.0
        self.runtime.scheduler_pass()
        result = self.runtime.state["last_scheduler_result"]
        assert result["status"] == "ok", self.runtime.state.get("last_scheduler_error")
        (item,) = result["projects"]
        assert item["inspector"] == "tick"
        inspection = item["inspector_result"]
        assert inspection["start_allowed"] is False
        assert not inspection["started"] and not inspection["failed"], inspection
        return inspection


def measured_pass(inspector: Inspector, project: Path) -> dict[str, Any]:
    """Count document reads and capture validations without changing results."""
    flow = project / ".pf"
    runs = flow / "runs"
    proof_reads = dict.fromkeys(PROOF_NAMES, 0)
    run_reads = closed_reads = validations = accepted = 0
    original_open = Path.open
    read_descriptor = vars(CapturedAttemptReader)["_read"]
    is_static = isinstance(read_descriptor, staticmethod)
    original_read = read_descriptor.__func__ if is_static else read_descriptor

    class CountedStream:
        def __init__(self, stream: Any, path: Path, proof: str | None = None) -> None:
            self.stream = stream
            self.path = path
            self.proof = proof

        def __enter__(self) -> CountedStream:
            self.stream.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self.stream.__exit__(*args)

        def fileno(self) -> int:
            return int(self.stream.fileno())

        def read(self, *args: Any) -> Any:
            nonlocal run_reads, closed_reads
            if self.proof is None:
                run_reads += 1
                closed_reads += self.path.parent.name.startswith("closed-")
            else:
                proof_reads[self.proof] += 1
            return self.stream.read(*args)

    def open_file(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, mode, *args, **kwargs)
        if mode in {"r", "rb", "rt"}:
            if path.name == "run.yaml" and path.parent.parent == runs:
                return CountedStream(stream, path)
            elif path.name.endswith(".capsule.yaml") and path.parent == (
                flow / "contexts/assignment-capsules"
            ):
                return CountedStream(stream, path, "capsule")
            elif path.name in proof_reads and path.is_relative_to(
                flow / "runtime/agent-runs"
            ):
                return CountedStream(stream, path, path.name)
        return stream

    def read_capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal validations, accepted
        validations += 1
        proof = original_read(*args, **kwargs)
        accepted += proof is not None
        return proof

    with (
        patch.object(Path, "open", open_file),
        patch.object(
            CapturedAttemptReader,
            "_read",
            staticmethod(read_capture) if is_static else read_capture,
        ),
    ):
        wall_start, cpu_start = time.perf_counter_ns(), time.process_time_ns()
        result = inspector.tick()
        cpu_ns = time.process_time_ns() - cpu_start
        wall_ns = time.perf_counter_ns() - wall_start
    assert not result["collected"] and not result["recovery_required"], result
    return {
        "wall_ns": wall_ns,
        "cpu_ns": cpu_ns,
        "run_yaml_reads": run_reads,
        "closed_run_yaml_reads": closed_reads,
        "proof_reads": proof_reads,
        "proof_validations": validations,
        "valid_proofs": accepted,
        "checked_runs": len(result["runs"]),
        "historical_observed": len(result["historical_observed"]),
    }


def cold_and_warm(root: Path, warm_passes: int) -> list[dict[str, Any]]:
    """Measure cold and warm Inspector passes for the same project."""
    workplace, project = root / "p-workplace", root / "p"
    inspector = Inspector(workplace, project)
    return [
        {"pass": number, "phase": "cold" if number == 0 else "warm"}
        | measured_pass(inspector, project)
        for number in range(warm_passes + 1)
    ]


def repeat_case(root: Path, warm_passes: int) -> list[dict[str, Any]]:
    """Use a fresh process so inherited Python or Runtime caches cannot warm a case."""
    # The Python child re-enters this smoke script with fixed fixture arguments.
    result = subprocess.run(  # nosec B603
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "--measure-fixture",
            str(root),
            "--warm-passes",
            str(warm_passes),
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=180,
    )
    return json.loads(result.stdout)


def run_matrix(args: argparse.Namespace) -> dict[str, Any]:
    """Measure Inspector passes across the prepared history sizes."""
    captures = sorted(set(args.captured))
    histories = sorted(set(args.closed_runs))
    active_runs = max(1, max(captures))
    cases = []
    for count in captures:
        with tempfile.TemporaryDirectory(prefix="ih-", dir=args.temp_root) as raw:
            root = Path(raw).resolve()
            fixture = make_fixture(root, active_runs)
            pins: dict[Path, bytes] = {}
            for work in fixture.works[:count]:
                pins.update(
                    {path: path.read_bytes() for path in capture_worker(fixture, work)}
                )
            existing = 0
            for history in histories:
                add_closed_runs(fixture.project, existing, history)
                existing = history
                trials = [
                    repeat_case(root, args.warm_passes)
                    for _ in range(args.cold_repeats)
                ]
                for trial in trials:
                    for sample in trial:
                        assert sample["checked_runs"] == active_runs, sample
                        assert sample["historical_observed"] == count, sample
                cases.append(
                    {
                        "closed_runs": history,
                        "captured_attempts": count,
                        "trials": trials,
                    }
                )
            assert {path: path.read_bytes() for path in pins} == pins

    return {
        "platform": system(),
        "architecture": machine(),
        "python": python_version(),
        "active_runs": active_runs,
        "cases": cases,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Measure native Inspector passes against prepared worker histories."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--temp-root", type=Path, help="Existing disposable parent directory"
    )
    parser.add_argument("--closed-runs", nargs="+", type=int, default=[0, 128, 512])
    parser.add_argument("--captured", nargs="+", type=int, default=[0, 2, 6])
    parser.add_argument("--cold-repeats", type=int, default=2)
    parser.add_argument("--warm-passes", type=int, default=4)
    parser.add_argument("--measure-fixture", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.warm_passes < 1 or args.cold_repeats < 1:
        parser.error("repeat counts must be positive")
    result: list[dict[str, Any]] | dict[str, Any]
    if args.measure_fixture:
        result = cold_and_warm(args.measure_fixture, args.warm_passes)
    else:
        if args.temp_root is None or not args.temp_root.is_dir():
            parser.error("--temp-root must be an existing directory")
        if min(*args.closed_runs, *args.captured) < 0:
            parser.error("history and capture counts must be nonnegative")
        result = run_matrix(args)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
