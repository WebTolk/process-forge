"""Attach verified storage ownership to maintenance diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from .contracts import MaintenanceError

StorageScope = Literal["project", "workplace"]
WorkplaceDocument = Literal["identity", "manifest"]


class ScopedMaintenanceError(MaintenanceError):
    """Preserve the public code alongside the scope known by the reader."""

    def __init__(
        self,
        code: str,
        *,
        origin: StorageScope,
        document: WorkplaceDocument = "identity",
    ) -> None:
        """Keep scope internal to avoid changing existing CLI and MCP responses."""
        super().__init__(code)
        self.origin = origin
        self.document = document


@dataclass
class IdentityObservation:
    """Track exactly which shared documents were read during one operation."""

    scheduled_dispatch: bool = False
    verified: set[WorkplaceDocument] = field(default_factory=set)


_identity: ContextVar[IdentityObservation | None] = ContextVar(
    "workplace_identity_observation", default=None
)


@contextmanager
def observe_workplace_identity(
    current: IdentityObservation | None = None,
) -> Iterator[IdentityObservation]:
    """Collect positive evidence without a second read or a cross-tick cache."""
    observation = current if current is not None else IdentityObservation()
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


def interrupt_dispatch(error: BaseException) -> bool:
    """Stop a scheduled page on shared failure, preserving manual row reports."""
    observation = _identity.get()
    return (
        observation is not None
        and observation.scheduled_dispatch
        and workplace_failure(error)
    )


def workplace_document(error: BaseException) -> WorkplaceDocument | None:
    """Identify the specific shared document whose read failed."""
    if not workplace_failure(error):
        return None
    if isinstance(error, ScopedMaintenanceError):
        return error.document
    if getattr(error, "_pf_workplace_document", None) == "manifest":
        return "manifest"
    return "identity"


@contextmanager
def maintenance_origin(
    origin: StorageScope, *, document: WorkplaceDocument = "identity"
) -> Iterator[None]:
    """Qualify a failure at the innermost known owner of a document."""
    try:
        yield
    except MaintenanceError as error:
        # Keep more specific exceptions and any previously established origin.
        if type(error) is not MaintenanceError:
            raise
        raise ScopedMaintenanceError(
            error.code, origin=origin, document=document
        ) from error
    except OSError as error:
        # Keep the exact OS exception, including its type, errno and filename.
        error.__dict__.setdefault("_pf_storage_origin", origin)
        if origin == "workplace":
            error.__dict__.setdefault("_pf_workplace_document", document)
        raise
    else:
        if origin == "workplace" and (observation := _identity.get()) is not None:
            observation.verified.add(document)
