"""Aggregate component check results into one status."""

from __future__ import annotations


def aggregate_status(statuses: list[str]) -> str:
    """Give failure and warning precedence over passed or skipped checks."""
    normalized = [status for status in statuses if status]
    if not normalized:
        return "SKIP"
    if "FAIL" in normalized:
        return "FAIL"
    if "WARN" in normalized:
        return "WARN"
    if all(status == "SKIP" for status in normalized):
        return "SKIP"
    return "PASS"
