"""Existing operator scope validation and assignment overlay."""

from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_SAFE_ID_RE = re.compile(r"^(?:[a-z0-9]|[a-z0-9][a-z0-9-]*[a-z0-9])$")
WORKSPACE_RESOURCE_ID_PATTERN = (
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[a-z0-9]+(?:[._-][a-z0-9]+)*)?(?![\s\S])"
)
WORKSPACE_RESOURCE_ID_MAX_LENGTH = 256
WORKSPACE_ACCESS_MAX_ITEMS = 64


@dataclass(frozen=True)
class CreationScopeService:
    project_root: Path
    normalizer: Callable[[], Callable[[Any], dict[str, Any]]] = field(
        kw_only=True, repr=False, compare=False
    )
    handoff_reader: Callable[[], Callable[[Path], bytes]] = field(
        kw_only=True, repr=False, compare=False
    )

    @staticmethod
    def validate(value: Any) -> dict[str, Any]:
        """Validate explicit local-operator input; never infer grants from an objective."""
        from .context import ContextContractError

        fields = {
            "reservation_paths",
            "allowed_files",
            "allowed_read_files",
            "forbidden_files",
            "allowed_actions",
            "forbidden_actions",
            "required_sources",
            "required_outputs",
            "expected_report",
            "execution_mode",
            "ownership",
            "workspace_access",
        }
        if (
            not isinstance(value, dict)
            or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1
            or set(value)
            - {"schema_version", "assignment", "predecessor", "predecessor_handoff"}
            or not isinstance(value.get("assignment"), dict)
            or set(value["assignment"]) - fields
        ):
            raise ContextContractError("work_scope_invalid")
        result = copy.deepcopy(value)
        assignment = result["assignment"]
        for key in fields - {
            "required_outputs",
            "expected_report",
            "execution_mode",
            "ownership",
            "workspace_access",
        }:
            if key in assignment and (
                not isinstance(assignment[key], list)
                or len(assignment[key]) > 256
                or any(
                    not isinstance(item, str) or not item.strip()
                    for item in assignment[key]
                )
            ):
                raise ContextContractError("work_scope_invalid")
        if "workspace_access" in assignment:
            CreationScopeService.validate_workspace_access(
                assignment["workspace_access"]
            )
        actions = {"read", "write_artifact", "write_product"}
        for key in ("allowed_actions", "forbidden_actions"):
            if set(assignment.get(key, [])) - actions:
                raise ContextContractError("work_scope_invalid")
        if set(assignment.get("allowed_actions", [])) & set(
            assignment.get("forbidden_actions", [])
        ):
            raise ContextContractError("work_scope_conflict")
        if "execution_mode" in assignment and not isinstance(
            assignment["execution_mode"], (str, dict)
        ):
            raise ContextContractError("work_scope_invalid")
        for key, allowed in (
            ("ownership", {"owner_id", "role", "writer"}),
            ("expected_report", {"artifact", "language", "format"}),
        ):
            if key in assignment and (
                not isinstance(assignment[key], dict) or set(assignment[key]) - allowed
            ):
                raise ContextContractError("work_scope_invalid")
            if key in assignment and any(
                not isinstance(item, str)
                for name, item in assignment[key].items()
                if name != "writer"
            ):
                raise ContextContractError("work_scope_invalid")
        outputs = assignment.get("required_outputs", [])
        if (
            not isinstance(outputs, list)
            or len(outputs) > 256
            or any(
                not isinstance(item, dict)
                or set(item) - {"id", "path", "type", "required"}
                or not isinstance(item.get("id"), str)
                or not _SAFE_ID_RE.fullmatch(item["id"])
                or not isinstance(item.get("path"), str)
                or not item["path"]
                or ("required" in item and type(item["required"]) is not bool)
                for item in outputs
            )
        ):
            raise ContextContractError("work_scope_invalid")
        if "predecessor" in result:
            prior = result["predecessor"]
            if (
                not isinstance(prior, dict)
                or set(prior) != {"run_id", "assignment_id", "capsule_checksum"}
                or any(
                    not isinstance(prior.get(key), str)
                    or not _SAFE_ID_RE.fullmatch(prior[key])
                    for key in ("run_id", "assignment_id")
                )
                or not isinstance(prior.get("capsule_checksum"), str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", prior["capsule_checksum"])
            ):
                raise ContextContractError("work_scope_invalid")
        if "predecessor_handoff" in result:
            from .context import portable_path

            if not result.get("predecessor"):
                raise ContextContractError("work_scope_invalid")
            result["predecessor_handoff"] = portable_path(result["predecessor_handoff"])
            if not result["predecessor_handoff"].startswith(".pf/handoffs/"):
                raise ContextContractError("work_scope_invalid")
        return result

    @staticmethod
    def validate_workspace_access(value: Any) -> None:
        """Accept bounded public IDs before the permissive legacy normalizer."""
        from .context import ContextContractError
        from .context_documents import WORKSPACE_ACCESS_KEYS, ContextContractInputs

        if not isinstance(value, dict) or set(value) - set(WORKSPACE_ACCESS_KEYS):
            raise ContextContractError("work_scope_invalid")
        for items in value.values():
            if (
                not isinstance(items, list)
                or len(items) > WORKSPACE_ACCESS_MAX_ITEMS
                or any(
                    not isinstance(item, str)
                    or len(item) > WORKSPACE_RESOURCE_ID_MAX_LENGTH
                    or re.fullmatch(WORKSPACE_RESOURCE_ID_PATTERN, item) is None
                    for item in items
                )
                or len(items) != len(set(items))
            ):
                raise ContextContractError("work_scope_invalid")
        if ContextContractInputs().workspace_access_public_path_issues(value):
            raise ContextContractError("work_scope_invalid")

    def apply(
        self, assignment: dict[str, Any], intent: dict[str, Any]
    ) -> dict[str, Any]:
        result = copy.deepcopy(assignment)
        result.update(copy.deepcopy(intent["assignment"]))
        from .reservation_paths import check_new_reservations

        check_new_reservations(self.project_root, result)
        if "execution_mode" in intent["assignment"]:
            result["execution_mode"] = self.normalizer()(result["execution_mode"])
        if intent.get("predecessor"):
            result.setdefault("coordination_requirements", {})["scope_predecessor"] = (
                copy.deepcopy(intent["predecessor"])
            )
        if intent.get("predecessor_handoff"):
            raw = self.handoff_reader()(
                self.project_root / intent["predecessor_handoff"]
            )
            result.setdefault("coordination_requirements", {})["scope_handoff"] = {
                "path": intent["predecessor_handoff"],
                "checksum": "sha256:" + hashlib.sha256(raw).hexdigest(),
            }
        return result


def verified_handoff(
    project: Path,
    metadata: dict[str, Any],
    project_id: str,
    capsule_path: Callable[[str], Path],
) -> str:
    """Recognize only the exact immutable predecessor of an explicit local handoff."""
    import yaml

    from ..prepared.input import bounded_read
    from .context import ContextContractError, portable_path

    coordination = metadata.get("coordination_requirements") or {}
    if not isinstance(coordination, dict):
        return ""
    prior = coordination.get("scope_predecessor")
    handoff = coordination.get("scope_handoff")
    if not prior or not handoff:
        return ""
    try:
        CreationScopeService.validate(
            {
                "schema_version": 1,
                "assignment": {},
                "predecessor": prior,
                "predecessor_handoff": handoff["path"],
            }
        )
        source = bounded_read(capsule_path(prior["assignment_id"]))
        note = bounded_read(project / portable_path(handoff["path"]))
        identity = yaml.safe_load(source.decode("utf-8-sig"))["execution_contract"][
            "identity"
        ]
        if (
            isinstance(identity, dict)
            and "sha256:" + hashlib.sha256(source).hexdigest()
            == prior["capsule_checksum"]
            and "sha256:" + hashlib.sha256(note).hexdigest() == handoff["checksum"]
            and identity.get("project_id") == project_id
            and identity.get("run_id") == prior["run_id"]
            and identity.get("assignment_id") == prior["assignment_id"]
        ):
            return prior["assignment_id"]
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        ContextContractError,
    ):
        pass
    return ""
