"""Attach verified storage ownership to maintenance diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from .contracts import MaintenanceError

StorageScope = Literal["project", "workplace"]


class ScopedMaintenanceError(MaintenanceError):
    """Preserve the public code alongside the scope known by the reader."""

    def __init__(self, code: str, *, origin: StorageScope) -> None:
        """Keep scope internal to avoid changing existing CLI and MCP responses."""
        super().__init__(code)
        self.origin = origin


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
