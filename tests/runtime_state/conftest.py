"""Bind the shared Runtime state examples to one disposable store per test."""

from collections.abc import Iterator
from pathlib import Path
from typing import Protocol
from unittest.mock import patch
from uuid import UUID

import pytest

from processforge_core.runtime.state_contracts import (
    Delivery,
    DueReader,
    Source,
    StateReader,
    StateWriter,
)
from processforge_core.runtime.workplace_state import workplace_state

from .memory import MemoryStore
from .workplace import prepared_workplace

SOURCE = Source("p", "00000000-0000-4000-8000-000000000001", 1)


class ContractStore(StateReader, DueReader, StateWriter, Delivery, Protocol):
    """Combine the ports only for implementations running this test suite."""


@pytest.fixture(params=("memory", "workplace"))
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ContractStore]:
    """Run each contract against both the reference and the Host database."""
    if request.param == "memory":
        yield MemoryStore(SOURCE)
        return
    with patch(
        "processforge_core.runtime.host_registry.uuid4",
        return_value=UUID(SOURCE.database_uuid),
    ):
        database, source = prepared_workplace(tmp_path, SOURCE.owner)
    assert source == SOURCE
    with workplace_state(database, source, write=True) as adapter:
        yield adapter
