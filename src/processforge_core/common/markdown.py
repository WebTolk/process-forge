"""Shared Markdown list rendering with the existing empty-value contract."""

from __future__ import annotations


def markdown_list(items: list[str], empty: str = "None.") -> str:
    """Render Markdown bullets, using a single fallback bullet for empty input."""
    if not items:
        return f"- {empty}"
    return "\n".join(f"- {item}" for item in items)
