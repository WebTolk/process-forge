"""Thin Codex lifecycle-hook adapter for the local PF Runtime.

It converts documented hook facts into normalized events and deliberately
returns success when the current directory is not a ProcessForge project.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

# Capture the stdlib-only native leaf before any Core/adapter import. Python's
# -B flag does not prevent execution of an existing unchecked bytecode cache.
_native_root = Path(__file__).absolute().parents[2]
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


_RUNTIME_BOOTSTRAP: Any | None = None

EVENTS = {
    "SessionStart": {
        "startup": "agent.session.started",
        "resume": "agent.session.resumed",
        "clear": "agent.session.started",
        "compact": "agent.session.compacted",
    },
    "SessionEnd": {"default": "agent.session.ended"},
    "PreCompact": {"default": "agent.session.compaction.started"},
    "PostCompact": {"default": "agent.session.compacted"},
    "PostToolUse": {"default": "agent.command.completed"},
}


def runtime_bootstrap() -> Any:
    """Load Core integration dependencies for the Codex hooks adapter."""
    global _RUNTIME_BOOTSTRAP
    if _RUNTIME_BOOTSTRAP is None:
        repo_root = Path(__file__).resolve().parents[2]
        module_name = "processforge_core.bootstrap"
        module = sys.modules.get(module_name)
        if module is None:
            bootstrap_path = repo_root / "src" / "processforge_core" / "bootstrap.py"
            spec = importlib.util.spec_from_file_location(module_name, bootstrap_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"could not load bootstrap module: {bootstrap_path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        _RUNTIME_BOOTSTRAP = module.bootstrap_runtime(__file__)
    return _RUNTIME_BOOTSTRAP


def normalized_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Derive the normalized event for a supported Codex hook."""
    hook = str(payload.get("hook_event_name") or "")
    mapping = EVENTS.get(hook)
    if not mapping:
        return None
    source = str(payload.get("source") or "startup")
    event_type = mapping.get(source) or mapping.get("default")
    cwd = str(payload.get("cwd") or "")
    session_id = str(payload.get("session_id") or "")
    if not event_type or not cwd or not session_id:
        return None
    tool_name = str(payload.get("tool_name") or "")
    data = {
        key: payload[key]
        for key in (
            "turn_id",
            "tool_name",
            "tool_use_id",
            "model",
            "permission_mode",
            "reason",
        )
        if payload.get(key) not in (None, "")
    }
    if hook == "PostToolUse" and tool_name and tool_name != "Bash":
        event_type = "agent.tool.completed"
    event_id = f"codex:{hook}:{session_id}:{payload.get('turn_id', '')}:{payload.get('tool_use_id', '')}"
    # Keep the historical startup ID stable while separating later lifecycle
    # facts. Hook input has no documented stable occurrence ID; identical
    # resume deliveries remain indistinguishable and therefore idempotent.
    if hook == "SessionStart" and source != "startup":
        event_id += f":{source}"
    return {
        "schema_version": 1,
        "event_type": event_type,
        "event_id": event_id,
        "project_root": cwd,
        "session_id": session_id,
        "agent_id": "codex",
        "source": {
            "adapter": "codex-hooks",
            "agent": "codex",
            "session_id": session_id,
        },
        "payload": data,
    }


