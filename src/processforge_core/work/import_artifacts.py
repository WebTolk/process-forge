"""Historical Work artifact occurrences. No file reads or access grants."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import astuple, dataclass, field

from ..database import SchemaDefinition, SqlSession, SqlStatement
from .mutation_model import MutationError, StoreBinding
from .schema import _definition
from .selection_update import Row, as_row

_TABLE = """CREATE TABLE work_artifact_refs(
        project_id TEXT NOT NULL,
        owner_kind TEXT NOT NULL CHECK(owner_kind IN('run','assignment','handoff')),
        owner_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
        generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
        owner_hash TEXT NOT NULL,
        slot TEXT NOT NULL,
        path TEXT,
        artifact_id TEXT,
        version TEXT NOT NULL,
        checksum TEXT,
        size INTEGER CHECK(size IS NULL OR (typeof(size)='integer' AND size>=0)),
        reason TEXT,
        PRIMARY KEY(project_id,owner_kind,owner_id,ordinal),
        UNIQUE(project_id,owner_kind,owner_id,slot),
        FOREIGN KEY(project_id) REFERENCES work_state(project_id)
    ) WITHOUT ROWID"""

ARTIFACT_MISMATCH = "work_import_artifact_mismatch"


def artifact_schema() -> SchemaDefinition:
    """Keep historical links separate from immutable object publications."""
    return _definition("work_artifact_refs", (_TABLE,))


@dataclass(frozen=True, slots=True, repr=False)
class ArtifactRef:
    """Identify a single position and what its producer recorded at the time."""

    slot: str
    path: str | None
    artifact_id: str | None = None
    version: str = "reference"
    checksum: str | None = None
    size: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ArtifactSeal:
    """Host expectation for one owner, including a verified empty list."""

    count: int
    digest: str


@dataclass(frozen=True, slots=True)
class ArtifactGroup:
    """Keep the original order within one revision of a Run, task or handoff."""

    kind: str
    owner_id: str
    owner_hash: str
    refs: tuple[ArtifactRef, ...] = field(repr=False)

    def seal(self) -> ArtifactSeal:
        """Bind ordered occurrences to the full owner, independently of SQL."""
        identity = (self.kind, self.owner_id, self.owner_hash)
        digest = hashlib.sha256(json.dumps(identity).encode("ascii"))
        for ref in self.refs:
            digest.update(b"\n")
            digest.update(json.dumps(astuple(ref)).encode("ascii"))
        return ArtifactSeal(len(self.refs), "sha256:" + digest.hexdigest())

    def rows(self, binding: StoreBinding) -> Iterator[Row]:
        """Produce exact rows for both publication and complete verification."""
        for ordinal, ref in enumerate(self.refs):
            yield dict(
                project_id=binding.project_id,
                owner_kind=self.kind,
                owner_id=self.owner_id,
                ordinal=ordinal,
                generation=binding.generation,
                owner_hash=self.owner_hash,
                slot=ref.slot,
                path=ref.path,
                artifact_id=ref.artifact_id,
                version=ref.version,
                checksum=ref.checksum,
                size=ref.size,
                reason=ref.reason,
            )


def _optional(row: Row, name: str) -> str | None:
    value = row[name]
    if value is not None and type(value) is not str:
        raise MutationError(ARTIFACT_MISMATCH)
    return value


def read_artifacts(
    sql: SqlSession,
    binding: StoreBinding,
    kind: str,
    owner_id: str,
    owner_hash: str,
    expected: ArtifactSeal,
) -> tuple[ArtifactRef, ...]:
    """Read only one owner's positions under the caller's checked snapshot."""
    query = SqlStatement(
        "SELECT * FROM work_artifact_refs "
        "WHERE project_id=? AND owner_kind=? AND owner_id=? ORDER BY ordinal",
        (binding.project_id, kind, owner_id),
    )
    refs = []
    with sql.stream(query) as stored:
        for index, result in enumerate(stored):
            row = as_row(result)
            slot, version, size = row["slot"], row["version"], row["size"]
            if (
                index >= expected.count
                or type(row["ordinal"]) is not int
                or row["ordinal"] != index
                or type(row["generation"]) is not int
                or row["generation"] != binding.generation
                or row["owner_hash"] != owner_hash
                or type(slot) is not str
                or type(version) is not str
                or (size is not None and type(size) is not int)
            ):
                raise MutationError(ARTIFACT_MISMATCH)
            refs.append(
                ArtifactRef(
                    slot,
                    _optional(row, "path"),
                    _optional(row, "artifact_id"),
                    version,
                    _optional(row, "checksum"),
                    size,
                    _optional(row, "reason"),
                )
            )
    group = ArtifactGroup(kind, owner_id, owner_hash, tuple(refs))
    if group.seal() != expected:
        raise MutationError(ARTIFACT_MISMATCH)
    return group.refs
