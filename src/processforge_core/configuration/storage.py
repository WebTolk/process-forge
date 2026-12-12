"""Port for revision-checked configuration persistence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .models import PFConfig, ProjectPFConfig


@dataclass(frozen=True)
class ConfigSnapshot:
    """Preserve the parsed configuration, revision and explicit key presence."""

    config: PFConfig | ProjectPFConfig
    revision: str | None
    explicit_keys: frozenset[str] = frozenset()

    @property
    def exists(self) -> bool:
        """Report whether a persisted revision backs the snapshot."""
        return self.revision is not None


class ConfigStore(Protocol):
    """Address a configuration store through immutable revision snapshots."""

    def read(self) -> ConfigSnapshot:
        """Read the current configuration snapshot."""
        ...

    def write(
        self, config: PFConfig | ProjectPFConfig, *, expected_revision: str | None
    ) -> ConfigSnapshot:
        """Replace configuration when the expected revision matches."""
        ...

    def delete(self, *, expected_revision: str) -> ConfigSnapshot:
        """Delete configuration when the expected revision matches."""
        ...
