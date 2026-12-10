"""Normalize document values shared by resource and registry readers."""

from __future__ import annotations

from typing import Any


def as_dict(value: object) -> dict[Any, Any]:
    """Keep a dictionary or provide an empty dictionary for other values."""
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    """Return a supplied list or an empty list for other input types."""
    return value if isinstance(value, list) else []


def string_list(value: Any) -> list[str]:
    """Split comma-separated text or stringify nonblank list items."""
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def list_value(value: Any) -> list[str]:
    """Collect textual IDs and IDs from supported resource declarations."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        output: list[str] = []
        for item in value:
            if isinstance(item, str):
                output.append(item)
            elif isinstance(item, dict):
                item_id = (
                    item.get("id")
                    or item.get("package")
                    or item.get("template")
                    or item.get("capability")
                )
                if item_id:
                    output.append(str(item_id))
        return output
    return []


def parameter_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Return the document's parameter mapping when it declares one."""
    parameters = data.get("parameters") if isinstance(data, dict) else {}
    return parameters if isinstance(parameters, dict) else {}


def registry_ids(data: dict[str, Any], collection_key: str) -> set[str]:
    """Collect resource IDs from the named registry collection."""
    entries = data.get(collection_key) if isinstance(data, dict) else None
    ids: set[str] = set()
    if not isinstance(entries, list):
        return ids
    for entry in entries:
        if isinstance(entry, dict):
            for key in ["id", "package_id", "capability"]:
                value = entry.get(key)
                if value:
                    ids.add(str(value))
    return ids


def upsert_resource(resources: list[Any], resource: dict[str, Any]) -> str:
    """Replace the matching resource by ID or append a new entry."""
    for index, item in enumerate(resources):
        if isinstance(item, dict) and str(item.get("id")) == str(resource["id"]):
            resources[index] = resource
            return "updated"
    resources.append(resource)
    return "added"
