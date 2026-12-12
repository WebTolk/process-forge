"""Stable configuration errors shared by all application interfaces."""


class ConfigurationError(ValueError):
    """A safe error code, without storage paths or configuration contents."""

    def __init__(self, code: str):
        """Keep the configuration failure's stable diagnostic code."""
        self.code = code
        super().__init__(code)


class InvalidConfiguration(ConfigurationError):
    """Report malformed or unsupported configuration data."""

    pass


class ConfigurationConflict(ConfigurationError):
    """Report a missing or conflicting configuration revision."""

    pass


class ConfigurationStorageError(ConfigurationError):
    """Report a configuration source that cannot be read or written."""

    pass
