"""Canonical release identity values and manifest digest format."""

import re

RELEASE_NAME = "processforge"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# SemVer 2.0.0 identifiers are ASCII. The full version retains its build suffix
# for exact pins; the ordering key deliberately omits it.
_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRE_ID = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_RELEASE = re.compile(
    rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})"
    rf"(?:-({_PRE_ID}(?:\.{_PRE_ID})*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)

_Numeric = tuple[int, str]
ReleaseKey = tuple[tuple[_Numeric, ...], bool, tuple[tuple[bool, int, str], ...]]


def release_key(value: object) -> ReleaseKey | None:
    """Return SemVer precedence, or None for an invalid release identifier."""
    match = _RELEASE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    # Compare canonical unsigned decimals numerically without machine-size limits.
    core = tuple((len(part), part) for part in match.groups()[:3])
    prerelease = match.group(4)
    identifiers = (
        tuple(
            (False, len(part), part) if part.isdigit() else (True, 0, part)
            for part in prerelease.split(".")
        )
        if prerelease
        else ()
    )
    return core, prerelease is None, identifiers
