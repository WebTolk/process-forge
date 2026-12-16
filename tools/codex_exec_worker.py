#!/usr/bin/env python3
"""Run a Codex CLI worker from a ProcessForge worker prompt and capsule."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess  # nosec B404
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

# Capture the stdlib-only native leaf before any Core/adapter import. Python's
# -B flag does not prevent execution of an existing unchecked bytecode cache.
_native_root = Path(__file__).absolute().parents[1]
_native_module = sys.modules.get("pf_native_control")
if _native_module is None:
    _native_path = _native_root / "tools/pf_native_control.py"
    _native_source = _native_path.read_bytes()
    _native_module = type(sys)("pf_native_control")
    _native_module.__file__ = str(_native_path)
    setattr(_native_module, "_captured_source", _native_source)
    sys.modules["pf_native_control"] = _native_module
    exec(  # nosec B102
        compile(_native_source, str(_native_path), "exec", dont_inherit=True),
        _native_module.__dict__,
    )
_captured_native_source = getattr(_native_module, "_captured_source", None)
if not isinstance(_captured_native_source, bytes):
    # A previously imported unsealed library is a supported source-mode caller.
    # It cannot promote itself to a sealed publication via its current-file hash.
    if getattr(_native_module, "_PUBLICATION_SEAL", None) is not None:
        raise getattr(_native_module, "NativeControlError")()
    _native_entry = None
else:
    _native_entry = getattr(_native_module, "bootstrap_entry")(
        _native_root, trusted_leaf=_captured_native_source
    )


def read_text(path: Path) -> str:
    """Read the prepared worker's text input as UTF-8."""
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def resolved_workspace_dirs(workspace_access: Path) -> list[Path]:
    """Resolve the workspace access directories allowed for the worker."""
    if not workspace_access.is_file():
        return []
    data = json.loads(workspace_access.read_text(encoding="utf-8"))
    grants = data.get("grants")
    if not isinstance(grants, dict):
        grants = {}
    paths: list[Path] = []
    for items in grants.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            resolution = item.get("resolution")
            if not isinstance(resolution, dict):
                resolution = {}
            if str(resolution.get("status") or "") not in {"resolved", "missing"}:
                continue
            raw_path = resolution.get("path")
            if not raw_path:
                continue
            path = Path(str(raw_path)).expanduser()
            if path.is_file():
                path = path.parent
            if path.exists() and path not in paths:
                paths.append(path)
    return paths


def codex_executable() -> str:
    """Resolve the executable for the configured Codex worker."""
    source = str(_native_root / "src")
    if source not in sys.path:
        sys.path.insert(0, source)
    from processforge_core.runtime.codex_catalog import resolve_codex_executable

    found = resolve_codex_executable(os.environ, Path.cwd())
    if not found:
        raise SystemExit(
            "FAIL: codex executable not found; set PF_CODEX_EXECUTABLE or install Codex CLI"
        )
    return found


def codex_config_args(*, effort: str, memories: str) -> list[str]:
    """Build non-interactive Codex overrides for a governed PF worker."""
    args: list[str] = []
    if effort:
        args.extend(
            ["-c", f"model_reasoning_effort={json.dumps(effort, ensure_ascii=False)}"]
        )
    if memories == "false":
        args.extend(["-c", "features.memories=false"])
    # ProcessForge is a local, assignment-scoped control plane. Without this
    # override Codex discovers pf.* tools but cannot call them under the
    # non-interactive `never` approval policy used by shell workers.
    args.extend(
        ["-c", 'mcp_servers.processforge.default_tools_approval_mode="approve"']
    )
    return args


def managed_hook_trust_args(project_root: Path) -> list[str]:
    """Trust hooks only when the project config contains PF handlers exclusively."""
    target = project_root / ".codex" / "hooks.json"
    adapter = Path(__file__).resolve().parent / "pf_runtime" / "codex_hooks.py"
    expected_command = f'py -3 "{adapter}"'
    required_events = {
        "SessionStart",
        "SessionEnd",
        "PostToolUse",
        "UserPromptSubmit",
        "PreCompact",
        "PostCompact",
        "Stop",
        "SubagentStop",
    }
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    hooks = payload.get("hooks") if isinstance(payload, dict) else None
    if not isinstance(hooks, dict) or not required_events.issubset(hooks):
        return []
    found_events: set[str] = set()
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            return []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                return []
            for handler in handlers:
                if not isinstance(handler, dict) or handler.get("type") != "command":
                    return []
                if str(handler.get("command") or "") != expected_command:
                    return []
                if str(handler.get("commandWindows") or "") != expected_command:
                    return []
                found_events.add(str(event))
    if not required_events.issubset(found_events):
        return []
    return ["--dangerously-bypass-hook-trust"]


