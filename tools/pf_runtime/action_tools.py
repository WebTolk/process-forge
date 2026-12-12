"""Typed MCP adapters for discovery and a bounded set of existing native actions."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from processforge_core.operations.result import NativeResult


TOOL_DESCRIPTIONS = {
    "pf.actions.list": (
        "Discover supported CLI and MCP actions for the loaded Core, with query, surface and pagination filters. "
        "Supply all three Work selectors for advisory applicability to that Work."
    ),
    "pf.actions.describe": (
        "Read the argument contract, effects and preconditions of one exact action_id, such as mcp:pf.search. "
        "Supply all three Work selectors for advisory applicability to that Work."
    ),
    "pf.runtime_driver.list": "List registered native runtime driver IDs and status for this project/workplace; never launch a worker.",
    "pf.runtime_driver.describe": (
        "Read metadata for one registered driver ID. Set catalog to true to query its live model catalog when supported."
    ),
    "pf.worker.prepare": (
        "Create prepared worker input for the exact active Work using a registered driver. "
        "Set apply to true and pass model or reasoning_effort only when supported by that driver."
    ),
    "pf.worker.start": "With apply true, start the exact active Work through its native registered driver and return immediately; no shell/executable override.",
    "pf.worker.status": (
        "Observe the worker for exact Work selectors with apply set to true. Observation can reconcile state "
        "and collect completed output. On the SQLite route it may stop the owned tree for a pending stop or timeout."
    ),
    "pf.worker.collect": (
        "Collect and verify the current attempt for exact Work selectors with apply set to true. "
        "On the SQLite route, observation before collection can stop the owned tree for a pending stop or timeout."
    ),
    "pf.session.heartbeat": "With apply true, renew only the already bound Ledger session; never register, impersonate or create a session.",
    "pf.chat.record": "With apply true, append an assistant message as the bound Ledger agent to its own PF session transcript; no external messaging.",
}

MUTATING_TOOL_NAMES = {
    "pf.worker.prepare",
    "pf.worker.start",
    "pf.worker.status",
    "pf.worker.collect",
    "pf.session.heartbeat",
    "pf.chat.record",
}

WORK_TOOL_NAMES = {name for name in TOOL_DESCRIPTIONS if name.startswith("pf.worker.")}
SESSION_TOOL_NAMES = {"pf.session.heartbeat", "pf.chat.record"}


class ActionToolError(ValueError):
    """A bounded adapter refusal, before a native action is invoked."""

    def __init__(self, code: str):
        """Store the portable code of an action tool error."""
        super().__init__(code)
        self.code = code


def action_tool_schema(name: str) -> dict[str, Any]:
    """Return the public schema for the selected action tool."""
    if name not in TOOL_DESCRIPTIONS:
        raise ActionToolError("unknown_tool")
    properties: dict[str, Any] = {
        "project_root": {"type": "string"},
        "session_id": {"type": "string"},
    }
    required: list[str] = []
    if name == "pf.actions.list":
        properties.update(
            {
                "query": {"type": "string", "maxLength": 256},
                "surface": {"type": "string", "enum": ["cli", "mcp"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "minimum": 0},
            }
        )
    if name == "pf.actions.describe":
        properties["action_id"] = {"type": "string", "minLength": 1, "maxLength": 256}
        required.append("action_id")
    if name.startswith("pf.actions.") or name in WORK_TOOL_NAMES:
        properties.update(
            {
                key: {"type": "string", "minLength": 1}
                for key in ("run_id", "assignment_id", "context_id")
            }
        )
    if name in WORK_TOOL_NAMES:
        required.extend(["run_id", "assignment_id", "context_id"])
    if name in {"pf.runtime_driver.describe", "pf.worker.prepare", "pf.worker.start"}:
        properties["driver"] = {"type": "string", "minLength": 1, "maxLength": 128}
        required.append("driver")
    if name == "pf.runtime_driver.describe":
        properties["catalog"] = {"type": "boolean"}
    if name in {"pf.worker.prepare", "pf.worker.start"}:
        properties.update(
            {
                "model": {"type": "string", "minLength": 1, "maxLength": 256},
                "reasoning_effort": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                },
            }
        )
    if name in MUTATING_TOOL_NAMES:
        properties["apply"] = {"type": "boolean"}
        required.append("apply")
    if name == "pf.chat.record":
        properties["content"] = {"type": "string", "minLength": 1, "maxLength": 32768}
        required.append("content")
    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        result["required"] = required
    return result


@dataclass(frozen=True)
class ActionToolDependencies:
    """Supply the CLI and context dependencies for action tools."""

    parser_factory: Callable[[], argparse.ArgumentParser]
    native_command: Callable[[list[str]], NativeResult]
    registered_driver_ref: Callable[[str], str]
    work_state: Callable[..., dict[str, Any]]
    session_record: Callable[[], dict[str, Any]]
    version: str
    identity: Callable[[], dict[str, Any]] | None = None


class ActionToolService:
    """Adapt only the declared operations; native implementations retain authority."""

    def __init__(
        self,
        dependencies: ActionToolDependencies,
        project_root: Path,
        workplace: Path,
        session_id: str,
    ):
        """Bind the action dispatcher to its dependency set."""
        self._dependencies = dependencies
        self._project = project_root
        self._workplace = workplace
        self._session_id = session_id

    def _work(self, arguments: Mapping[str, Any], *, execution: bool) -> dict[str, Any]:
        keys = ("run_id", "assignment_id", "context_id")
        if not all(
            isinstance(arguments.get(key), str) and arguments[key].strip()
            for key in keys
        ):
            raise ActionToolError("work_selectors_required")
        state = self._dependencies.work_state(**{key: arguments[key] for key in keys})
        if (
            state.get("run", {}).get("id"),
            state.get("assignment", {}).get("id"),
            state.get("context", {}).get("id"),
        ) != tuple(arguments[key] for key in keys):
            raise ActionToolError("work_context_mismatch")
        if state.get("context", {}).get("validation", {}).get("status") != "valid":
            raise ActionToolError("work_context_invalid")
        if execution:
            if state.get("run", {}).get("status") in {
                "completed",
                "failed",
                "cancelled",
            } or state.get("assignment", {}).get("status") in {
                "done",
                "completed",
                "failed",
                "cancelled",
            }:
                raise ActionToolError("work_is_terminal")
            if state.get("execution_readiness", {}).get(
                "status"
            ) != "ready" or state.get("blockers"):
                raise ActionToolError("work_not_ready")
        return state

    def _invoke(
        self, command: list[str], values: Mapping[str, Any], *, workplace: bool = False
    ) -> NativeResult:
        argv = command + ["--project-root=" + str(self._project)]
        if workplace:
            argv.append("--workplace=" + str(self._workplace))
        for key, value in values.items():
            if value is True:
                argv.append("--" + key.replace("_", "-"))
            elif value is not None and value is not False:
                # Keep values beginning with '-' literal, including chat content.
                argv.append("--" + key.replace("_", "-") + "=" + str(value))
        return self._dependencies.native_command(argv)

    @staticmethod
    def _failure(name: str, result: NativeResult) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": name,
            "status": "blocked",
            "reason": "native_operation_failed",
            "native_exit_code": result.exit_code,
            "native_diagnostic": result.output[-2000:],
        }

    def _drivers(self) -> tuple[NativeResult, list[dict[str, str]]]:
        result = self._invoke(["runtime-driver", "list"], {}, workplace=True)
        if result.exit_code:
            return result, []
        if not isinstance(result.value, list):
            raise ActionToolError("native_result_invalid")
        return result, result.value

    def execute(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Execute an admitted action tool request and report the result."""
        schema = action_tool_schema(name)
        from pf_runtime.mcp_server import schema_accepts

        if not schema_accepts(dict(arguments), schema):
            raise ActionToolError("invalid_arguments")
        if name in MUTATING_TOOL_NAMES and arguments.get("apply") is not True:
            raise ActionToolError("apply_required")
        if name.startswith("pf.actions."):
            selectors = [
                key in arguments for key in ("run_id", "assignment_id", "context_id")
            ]
            if any(selectors) and not all(selectors):
                raise ActionToolError("work_selectors_required")
            state = self._work(arguments, execution=False) if all(selectors) else None
            from pf_runtime.action_catalog import catalog_payload

            catalogue_payload = catalog_payload(
                self._dependencies.parser_factory,
                operation=name.rsplit(".", 1)[1],
                version=self._dependencies.version,
                **{
                    key: arguments[key]
                    for key in ("action_id", "query", "surface", "limit", "offset")
                    if key in arguments
                },
                work_state=state,
            )
            if (
                self._dependencies.identity is not None
                and "provenance" in catalogue_payload
            ):
                identity = deepcopy(self._dependencies.identity())
                identity["required_action"] = (
                    "reconnect"
                    if identity["reload_required"]
                    else ("unknown" if identity["reload_required"] is None else "none")
                )
                catalogue_payload["provenance"].update(
                    {
                        "contract_version": 2,
                        "installed_build": identity["installed"]["build_id"],
                        "connected_host_build": identity["loaded"]["build_id"],
                        "core_identity": identity,
                    }
                )
            return catalogue_payload
        if name.startswith("pf.runtime_driver."):
            result, rows = self._drivers()
            if result.exit_code:
                return self._failure(name, result)
            if name.endswith(".list"):
                return {
                    "schema_version": 1,
                    "kind": name,
                    "status": "ready",
                    "drivers": rows,
                }
            if arguments["driver"] not in {row["id"] for row in rows}:
                raise ActionToolError("driver_not_registered")
            driver_ref = self._dependencies.registered_driver_ref(arguments["driver"])
            catalog = arguments.get("catalog") is True
            result = self._invoke(
                ["runtime-driver", "describe"],
                {"driver": driver_ref, "catalog": catalog},
                workplace=True,
            )
            if result.exit_code:
                return self._failure(name, result)
            document = result.value
            if not isinstance(document, dict):
                raise ActionToolError("native_result_invalid")
            # Driver manifests may contain argv/environment values; return metadata only.
            metadata = {
                key: deepcopy(document[key])
                for key in (
                    "schema_version",
                    "id",
                    "name",
                    "version",
                    "status",
                    "kind",
                    "description",
                )
                if key in document
            }
            if catalog:
                model_catalog = document.get("model_catalog")
                if not isinstance(model_catalog, dict):
                    raise ActionToolError("native_result_invalid")
                metadata["model_catalog"] = model_catalog
            return {
                "schema_version": 1,
                "kind": name,
                "status": "ready",
                "driver": metadata,
                "native_validation_required": True,
            }
        if name in WORK_TOOL_NAMES:
            self._work(arguments, execution=name != "pf.worker.status")
            operation = name.rsplit(".", 1)[1]
            values: dict[str, Any] = {"task": arguments["assignment_id"]}
            if operation in {"prepare", "start"}:
                result, rows = self._drivers()
                if result.exit_code:
                    return self._failure(name, result)
                if arguments["driver"] not in {row["id"] for row in rows}:
                    raise ActionToolError("driver_not_registered")
                values["driver"] = self._dependencies.registered_driver_ref(
                    arguments["driver"]
                )
                values.update(
                    {
                        key: arguments[key]
                        for key in ("model", "reasoning_effort")
                        if key in arguments
                    }
                )
            if operation == "start":
                values["detach"] = True
            result = self._invoke(["worker-run", operation], values)
            if result.exit_code:
                if operation == "status" and result.value == {"status": "not_prepared"}:
                    return {
                        "schema_version": 1,
                        "kind": name,
                        "status": "not_prepared",
                        "work": {
                            key: arguments[key]
                            for key in ("run_id", "assignment_id", "context_id")
                        },
                    }
                return self._failure(name, result)
            payload: dict[str, Any] = {
                "schema_version": 1,
                "kind": name,
                "status": "accepted",
                "native_exit_code": 0,
                "work": {
                    key: arguments[key]
                    for key in ("run_id", "assignment_id", "context_id")
                },
            }
            if operation == "status":
                worker = result.value
                if not isinstance(worker, dict):
                    raise ActionToolError("native_result_invalid")
                payload["worker"] = worker
                payload["status"] = "ready"
            else:
                payload["native_summary"] = result.stdout[-2000:].strip()
            return payload
        if name in SESSION_TOOL_NAMES:
            if not self._session_id:
                raise ActionToolError("missing_session")
            record = self._dependencies.session_record()
            if record.get("session_id") != self._session_id or not record.get(
                "agent_id"
            ):
                raise ActionToolError("unknown_session")
            if name == "pf.session.heartbeat":
                result = self._invoke(
                    ["session-heartbeat"],
                    {"agent": record["agent_id"], "session": self._session_id},
                    workplace=True,
                )
            else:
                result = self._invoke(
                    ["chat-record"],
                    {
                        "session_id": self._session_id,
                        "participant": record["agent_id"],
                        "participant_type": "agent",
                        "participant_role": "agent",
                        "role": "assistant",
                        "content": arguments["content"],
                    },
                )
            if result.exit_code:
                return self._failure(name, result)
            return {
                "schema_version": 1,
                "kind": name,
                "status": "completed",
                "session_id": self._session_id,
                "agent_id": record["agent_id"],
                "native_summary": result.stdout[-2000:].strip(),
            }
        raise ActionToolError("unknown_tool")
