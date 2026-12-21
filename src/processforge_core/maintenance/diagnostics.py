"""Attach verified storage ownership to maintenance diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from .contracts import MaintenanceError

StorageScope = Literal["project", "workplace"]


class ScopedMaintenanceError(MaintenanceError):
    """Preserve the public code alongside the scope known by the reader."""

    def __init__(self, code: str, *, origin: StorageScope) -> None:
        """Keep scope internal to avoid changing existing CLI and MCP responses."""
        super().__init__(code)
        self.origin = origin


@dataclass
class IdentityObservation:
    """Track a successful Workplace identity read within one observation."""

    verified: bool = False


_identity: ContextVar[IdentityObservation | None] = ContextVar(
    "workplace_identity_observation", default=None
)


@contextmanager
def observe_workplace_identity() -> Iterator[IdentityObservation]:
    """Collect positive evidence without a second read or a cross-tick cache."""
    observation = IdentityObservation()
    token = _identity.set(observation)
    try:
        yield observation
    finally:
        _identity.reset(token)


def workplace_failure(error: BaseException) -> bool:
    """Recognize only failures attributed to a shared document by its owner."""
    if isinstance(error, ScopedMaintenanceError):
        return error.origin == "workplace"
    if isinstance(error, OSError):
        return getattr(error, "_pf_storage_origin", None) == "workplace"
    return False


@contextmanager
def maintenance_origin(origin: StorageScope) -> Iterator[None]:
    """Qualify a failure at the innermost known owner of a document."""
    try:
        yield
    except MaintenanceError as error:
        # Keep more specific exceptions and any previously established origin.
        if type(error) is not MaintenanceError:
            raise
        raise ScopedMaintenanceError(error.code, origin=origin) from error
    except OSError as error:
        # Keep the exact OS exception, including its type, errno and filename.
        error.__dict__.setdefault("_pf_storage_origin", origin)
        raise
    else:
        if origin == "workplace" and (observation := _identity.get()) is not None:
            observation.verified = True