def prompt_payload(
    worker_prompt: Path,
    capsule: Path,
    workspace_access: Path,
    prepared: dict[str, Any] | None = None,
) -> str:
    """Build the worker prompt and its authorized context references."""
    introduction = (
        read_text(worker_prompt).rstrip()
        if prepared is None
        else "\n".join(
            [
                "You are a worker executing exactly the immutable prepared input below.",
                "Use only its scope, actions, outputs, inline inputs and explicitly declared file references.",
                "Metadata-only grants do not authorize body reads. Do not copy private paths into public reports.",
                "Do not bootstrap ProcessForge, start another Work, reselect the process or rebuild context.",
                "No ProcessForge MCP connection is required. Stop and report if scope or input is insufficient.",
            ]
        )
    )
    return "\n".join(
        [
            introduction,
            "",
            "## Output Delivery Contract",
            "",
            "Your final response is captured verbatim as the assignment's expected report artifact.",
            "Return only the complete report content in the requested format; do not say that you saved it, link to it, or add a conversational preface.",
            "For a read-only assignment, do not attempt to write the report file yourself.",
            "",
            "## Prepared Execution Input" if prepared else "## Assignment Capsule",
            "",
            json.dumps(prepared, ensure_ascii=False, sort_keys=True)
            if prepared
            else read_text(capsule).rstrip(),
            "",
            *(
                ["## Workspace Access File", "", str(workspace_access)]
                if prepared is None
                else []
            ),
            "",
        ]
    )


def capture_worker_input(payload_text: str, output: Path) -> dict[str, Any]:
    """Persist the exact PF-owned launch payload before starting Codex.

    The raw envelope is private.  The derived system message deliberately
    contains only stable ids, a digest and a repository-relative report ref.
    """
    import processforge as core
    from pf_runtime import host
    from pf_runtime.provider_adapters import worker_input_summary

    project_root = Path(os.environ.get("PF_PROJECT_ROOT") or Path.cwd()).resolve()
    run_id = str(
        os.environ.get("PF_RUN_ID") or os.environ.get("PF_WORKER_RUN_ID") or ""
    )
    task_id = str(
        os.environ.get("PF_TASK_ID") or os.environ.get("PF_WORKER_TASK_ID") or ""
    )
    attempt = str(os.environ.get("PF_WORKER_ATTEMPT") or "1")
    if not run_id or not task_id:
        # The helper remains usable by the pre-existing direct CLI smoke.  A
        # prepared ProcessForge worker always has both ids and therefore
        # cannot silently bypass the fail-closed ingress capture below.
        if os.environ.get("PF_AGENT_RUN_DIR"):
            raise SystemExit("FAIL: PF worker input capture requires run and task ids")
        return {"accepted": True, "chat_message_ids": []}
    try:
        expected_report = output.resolve().relative_to(project_root).as_posix()
    except ValueError as exc:
        raise SystemExit(
            "FAIL: expected report must remain inside the project"
        ) from exc
    payload_hash = "sha256:" + hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
    session_id = f"pf-worker:{run_id}:{task_id}:attempt:{attempt}"
    summary = worker_input_summary(
        run_id, task_id, attempt, payload_hash, expected_report
    )
    agent_run_dir_raw = os.environ.get("PF_AGENT_RUN_DIR") or ""
    if not agent_run_dir_raw:
        raise SystemExit("FAIL: PF worker input capture requires PF_AGENT_RUN_DIR")
    agent_run_dir = Path(agent_run_dir_raw).resolve()
    expected_run_dir = (
        project_root
        / ".pf"
        / "runtime"
        / "agent-runs"
        / core.safe_id(run_id, "run")
        / core.safe_id(task_id, "task")
    )
    if agent_run_dir != expected_run_dir.resolve():
        raise SystemExit(
            "FAIL: PF worker input capture run directory does not match run/task identity"
        )
    input_contract = {
        "schema_version": 1,
        "run_id": run_id,
        "task_id": task_id,
        "attempt": attempt,
        "stdin_payload_hash": payload_hash,
        "expected_report": expected_report,
        "summary": summary,
    }
    contract_path = agent_run_dir / "worker-input-contract.json"
    from processforge_core.maintenance.temporary_disposal import atomic_staging

    with atomic_staging(contract_path) as contract_tmp:
        text = json.dumps(input_contract, ensure_ascii=False, sort_keys=True) + "\n"
        written = contract_tmp.write_text(text, encoding="utf-8")
        if type(written) is not int or written != len(text):
            raise OSError("short_write")
        contract_tmp.replace(contract_path)
    envelope = {
        "provider": "processforge",
        "adapter": "pf-codex-exec-worker",
        "native_event_type": "WorkerPromptPayloadSubmitted",
        "native_event_id": f"worker-input:{run_id}:{task_id}:attempt:{attempt}",
        "native_id_scope": "project",
        "native_event_id_stable": True,
        "source_session_id": session_id,
        "source_project_ref": str(project_root),
        "payload_version": "1",
        "raw_payload": {
            "run_id": run_id,
            "task_id": task_id,
            "attempt": attempt,
            "stdin_payload": payload_text,
            "stdin_payload_hash": payload_hash,
            "expected_report": expected_report,
        },
        "derived_conversation_messages": [
            {
                "message_role": "system",
                "participant": {
                    "id": "processforge-runtime",
                    "type": "agent",
                    "role": "worker_launcher",
                },
                "session_id": session_id,
                "turn_id": f"worker-turn:{run_id}:{task_id}:attempt:{attempt}",
                "content": summary,
                "content_source": {
                    "kind": "pf_codex_exec_input",
                    "provider": "processforge",
                    "adapter": "pf-codex-exec-worker",
                    "native_event_type": "WorkerPromptPayloadSubmitted",
                    "content_provenance": "pf_owned_safe_summary",
                },
                "delivery": {"state": "complete", "sequence": 0, "final": True},
            }
        ],
    }
    workplace_root = core.resolve_workplace_root(None, project_root=project_root)
    result = host.ingest_event(envelope, workplace_root, core)
    if not result.get("accepted") or len(result.get("chat_message_ids") or []) != 1:
        raise SystemExit("FAIL: PF worker input conversation capture was not accepted")
    return result


