#!/usr/bin/env python3
"""Run a Google Antigravity CLI (`agy`) worker from a ProcessForge prompt and capsule."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess  # nosec B404
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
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
    if getattr(_native_module, "_PUBLICATION_SEAL", None) is not None:
        raise getattr(_native_module, "NativeControlError")()
    _native_entry = None
else:
    _native_entry = getattr(_native_module, "bootstrap_entry")(
        _native_root, trusted_leaf=_captured_native_source
    )

_TOOL_DIR = Path(__file__).resolve().parent
if str(_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOL_DIR))
_SRC_DIR = _native_root / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from agy_catalog import resolve_agy_executable  # noqa: E402

VALID_CLI_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}


def read_text(path: Path) -> str:
    """Read a UTF-8 text file or return an empty string if absent."""
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def resolved_workspace_dirs(workspace_access: Path) -> list[Path]:
    """Resolve readable workspace directories for legacy (unprepared) worker calls."""
    if not workspace_access.is_file():
        return []
    try:
        data = json.loads(workspace_access.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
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


def map_cli_effort(effort: str) -> str:
    """Map ProcessForge reasoning effort into an `agy --effort` option."""
    norm = str(effort or "").strip().lower()
    if not norm:
        return ""
    if norm == "minimal":
        return "none"
    if norm in VALID_CLI_EFFORTS:
        return norm
    raise SystemExit(f"FAIL: unsupported Antigravity reasoning effort: {effort}")


def map_api_thinking_budget(effort: str) -> int:
    """Map reasoning effort into Gemini API `thinkingBudget` token counts."""
    norm = str(effort or "").strip().lower()
    if norm in {"minimal", "none"}:
        return 0
    if norm == "low":
        return 1024
    if norm == "medium":
        return 8192
    if norm == "high":
        return 24576
    if norm in {"xhigh", "max"}:
        return 32768
    return -1


def sandbox_enabled(raw_sandbox: str) -> bool:
    """Return True when the worker should pass `--sandbox` to `agy`."""
    norm = str(raw_sandbox or "read-only").strip().lower()
    return norm not in {
        "off",
        "none",
        "false",
        "0",
        "danger-full-access",
        "workspace-write",
    }


def prompt_payload(
    worker_prompt: Path,
    capsule: Path,
    workspace_access: Path,
    prepared: dict[str, Any] | None = None,
) -> str:
    """Build the canonical worker prompt and output delivery contract."""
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


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_heartbeat(
    path: Path | None, status: str, extra: dict[str, Any] | None = None
) -> None:
    """Publish a schema-versioned heartbeat file when configured."""
    if not path:
        return
    payload: dict[str, Any] = {"schema_version": 1, "status": status, **(extra or {})}
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def write_exit_contract(path: Path | None, returncode: int) -> None:
    """Publish the durable completion fact required by detached Inspector runs."""
    if not path:
        return
    status = "completed" if returncode == 0 else "failed"
    payload = {"schema_version": 1, "exit_code": int(returncode), "status": status}
    path.parent.mkdir(parents=True, exist_ok=True)
    from pf_native_control import receipt_staging

    with receipt_staging(path) as tmp:
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        written = tmp.write_text(text, encoding="utf-8")
        if type(written) is not int or written != len(text):
            raise OSError("short_write")
        os.replace(tmp, path)


def capture_worker_input(payload_text: str, output: Path) -> dict[str, Any]:
    """Persist the exact PF-owned launch payload before starting Antigravity."""
    import processforge as core
    from pf_runtime import host
    from pf_runtime.builtin_provider_adapters import DEFAULT_ADAPTER_REGISTRY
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

    if DEFAULT_ADAPTER_REGISTRY.resolve(
        {"provider": "processforge", "adapter": "pf-agy-exec-worker"}
    ):
        adapter_name, content_kind = "pf-agy-exec-worker", "pf_agy_exec_input"
    else:
        adapter_name, content_kind = "pf-codex-exec-worker", "pf_codex_exec_input"

    envelope = {
        "provider": "processforge",
        "adapter": adapter_name,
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
                    "kind": content_kind,
                    "provider": "processforge",
                    "adapter": adapter_name,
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


def build_agy_command(
    *,
    agy_bin: str,
    model: str,
    cli_effort: str,
    use_sandbox: bool,
    add_dirs: list[Path],
    print_timeout: str,
) -> list[str]:
    """Build the verified `agy` stream-json command vector."""
    command = [
        agy_bin,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        model,
        "--disable-slash-commands",
    ]
    if cli_effort:
        command.extend(["--effort", cli_effort])
    if use_sandbox:
        command.append("--sandbox")
    if print_timeout:
        command.extend(["--print-timeout", print_timeout])
    for directory in add_dirs:
        command.extend(["--add-dir", str(directory)])
    return command


def parse_stream_json_events(
    raw_stdout: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Parse NDJSON stdout lines from `agy` and locate the terminal result payload."""
    events: list[dict[str, Any]] = []
    terminal_result: dict[str, Any] | None = None
    for line in raw_stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        events.append(obj)
        if obj.get("event") == "result" or obj.get("type") == "result":
            nested = obj.get("result")
            terminal_result = nested if isinstance(nested, dict) else obj
    return terminal_result, events


