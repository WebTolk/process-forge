"""Shared check values and construction."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Check:
    """Carry the severity and message for one diagnostic check."""

    level: str
    message: str


def check(level: str, message: str) -> Check:
    """Build a check with its severity normalized to uppercase."""
    return Check(level.upper(), message)