def write_heartbeat(
    path: Path | None, status: str, extra: dict[str, Any] | None = None
) -> None:
    """Publish a heartbeat when the worker has a heartbeat destination."""
    if not path:
        return
    payload = {"schema_version": 1, "status": status, **(extra or {})}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def write_exit_contract(path: Path | None, returncode: int) -> None:
    """Publish the durable completion fact required by detached Inspector runs."""
    if not path:
        return
    status = "completed" if returncode == 0 else "failed"
    payload = {"schema_version": 1, "exit_code": returncode, "status": status}
    path.parent.mkdir(parents=True, exist_ok=True)
    from pf_native_control import receipt_staging

    with receipt_staging(path) as tmp:
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        written = tmp.write_text(text, encoding="utf-8")
        if type(written) is not int or written != len(text):
            raise OSError("short_write")
        os.replace(tmp, path)


class ManagedUsageCapture:
    """Persist attempt receipts even if optional accounting storage is unavailable."""

    def __init__(
        self, project_root: Path, output: Path, model: str, *, configuration: Any = None
    ) -> None:
        """Bind the execution guard to the worker's prepared project scope."""
        self.project_root = project_root
        self.output = output
        self.model = model
        self.configuration = configuration
        self.receipt: Any = None
        self.directory: Path | None = None
        self.started = datetime.now(timezone.utc)
        self.monotonic_start = time.monotonic()
        self.binding: Any = None
        self.composition: Any = None
        self.timing: dict[str, Any] = {}

    def _error(self, phase: str) -> None:
        """Emit bounded safe evidence; never expose exception text or change exit."""
        payload = {
            "schema_version": 1,
            "status": "backlog",
            "error": "usage_collection_failed",
            "phase": phase,
        }
        print(json.dumps(payload), file=sys.stderr)
        if self.directory is not None:
            try:
                self._write_json("collection-error.json", payload)
            except OSError:
                pass

    def _write_json(self, name: str, data: dict[str, Any]) -> None:
        if self.directory is None:
            raise AssertionError("Accounting capture requires its receipt directory")
        path = self.directory / name
        from processforge_core.maintenance.temporary_disposal import atomic_staging

        with atomic_staging(path) as temporary:
            text = json.dumps(data, sort_keys=True) + "\n"
            with temporary.open("w", encoding="utf-8") as stream:
                written = stream.write(text)
                if type(written) is not int or written != len(text):
                    raise OSError("short_write")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)

    def begin(self) -> Any:
        """Start one attempt-local JSON stream without truncating prior evidence."""
        try:
            attempt = int(os.environ.get("PF_WORKER_ATTEMPT") or "1")
            run = (
                os.environ.get("PF_RUN_ID")
                or os.environ.get("PF_WORKER_RUN_ID")
                or None
            )
            task = (
                os.environ.get("PF_TASK_ID")
                or os.environ.get("PF_WORKER_TASK_ID")
                or None
            )
            run_directory = os.environ.get("PF_AGENT_RUN_DIR")
            directory = Path(run_directory) if run_directory else self.output.parent
            suffix = str(attempt) if run_directory else uuid4().hex
            capture_directory = directory / ("usage-attempt-" + suffix)
            capture_directory.mkdir(parents=True, exist_ok=False)
            self.directory = capture_directory
            self.receipt = (self.directory / "codex.jsonl").open("xb")
            # Reset immediately before subprocess execution. Timing is never
            # sourced from Ledger presence or added to a parent interval.
            self.started = datetime.now(timezone.utc)
            self.monotonic_start = time.monotonic()
            identity = {
                "run_id": run,
                "assignment_id": task,
                "attempt": attempt if task else None,
            }
            source_id = (
                "codex-"
                + hashlib.sha256(
                    json.dumps(
                        {
                            **identity,
                            "project_ref": str(self.project_root.resolve()),
                            "direct": suffix if not run_directory else None,
                        },
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
            )
            session_id = "pf-worker-" + source_id
            self.timing = {
                "schema_version": 1,
                "source_id": source_id,
                "start": self.started.isoformat(),
                "wall_end": None,
                "elapsed_seconds": None,
                "revision": 0,
                "attribution": None,
            }
            self._write_json("timing.json", self.timing)
            from processforge_core.accounting.binding import CollectionBinding
            from processforge_core.accounting.composition import WorkplaceAccounting
            from processforge_core.accounting.model import Attribution

            self.composition = WorkplaceAccounting.discover(
                self.project_root, configuration=self.configuration
            )
            origin_id = self.composition.ensure_identity()
            attr = Attribution(
                project_id=self.composition.project_id,
                agent_instance_id=session_id,
                session_id=session_id,
                provider="codex",
                model=self.model,
                run_id=run,
                assignment_id=task,
                attempt=attempt if task else None,
            )
            self.binding = CollectionBinding(
                origin_id=origin_id,
                source_id=source_id,
                profile="codex-exec-v1",
                attribution=attr,
                observed_at=self.started,
            )
            self._write_json(
                "binding.json",
                {
                    "schema_version": 1,
                    "primary_records": True,
                    "origin_id": origin_id,
                    "source_id": source_id,
                    "profile": "codex-exec-v1",
                    "attribution": vars(attr),
                    "observed_at": self.started.isoformat(),
                },
            )
            self.timing["attribution"] = vars(attr)
            self._write_json("timing.json", self.timing)
            from processforge_core.accounting.collectors import import_timing

            service = self.composition.service(create=True)
            if service is None:
                raise AssertionError("Accounting capture requires a writable store")
            # Publish an unknown-duration open revision before optional setup
            # finishes; final revision measures only the subprocess invocation.
            import_timing(self.directory / "timing.json", self.binding, service)
        except Exception:
            self._error("capture_start")
        return self.receipt

    def start_execution(self) -> None:
        """Start the monotonic measurement after optional accounting setup."""
        # Pair observations without metadata I/O between them. The persisted
        # open revision remains an unknown-duration capture until finish writes
        # the actual execution endpoints; it never invents a crash duration.
        self.started = datetime.now(timezone.utc)
        self.monotonic_start = time.monotonic()
        if self.timing:
            self.timing["start"] = self.started.isoformat()
            self.timing["revision"] = 1

    def finish(self) -> None:
        """Close receipts then normalize usage/time without affecting worker exit."""
        elapsed = time.monotonic() - self.monotonic_start
        wall_end = datetime.now(timezone.utc)
        try:
            if self.receipt is not None:
                self.receipt.flush()
                os.fsync(self.receipt.fileno())
                self.receipt.close()
            if self.directory is None or not self.timing:
                return
            self.timing.update(
                wall_end=wall_end.isoformat(), elapsed_seconds=elapsed, revision=2
            )
            self._write_json("timing.json", self.timing)
            if self.binding is None or self.composition is None:
                self._error("binding_unavailable")
                return
            from processforge_core.accounting.collectors import (
                ProviderCollector,
                import_timing,
            )

            service = self.composition.service(create=True)
            if service is None:
                raise AssertionError("Accounting capture requires a writable store")
            import_timing(self.directory / "timing.json", self.binding, service)
            result = ProviderCollector().collect(
                self.directory / "codex.jsonl", self.binding, service
            )
            self._write_json("collection.json", result.to_dict())
        except Exception:
            self._error("capture_finish")


def main() -> int:
    """Run the prepared Codex worker and record its outcome."""
    from pf_native_control import NativeControlError

    try:
        return _main_in_operation()
    except NativeControlError:
        print("FAIL: execution_activity_unknown", file=sys.stderr)
        return 125


def _main_in_operation() -> int:
    from pf_native_control import operation_lease

    with operation_lease():
        parser = argparse.ArgumentParser()
        parser.add_argument("--worker-prompt", required=True)
        parser.add_argument("--capsule", required=True)
        parser.add_argument("--workspace-access", required=True)
        parser.add_argument("--output", required=True)
        parser.add_argument("--heartbeat")
        args = parser.parse_args()

        worker_prompt = Path(args.worker_prompt).expanduser().resolve()
        capsule = Path(args.capsule).expanduser().resolve()
        workspace_access = Path(args.workspace_access).expanduser().resolve()
        output = Path(args.output).expanduser().resolve()
        heartbeat = (
            Path(args.heartbeat).expanduser().resolve() if args.heartbeat else None
        )
        exit_contract = (
            Path(os.environ["PF_AGENT_EXIT_PATH"]).expanduser().resolve()
            if os.environ.get("PF_AGENT_EXIT_PATH")
            else None
        )

        source = str(_native_root / "src")
        if source not in sys.path:
            sys.path.insert(0, source)
        from processforge_core.runtime.codex_catalog import codex_preferences

        model, effort = codex_preferences(os.environ)
        sandbox = os.environ.get("PF_CODEX_SANDBOX") or "read-only"
        memories = (os.environ.get("PF_CODEX_MEMORIES") or "false").strip().lower()
        if memories not in {"true", "false"}:
            raise SystemExit("FAIL: PF_CODEX_MEMORIES must be true or false")
        project_root = os.environ.get("PF_PROJECT_ROOT") or str(Path.cwd())
        prepared = None
        configuration = None
        prepared_path = os.environ.get("PF_PREPARED_INPUT_FILE")
        if prepared_path:
            from prepared_executor import ExecutorError, load_and_validate_manifest

            try:
                prepared = load_and_validate_manifest(
                    argparse.Namespace(
                        prepared_input=prepared_path,
                        prepared_sha256=os.environ.get("PF_PREPARED_INPUT_SHA256", ""),
                    ),
                    dict(os.environ),
                )
                src = str(Path(__file__).resolve().parents[1] / "src")
                if src not in sys.path:
                    sys.path.insert(0, src)
                from processforge_core.runtime.command import (
                    load_configuration_snapshot,
                )

                configuration = load_configuration_snapshot(
                    prepared, Path(prepared_path), dict(os.environ)
                )
                if (
                    Path(project_root) / prepared["input"]["capsule"]["path"]
                ).resolve() != capsule:
                    raise ValueError("prepared_capsule_pointer_mismatch")
                report = prepared["input"]["outputs"]["expected_report"]["artifact"]
                if (Path(project_root) / report).resolve() != output:
                    raise ValueError("prepared_report_pointer_mismatch")
            except (ExecutorError, KeyError, TypeError, ValueError) as exc:
                raise SystemExit("FAIL: prepared input invalid: " + str(exc)) from exc
        elif os.environ.get("PF_AGENT_RUN_DIR"):
            raise SystemExit("FAIL: prepared_input_required")
        execution_receipts = None
        if any(name.startswith("PF_EXECUTION_") for name in os.environ):
            if prepared is None or heartbeat is None or exit_contract is None:
                raise SystemExit("FAIL: execution_identity_conflict")
            from prepared_executor import ExecutionReceipts

            execution_receipts = ExecutionReceipts(
                dict(os.environ), prepared, heartbeat, exit_contract
            )
        # Prepared references authorize exact material, never a whole external
        # directory. Native readers can consume the declared references directly.
        add_dirs = [] if prepared else resolved_workspace_dirs(workspace_access)
        extra_read_dir = os.environ.get("PF_CODEX_EXTRA_READ_DIR")
        if extra_read_dir and not prepared:
            extra = Path(extra_read_dir).expanduser()
            if extra.exists():
                add_dirs.append(extra)

        project_path = Path(project_root).expanduser().resolve()
        command = [codex_executable(), *managed_hook_trust_args(project_path), "exec"]
        command.append("--skip-git-repo-check")
        if model:
            command.extend(["-m", model])
        command.extend(["--sandbox", sandbox, "--cd", project_root])
        config_args = codex_config_args(effort=effort, memories=memories)
        command.extend(config_args)
        for path in add_dirs:
            command.extend(["--add-dir", str(path)])
        command.extend(["--json", "-o", str(output), "-"])

        output.parent.mkdir(parents=True, exist_ok=True)
        if execution_receipts is not None:
            execution_receipts.heartbeat_receipt("starting")
        else:
            write_heartbeat(
                heartbeat,
                "starting",
                {"model": model, "workspace_dirs": [str(path) for path in add_dirs]},
            )
        # Codex CLI reads its stdin as UTF-8.  ``text=True`` would encode this
        # payload with the Windows console/code-page default, corrupting a valid
        # non-ASCII assignment (for example a Russian project path) before the
        # CLI receives it.  Supply explicit UTF-8 bytes instead.
        payload_text = prompt_payload(
            worker_prompt, capsule, workspace_access, prepared
        )
        capture_worker_input(payload_text, output)
        src_root = str(Path(__file__).resolve().parents[1] / "src")
        if src_root not in sys.path:
            sys.path.insert(0, src_root)
        from processforge_core import diagnostics

        logger = diagnostics.for_project(
            project_path, run_id=os.environ.get("PF_RUN_ID")
        )
        with diagnostics.operation(
            logger,
            "worker",
            "worker.subprocess",
            run_id=os.environ.get("PF_RUN_ID"),
            assignment_id=os.environ.get("PF_TASK_ID"),
            attempt=os.environ.get("PF_WORKER_ATTEMPT"),
            build=diagnostics.identity_for(logger, __file__),
        ):
            usage_capture = ManagedUsageCapture(
                project_path, output, model, configuration=configuration
            )
            receipt = usage_capture.begin()
            usage_capture.start_execution()
            try:
                from pf_native_control import spawn_owned
                from prepared_executor import _terminate_and_wait

                from processforge_core.prepared.command import scratch_environment

                child_environment = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith(("PF_EXECUTION_", "PF_NATIVE_JOB_"))
                }
                if prepared is not None:
                    child_environment = scratch_environment(prepared, child_environment)
                # The native launcher adapts a selected Windows batch shim
                # before CreateProcess, within the same suspended Job fence.
                native = spawn_owned(
                    command,
                    worker_role="target",
                    stdin=subprocess.PIPE,
                    stdout=receipt,
                    env=child_environment,
                )
                try:
                    native.communicate(payload_text.encode("utf-8"))
                    job = getattr(native, "native_job", None)
                    if job is not None:
                        import time

                        while job.active():
                            time.sleep(0.05)
                        job.close()
                    returncode = native.returncode
                    if returncode is None:
                        raise AssertionError("The completed child has no exit code")
                    result: subprocess.CompletedProcess[bytes] = (
                        subprocess.CompletedProcess(command, returncode)
                    )
                except BaseException:
                    _terminate_and_wait(native)
                    raise
            finally:
                usage_capture.finish()
            diagnostics.emit(
                "error" if result.returncode else "info",
                "worker.exit",
                {"exit_code": result.returncode},
                component="worker",
            )
        if execution_receipts is not None:
            execution_receipts.exit_receipt(int(result.returncode))
            execution_receipts.heartbeat_receipt(
                "completed" if result.returncode == 0 else "failed"
            )
        else:
            write_exit_contract(exit_contract, int(result.returncode))
            write_heartbeat(
                heartbeat,
                "completed" if result.returncode == 0 else "failed",
                {"exit_code": result.returncode},
            )
        if prepared is not None and getattr(native, "native_job", None) is not None:
            from processforge_core.prepared.command import release_scratch

            release_scratch(prepared, tree_absent=True, evidence_finalized=True)
        return int(result.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