def native_envelope(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Build a raw Codex envelope; mapping stays in this thin adapter."""
    cwd = str(payload.get("cwd") or "")
    hook = str(payload.get("hook_event_name") or "Unknown")
    if not cwd:
        return None
    envelope: dict[str, Any] = {
        "provider": "codex",
        "adapter": "codex-hooks",
        "native_event_type": hook,
        # Codex hook input has no documented stable delivery identifier.
        "native_event_id": None,
        "native_id_scope": "session",
        "native_event_id_stable": False,
        "source_session_id": str(payload.get("session_id") or "") or None,
        "source_project_ref": cwd,
        "payload_version": "codex-hooks.v1",
        "raw_payload": dict(payload),
        # Existing normalization is deliberately attached rather than moved
        # into Host/Core, so other providers need no core changes.
        "derived_event": normalized_event(payload),
    }
    prompt = payload.get("prompt")
    if (
        hook == "UserPromptSubmit"
        and isinstance(prompt, str)
        and prompt.strip()
        and envelope["source_session_id"]
    ):
        envelope["derived_conversation_messages"] = [
            {
                "message_role": "user",
                "participant": {"id": "operator", "type": "human", "role": "operator"},
                "session_id": envelope["source_session_id"],
                "turn_id": str(payload.get("turn_id") or "") or None,
                "content": prompt,
                "content_source": {
                    "kind": "codex_hook",
                    "provider": "codex",
                    "adapter": "codex-hooks",
                    "native_event_type": "UserPromptSubmit",
                    "content_provenance": "provider_payload",
                },
                "delivery": {"state": "complete", "sequence": 0, "final": True},
            }
        ]
    assistant_message = payload.get("last_assistant_message")
    if (
        hook in {"Stop", "SubagentStop", "SessionEnd"}
        and isinstance(assistant_message, str)
        and assistant_message.strip()
        and envelope["source_session_id"]
    ):
        is_subagent = hook == "SubagentStop"
        agent_id = str(payload.get("agent_id") or "")
        participant_id = (
            f"subagent:{agent_id}"
            if is_subagent and agent_id
            else ("subagent" if is_subagent else "codex")
        )
        envelope.setdefault("derived_conversation_messages", []).append(
            {
                "message_role": "assistant",
                "participant": {
                    "id": participant_id,
                    "type": "subagent" if is_subagent else "agent",
                    "role": "subagent" if is_subagent else "assistant",
                },
                "session_id": envelope["source_session_id"],
                "turn_id": str(payload.get("turn_id") or "") or None,
                "content": assistant_message,
                "content_source": {
                    "kind": "codex_hook",
                    "provider": "codex",
                    "adapter": "codex-hooks",
                    "native_event_type": hook,
                    "content_provenance": "provider_payload",
                },
                "delivery": {"state": "complete", "sequence": 1, "final": True},
            }
        )
    return envelope


def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an admitted Codex hook through the local integration."""
    from pf_native_control import operation_lease

    with operation_lease():
        project_ref = str(payload.get("cwd") or "")
        if not project_ref:
            return {"status": "ignored"}
        runtime = runtime_bootstrap()
        core = runtime.core
        host = runtime.host
        service = runtime.service
        project_root = Path(project_ref).expanduser()
        try:
            from processforge_core.work.consistency import RunTaskInputReader

            RunTaskInputReader().require_flow_root(project_root)
        except SystemExit:
            return {"status": "ignored", "reason": "not_processforge_project"}

        # Prefer the active Runtime so hook delivery shares its authenticated IPC,
        # lifecycle record and operator journal.  A hook must remain advisory: an
        # unavailable daemon must not fail or delay the Codex turn, so fall back to
        # the durable Host/Core path that was used before the daemon was started.
        workplace_root = core.resolve_workplace_root(None, project_root=project_root)
        _configuration, collect = host.hook_configuration(
            project_root, workplace_root, core
        )
        if not collect:
            return host.ignored_hook()
        envelope = native_envelope(payload)
        if not envelope:
            return {"status": "ignored"}
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = service.runtime_request(
                    argparse.Namespace(workplace=str(workplace_root), json=True),
                    core,
                    "/event",
                    envelope,
                )
            if exit_code == 0:
                body = (
                    json.loads(output.getvalue()) if output.getvalue().strip() else {}
                )
                if isinstance(body, dict) and body.get("routing_status") in {
                    "ignored",
                    "denied",
                }:
                    return {**body, "status": "ignored", "transport": "runtime"}
                return {"status": "delivered", "transport": "runtime"}
        except (OSError, SystemExit, ValueError):
            pass

        with contextlib.redirect_stdout(io.StringIO()):
            result = host.ingest_event(envelope, None, core)
        if result.get("routing_status") in {"ignored", "denied"}:
            return {**result, "status": "ignored", "transport": "ledger-fallback"}
        return {"status": "delivered", "transport": "ledger-fallback", **result}


def main() -> int:
    """Read and handle the native Codex hook input."""
    from pf_native_control import NativeControlError, operation_lease

    try:
        payload = json.load(sys.stdin)
    except (Exception, SystemExit):
        return 0
    try:
        with operation_lease():
            return _main_in_operation(payload)
    except NativeControlError:
        hook = (
            str(payload.get("hook_event_name") or "")
            if isinstance(payload, dict)
            else ""
        )
        if hook in {"Stop", "SubagentStop"}:
            print("{}")
        return 0


def _main_in_operation(payload: Any) -> int:
    from pf_native_control import operation_lease

    with operation_lease():
        src_root = str(Path(__file__).resolve().parents[2] / "src")
        if src_root not in sys.path:
            sys.path.insert(0, src_root)
        from processforge_core import diagnostics

        hook = ""
        debug = os.environ.get("PF_CODEX_HOOK_DEBUG") == "1"
        options = (
            diagnostics.invocation_options("diagnostic", sink="stderr") if debug else {}
        )
        logger = diagnostics.for_project(Path.cwd(), invocation=options)
        if logger is diagnostics.NULL and (debug or os.environ.get("PF_DIAGNOSTICS")):
            logger = diagnostics.for_stderr(options)
        try:
            hook = (
                str(payload.get("hook_event_name") or "")
                if isinstance(payload, dict)
                else ""
            )
            if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                logger = diagnostics.for_project(
                    Path(payload["cwd"]),
                    session_id=payload.get("session_id"),
                    invocation=options,
                )
                if logger is diagnostics.NULL and (
                    debug or os.environ.get("PF_DIAGNOSTICS")
                ):
                    logger = diagnostics.for_stderr(options)
            with diagnostics.operation(
                logger,
                "hooks",
                "hook.dispatch",
                session_id=payload.get("session_id")
                if isinstance(payload, dict)
                else None,
                build=diagnostics.identity_for(logger, __file__),
            ):
                result = dispatch(payload if isinstance(payload, dict) else {})
            # Stop and SubagentStop require a JSON result on stdout.  An empty
            # object is a neutral protocol response: this observer never blocks,
            # rewrites, or continues a Codex session.
            hook = (
                str(payload.get("hook_event_name") or "")
                if isinstance(payload, dict)
                else ""
            )
            if hook in {"Stop", "SubagentStop"}:
                print("{}")
            elif hook == "SessionStart" and result.get("status") == "delivered":
                session_id = str(payload.get("session_id") or "")
                # This is a non-controlling handoff of the already Ledger-bound
                # identifier.  It lets the current Codex turn call session MCP
                # tools without searching private PF state or guessing a path.
                print(
                    json.dumps(
                        {
                            "hookSpecificOutput": {
                                "hookEventName": "SessionStart",
                                "additionalContext": f"ProcessForge session id: {session_id}. Use it only with pf.session_* tools for this project.",
                            }
                        },
                        ensure_ascii=False,
                    )
                )
            logger.log(
                "debug",
                "hook.result",
                {
                    "status": result.get("status"),
                    "transport": result.get("transport"),
                    "reason": result.get("reason"),
                    "normalized_event_count": len(
                        result.get("normalized_event_ids") or []
                    ),
                },
                component="hooks",
                code="hook.result",
            )
        except Exception as exc:  # hooks are observation, never a Codex failure point
            if hook in {"Stop", "SubagentStop"}:
                print("{}")
            logger.log(
                "error",
                "hook.ignored",
                {"exception": exc},
                component="hooks",
                code="hook.ignored",
            )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