def _prepare_usage_dir(output: Path) -> Path:
    attempt = os.environ.get("PF_WORKER_ATTEMPT") or "1"
    run_dir = os.environ.get("PF_AGENT_RUN_DIR")
    base = Path(run_dir).expanduser().resolve() if run_dir else output.parent
    suffix = str(attempt) if run_dir else uuid4().hex[:12]
    usage_dir = base / f"usage-attempt-{suffix}"
    if usage_dir.exists():
        usage_dir = base / f"usage-attempt-{suffix}-{uuid4().hex[:8]}"
    usage_dir.mkdir(parents=True, exist_ok=True)
    return usage_dir


def run_via_agy_cli(
    *,
    agy_bin: str,
    model: str,
    effort: str,
    use_sandbox: bool,
    add_dirs: list[Path],
    payload_text: str,
    output: Path,
    prepared: dict[str, Any] | None,
) -> int:
    """Execute the task through `agy` CLI using NDJSON `stream-json` over UTF-8 stdio."""
    from pf_native_control import spawn_owned
    from prepared_executor import _terminate_and_wait

    from processforge_core.prepared.command import release_scratch, scratch_environment

    cli_effort = map_cli_effort(effort)
    print_timeout = (os.environ.get("PF_AGY_PRINT_TIMEOUT") or "").strip()
    command = build_agy_command(
        agy_bin=agy_bin,
        model=model,
        cli_effort=cli_effort,
        use_sandbox=use_sandbox,
        add_dirs=add_dirs,
        print_timeout=print_timeout,
    )
    stdin_payload = (
        json.dumps(
            {"event": "user", "message": {"content": payload_text}}, ensure_ascii=False
        )
        + "\n"
    )
    stdin_bytes = stdin_payload.encode("utf-8")

    child_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PF_EXECUTION_", "PF_NATIVE_JOB_"))
    }
    if prepared is not None:
        child_env = scratch_environment(prepared, child_env)

    usage_dir = _prepare_usage_dir(output)
    started = datetime.now(UTC)
    mono_start = time.monotonic()

    native = spawn_owned(
        command,
        worker_role="target",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env,
    )
    try:
        raw_out, raw_err = native.communicate(stdin_bytes)
        job = getattr(native, "native_job", None)
        if job is not None:
            while job.active():
                time.sleep(0.05)
            job.close()
        returncode = native.returncode
        if returncode is None:
            raise AssertionError("The completed child has no exit code")
    except BaseException:
        _terminate_and_wait(native)
        raise

    if prepared is not None and getattr(native, "native_job", None) is not None:
        release_scratch(prepared, tree_absent=True, evidence_finalized=True)

    elapsed = time.monotonic() - mono_start
    wall_end = datetime.now(UTC)

    stdout_text = (raw_out or b"").decode("utf-8", errors="replace")
    stderr_text = (raw_err or b"").decode("utf-8", errors="replace")
    (usage_dir / "agy.jsonl").write_text(stdout_text, encoding="utf-8")

    terminal_result, _events = parse_stream_json_events(stdout_text)
    timing = {
        "schema_version": 1,
        "provider": "antigravity",
        "mode": "cli",
        "model": model,
        "start": started.isoformat(),
        "wall_end": wall_end.isoformat(),
        "elapsed_seconds": elapsed,
        "exit_code": int(returncode),
        "usage": terminal_result.get("usage") if terminal_result else None,
        "conversation_id": (
            terminal_result.get("conversation_id") if terminal_result else None
        ),
    }
    _atomic_write_text(
        usage_dir / "timing.json",
        json.dumps(timing, indent=2, ensure_ascii=False) + "\n",
    )

    if stderr_text:
        sys.stderr.write(stderr_text)
        if not stderr_text.endswith("\n"):
            sys.stderr.write("\n")

    if (
        int(returncode) == 0
        and terminal_result
        and terminal_result.get("status") == "SUCCESS"
    ):
        response_text = str(terminal_result.get("response") or "")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(response_text, encoding="utf-8")
        return 0

    if terminal_result and terminal_result.get("error"):
        sys.stderr.write(f"Antigravity CLI error: {terminal_result['error']}\n")
    elif int(returncode) == 0:
        sys.stderr.write(
            "Antigravity CLI did not emit a terminal SUCCESS result event.\n"
        )
        return 1
    return int(returncode) or 1


