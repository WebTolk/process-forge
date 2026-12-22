"""Exact, run-owned recovery records for interrupted Work creation."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from contextvars import ContextVar
from pathlib import Path
from typing import Any

MAX_START_BYTES = 8 * 1024 * 1024
RENDERING_START: ContextVar[tuple[str, str] | None] = ContextVar(
    "pf_rendering_start", default=None
)
_ID = re.compile(r"(?:[a-z0-9]|[a-z0-9][a-z0-9-]*[a-z0-9])\Z")


class StartIntentError(ValueError):
    """Report an invalid persisted Work start intent."""

    def __init__(self, code: str = "work_start_intent_invalid") -> None:
        """Record the public error code of an invalid Work-start intent."""
        self.code = code
        super().__init__(code)


def fingerprint(value: Any) -> str:
    """Compute the qualified digest of a normalized start record."""
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                value, sort_keys=True, ensure_ascii=False, allow_nan=False
            ).encode()
        ).hexdigest()
    )


def intent_path(run_path: Path) -> Path:
    """Locate the retained start intent beside the run document."""
    return run_path.parent / "start-intent.json"


def applied_path(run_path: Path) -> Path:
    """Locate the record confirming that the start intent was applied."""
    return run_path.parent / "start-applied.json"


def present(path: Path, *, directory: bool = False) -> bool:
    """Distinguish a missing document from unreadable or redirected evidence."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise StartIntentError() from error
    wanted = stat.S_ISDIR if directory else stat.S_ISREG
    if not wanted(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0)):
        raise StartIntentError()
    return True


def valid_identifier(value: object) -> bool:
    """Use the same path-safe identifiers for witnesses and primary records."""
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def read_record(path: Path) -> dict[str, Any]:
    """Read a persisted Work-start intent or application record."""
    try:
        if not present(path):
            raise StartIntentError()
        with path.open("rb") as stream:
            raw = stream.read(MAX_START_BYTES + 1)
        if len(raw) > MAX_START_BYTES:
            raise StartIntentError()
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise StartIntentError()
        return value
    except (OSError, ValueError, TypeError) as error:
        raise StartIntentError() from error


def validate(intent: dict[str, Any], run_path: Path, project_id: str) -> None:
    """Do not let a self-consistent checksum authorize different Work paths."""
    try:
        run, assignment = intent["run"], intent["assignment"]
        run_id, assignment_id = run["id"], assignment["id"]
        checksum = fingerprint({k: v for k, v in intent.items() if k != "checksum"})
        if (
            intent["schema_version"] != 1
            or intent["kind"] != "pf.work.start-intent"
            or intent["checksum"] != checksum
            or intent["project_id"] != project_id
            or not valid_identifier(run_id)
            or not valid_identifier(assignment_id)
            or run_id != run_path.parent.name
            or assignment["run_id"] != run_id
            or assignment["stage"] != intent["stage_id"]
            or assignment["status"] != "in_progress"
            or run["status"] != "in_progress"
            or run["objective"] != intent["objective"]
            or assignment["objective"] != intent["objective"]
            or any(
                run["process_execution"].get(k) != v
                for k, v in assignment["process_execution"].items()
            )
            or not isinstance(intent["capsule_text"], str)
            or not isinstance(intent["request"], dict)
            or not isinstance(intent["objective"], str)
            or not isinstance(intent["stage_override"], str)
            or not isinstance(intent["stages"], list)
            or intent["stage_id"] not in intent["stages"]
        ):
            raise StartIntentError()
        capsule_checksum = (
            "sha256:"
            + hashlib.sha256(intent["capsule_text"].encode("utf-8")).hexdigest()
        )
        pin = run["process_execution"]
        if (
            pin["assignment_capsule"]
            != f".pf/contexts/assignment-capsules/{assignment_id}.capsule.yaml"
            or pin["assignment_capsule_checksum"] != capsule_checksum
        ):
            raise StartIntentError()
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise StartIntentError() from error


def applied(intent: dict[str, Any], run_path: Path) -> bool:
    """Check that the applied record matches the start intent."""
    path = applied_path(run_path)
    if not present(path):
        return False
    if read_record(path) != {
        "schema_version": 1,
        "checksum": intent["checksum"],
        "status": "applied",
    }:
        raise StartIntentError()
    return True


def find_pending(
    flow_root: Path, objective: str, project_id: str
) -> dict[str, Any] | None:
    """Select an exact pending objective, including before first activation."""
    from .start_index import publications

    return publications(flow_root, project_id).select(objective)


def pending_reason(run_path: Path, project_id: str) -> str:
    """Check selected Work against its own intent, receipt and both witnesses."""
    from .start_index import selected_pending

    try:
        intent = selected_pending(run_path, project_id)
        if intent and RENDERING_START.get() != (str(run_path), intent["checksum"]):
            return "work_start_publication_pending"
        return ""
    except StartIntentError as error:
        return error.code
