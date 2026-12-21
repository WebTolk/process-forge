"""Bind the shared Runtime state examples to one disposable store per test."""

from typing import Protocol

import pytest

from processforge_core.runtime.state_contracts import (
    Delivery,
    DueReader,
    Source,
    StateReader,
    StateWriter,
)

from .memory import MemoryStore

SOURCE = Source("p", "00000000-0000-4000-8000-000000000001", 1)


class ContractStore(StateReader, DueReader, StateWriter, Delivery, Protocol):
    """Combine the ports only for implementations running this test suite."""


@pytest.fixture
def store() -> ContractStore:
    """Supply an empty adapter without binding an installed project."""
    return MemoryStore(SOURCE)