def _proxy_opener() -> urllib.request.OpenerDirector:
    proxies: dict[str, str] = {}
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    if http_proxy:
        proxies["http"] = http_proxy
    if https_proxy:
        proxies["https"] = https_proxy
    if proxies:
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener()


def run_via_genai_api(model: str, payload_text: str, output: Path, effort: str) -> int:
    """Optional zero-dependency Gemini REST API fallback honoring env proxy settings."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise SystemExit(
            "FAIL: GEMINI_API_KEY or GOOGLE_API_KEY is required when running in API mode"
        )

    base_url = (
        os.environ.get("PF_AGY_API_BASE_URL")
        or "https://generativelanguage.googleapis.com"
    ).rstrip("/")
    clean_model = model.removeprefix("models/")
    url = f"{base_url}/v1beta/models/{clean_model}:generateContent"
    budget = map_api_thinking_budget(effort)
    opener = _proxy_opener()

    def _send(*, include_thinking: bool) -> tuple[int, str]:
        req_body: dict[str, Any] = {
            "contents": [{"parts": [{"text": payload_text}]}],
        }
        if include_thinking and budget >= 0:
            req_body["generationConfig"] = {"thinkingConfig": {"thinkingBudget": budget}}
        data = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with opener.open(req, timeout=300) as resp:  # nosec B310
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                err_body = err.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                err_body = str(err)
            return int(err.code), err_body
        except urllib.error.URLError as err:
            return 1, f"URLError: {err}"

        candidates = body.get("candidates") or []
        if not candidates:
            return 1, "FAIL: Empty candidates returned from Gemini API"
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(
            str(part.get("text", "")) for part in parts if isinstance(part, dict)
        )
        return 0, text

    code = 1
    text = ""
    for attempt in range(4):
        code, text = _send(include_thinking=(budget >= 0))
        if code == 400 and budget >= 0:
            code, text = _send(include_thinking=False)
        if code == 0:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text, encoding="utf-8")
            return 0
        if code in (429, 503) and attempt < 3:
            time.sleep(3 * (attempt + 1))
            continue
        break

    sys.stderr.write(f"Gemini API error (HTTP {code}): {text}\n")
    return 1


def _main_in_operation() -> int:
    from pf_native_control import operation_lease

    with operation_lease():
        parser = argparse.ArgumentParser(
            description="ProcessForge Google Antigravity CLI (agy-exec) Worker Runner"
        )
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

        model = (
            os.environ.get("PF_AGENT_MODEL")
            or os.environ.get("PF_AGY_MODEL")
            or os.environ.get("GEMINI_MODEL")
            or ""
        ).strip()
        if not model:
            raise SystemExit(
                "FAIL: Antigravity model is not configured; set PF_AGENT_MODEL or PF_AGY_MODEL"
            )

        effort = (
            os.environ.get("PF_AGY_REASONING_EFFORT")
            or os.environ.get("PF_AGENT_REASONING_EFFORT")
            or ""
        ).strip()
        use_sandbox = sandbox_enabled(os.environ.get("PF_AGY_SANDBOX") or "read-only")
        mode = (os.environ.get("PF_AGY_MODE") or "auto").strip().lower()
        if mode not in {"auto", "cli", "api"}:
            raise SystemExit(
                f"FAIL: PF_AGY_MODE must be auto, cli, or api (got {mode!r})"
            )
        allow_api_fallback = (
            os.environ.get("PF_AGY_API_FALLBACK")
            or os.environ.get("PF_AGY_USE_API")
            or ""
        ).strip().lower() in {"1", "true", "yes"}

        project_root = os.environ.get("PF_PROJECT_ROOT") or str(Path.cwd())
        project_path = Path(project_root).expanduser().resolve()

        prepared: dict[str, Any] | None = None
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

        execution_receipts: Any = None
        if any(name.startswith("PF_EXECUTION_") for name in os.environ):
            if prepared is None or heartbeat is None or exit_contract is None:
                raise SystemExit("FAIL: execution_identity_conflict")
            from prepared_executor import ExecutionReceipts

            execution_receipts = ExecutionReceipts(
                dict(os.environ), prepared, heartbeat, exit_contract
            )

        add_dirs = [] if prepared else resolved_workspace_dirs(workspace_access)

        output.parent.mkdir(parents=True, exist_ok=True)
        if execution_receipts is not None:
            execution_receipts.heartbeat_receipt("starting")
        else:
            write_heartbeat(
                heartbeat,
                "starting",
                {
                    "model": model,
                    "reasoning_effort": effort,
                    "workspace_dirs": [str(path) for path in add_dirs],
                },
            )

        payload_text = prompt_payload(worker_prompt, capsule, workspace_access, prepared)
        capture_worker_input(payload_text, output)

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
            if mode == "api":
                exit_code = run_via_genai_api(model, payload_text, output, effort)
            else:
                agy_bin = resolve_agy_executable(os.environ, project_path)
                if agy_bin:
                    exit_code = run_via_agy_cli(
                        agy_bin=agy_bin,
                        model=model,
                        effort=effort,
                        use_sandbox=use_sandbox,
                        add_dirs=add_dirs,
                        payload_text=payload_text,
                        output=output,
                        prepared=prepared,
                    )
                elif mode == "auto" and allow_api_fallback:
                    exit_code = run_via_genai_api(model, payload_text, output, effort)
                else:
                    raise SystemExit(
                        "FAIL: agy executable not found; set PF_AGY_EXECUTABLE, "
                        "install Antigravity CLI, or set PF_AGY_API_FALLBACK=1 with GEMINI_API_KEY"
                    )
            diagnostics.emit(
                "error" if exit_code else "info",
                "worker.exit",
                {"exit_code": exit_code},
                component="worker",
            )

        if execution_receipts is not None:
            execution_receipts.exit_receipt(int(exit_code))
            execution_receipts.heartbeat_receipt(
                "completed" if exit_code == 0 else "failed"
            )
        else:
            write_exit_contract(exit_contract, int(exit_code))
            write_heartbeat(
                heartbeat,
                "completed" if exit_code == 0 else "failed",
                {"exit_code": exit_code},
            )
        return int(exit_code)


def main() -> int:
    """Run the prepared Antigravity worker under PF native lease and record its outcome."""
    from pf_native_control import NativeControlError

    try:
        return _main_in_operation()
    except NativeControlError:
        print("FAIL: execution_activity_unknown", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
