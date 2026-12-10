"""Configuration use cases independent of storage and application interface."""

from __future__ import annotations

from typing import Any

from .errors import ConfigurationConflict
from .models import PFConfig, ProjectPFConfig
from .storage import ConfigSnapshot, ConfigStore


class ConfigService:
    """Apply configuration changes with compare-and-swap revision checks."""

    def __init__(
        self, store: ConfigStore, *, defaults: PFConfig | ProjectPFConfig | None = None
    ) -> None:
        """Bind the configuration store and defaults for its scope."""
        self._store = store
        self._defaults = defaults if defaults is not None else PFConfig()

    def read(self) -> ConfigSnapshot:
        """Return the configuration, revision and explicitly stored keys."""
        return self._store.read()

    def create(
        self, config: PFConfig | ProjectPFConfig | None = None
    ) -> ConfigSnapshot:
        """Store the supplied configuration or defaults at an unused path."""
        return self._store.write(
            config if config is not None else self._defaults, expected_revision=None
        )

    def _existing(self, expected_revision: str | None) -> tuple[ConfigSnapshot, str]:
        current = self.read()
        revision = current.revision
        if revision is None:
            raise ConfigurationConflict("configuration_missing")
        if expected_revision is not None and expected_revision != revision:
            raise ConfigurationConflict("configuration_revision_conflict")
        return current, revision

    def update(
        self, changes: dict[str, Any], *, expected_revision: str | None = None
    ) -> ConfigSnapshot:
        """Apply changes to the current revision and reject conflicting writes."""
        current, revision = self._existing(expected_revision)
        return self._store.write(
            current.config.with_changes(changes), expected_revision=revision
        )

    def reset(
        self, key: str, *, expected_revision: str | None = None
    ) -> ConfigSnapshot:
        """Restore the configured default or clear the optional driver override."""
        return self.update(
            {key: None if key == "database.driver" else self._defaults.get(key)},
            expected_revision=expected_revision,
        )

    def delete(self, *, expected_revision: str | None = None) -> ConfigSnapshot:
        """Remove the configuration only if its revision still matches."""
        _, revision = self._existing(expected_revision)
        return self._store.delete(expected_revision=revision)
