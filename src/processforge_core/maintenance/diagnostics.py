"""Attach verified storage ownership to maintenance diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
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


def shared_validation_failure(error: BaseException) -> bool:
    """Keep ambiguous validation failures out of project-only diagnostics."""
    return workplace_failure(error) or (
        isinstance(error, OSError)
        and getattr(error, "_pf_storage_origin", None) == "unknown"
    )


def interrupt_dispatch(error: BaseException) -> bool:
    """Stop a scheduled page on shared failure, preserving manual row reports."""
    observation = _identity.get()
    return (
        observation is not None
        and observation.scheduled_dispatch
        and shared_validation_failure(error)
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
        _mark_io_error(error, origin, document)
        raise


def _mark_io_error(
    error: OSError, origin: StorageScope, document: WorkplaceDocument
) -> None:
    # Preserve the exact OS exception, including type, errno and filename.
    error.__dict__.setdefault("_pf_storage_origin", origin)
    if origin == "workplace":
        error.__dict__.setdefault("_pf_workplace_document", document)


def verified_document(document: WorkplaceDocument) -> None:
    """Record a completed read only after the owner's final validation."""
    if (observation := _identity.get()) is not None:
        observation.verified.add(document)


@contextmanager
def accounting_validation(source: Path | None) -> Iterator[None]:
    """Preserve ownership across the frozen validator's second identity read."""
    if source is None:
        yield
        return
    try:
        yield
    except OSError as error:
        # This validator also checks project paths. A missing filename does
        # not prove which owner failed, and another path is not this source.
        if not isinstance(error.filename, (str, Path)):
            error.__dict__.setdefault("_pf_storage_origin", "unknown")
        elif Path(error.filename) == source:
            _mark_io_error(error, "workplace", "identity")
        raise
    except MaintenanceError as error:
        # Only the accounting target uses the bounded JSON reader here.
        if type(error) is MaintenanceError and error.code in {
            "execution_source_invalid",
            "execution_source_too_large",
            "migration_source_changed",
            "migration_source_not_regular",
            "migration_source_unavailable",
            "owner_identity_required",
        }:
            raise ScopedMaintenanceError(error.code, origin="workplace") from error
        raise
    else:
        verified_document("identity")
