"""Verify catalog reuse against changing files, publication and live access."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.maintenance.package_publication import (
    PackageUnavailable,
    publication_path,
)
from processforge_core.resources import context_dependencies
from processforge_core.resources.context_dependencies import (
    CatalogAccess,
    CatalogUnavailable,
    PackageCatalog,
)
from processforge_core.resources.project_packages import ProjectPackageCatalogReader


def write(path: Path, data: str) -> Path:
    """Create a fixture input, preserving exact byte lengths."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode())
    return path


@dataclass
class Catalog:
    """Select the same roots for ordinary discovery and the opt-in reader."""

    project: Path
    distribution: Path
    workplace: Path
    manifest: Path
    reader: ProjectPackageCatalogReader
    access: CatalogAccess

    def read(self, previous: PackageCatalog | None = None) -> PackageCatalog:
        """Supply the owner's current decision, including any revocation."""
        return self.reader.checked_index(
            self.project,
            self.distribution,
            self.workplace,
            current=lambda: self.access,
            previous=previous,
        )

    def live(self) -> dict[str, dict[str, Any]]:
        """Build the compatibility index without retaining a previous result."""
        return self.reader.index(self.project, self.distribution, self.workplace)


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    """Set up every supported source and one initially absent optional root."""
    project = tmp_path / "project"
    distribution = tmp_path / "distribution"
    flow = project / ".pf"
    write(
        flow / "process-forge.yaml",
        "project: {id: demo}\npackages: [{path: explicit.yaml}, {path: packages/p.yaml}]\n",
    )
    write(flow / "explicit.yaml", "id: shared\n")
    manifest = write(flow / "packages/p.yaml", "id: p\nresources: [{id: one}]\n")
    write(distribution / "packages/top.yml", "id: dist\n")
    write(distribution / "seeds/knowledge-packages/set/package.yml", "id: seed\n")
    workplace = write(tmp_path / "wp/workplace.yaml", "schema_version: 1\n")
    write(
        workplace.parent / "registries/package-roots.yaml",
        "package_roots:\n- {id: global, path: packages}\n- {id: extra, path: optional, status: optional}\n",
    )
    write(workplace.parent / "packages/set/package.yaml", "id: shared\n")
    write(
        workplace.parent / "registries/process-packs.yaml",
        "process_packs: [{id: enabled, status: active}]\n",
    )
    pack = distribution / "packs/official/demo"
    write(
        pack / "package.yaml",
        "kind: processforge.pack\norigin: official\nid: enabled\nprovides: {knowledge_packages: [official]}\n",
    )
    write(pack / "knowledge-packages/official.yaml", "id: official\n")
    snapshot = write(
        flow / "contexts/project-context.snapshot.yaml",
        'project: {id: demo}\nsnapshot: {id: active, valid_until: "2099-01-01T00:00:00Z"}\n',
    )
    check = {
        "status": "fresh",
        "fresh": True,
        "stale": False,
        "broken": False,
        "policy_action": "continue",
        "snapshot_id": "active",
        "snapshot_sha256": "sha256:"
        + hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "resource_readiness": {"status": "fresh", "blockers": []},
        "execution_readiness": {"status": "ready", "blockers": []},
        "stale_resources": [],
        "broken_refs": [],
    }
    access = CatalogAccess(
        "demo",
        project,
        distribution,
        distribution,
        workplace,
        "access-1",
        "selection-1",
        True,
        check,
        workplace_roots=(
            ("global", (workplace.parent / "packages").resolve(), "available"),
            ("extra", (workplace.parent / "optional").resolve(), "optional"),
        ),
        project_paths=((flow / "explicit.yaml").resolve(), manifest.resolve()),
    )
    return Catalog(
        project,
        distribution,
        workplace,
        manifest,
        ProjectPackageCatalogReader(distribution),
        access,
    )


def test_order_isolation_and_live_membership(catalog: Catalog) -> None:
    """Preserve duplicate diagnostics, order and root ownership on hits."""
    saved = catalog.read()
    index = saved.index()
    assert index == catalog.live()
    assert list(index) == ["shared", "p", "dist", "seed", "official", "__duplicates__"]
    assert index["shared"]["__package_root_id"] == "global"
    index["p"]["resources"][0]["id"] = "mutated"
    index["__duplicates__"]["packages"].clear()
    assert catalog.read(saved) is saved and saved.index() == catalog.live()
    path = catalog.manifest
    before = path.stat()
    staged = write(path.with_suffix(".next"), "id: p\nresources: [{id: two}]\n")
    os.replace(staged, path)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert before.st_size == path.stat().st_size
    changed = catalog.read(saved)
    assert changed is not saved and changed.index() == catalog.live()
    assert saved.index()["p"]["resources"][0]["id"] == "one"
    extra = write(catalog.workplace.parent / "optional/new.yaml", "id: new\n")
    enlarged = catalog.read(changed)
    assert "new" in enlarged.index() and enlarged.index() == catalog.live()
    extra.unlink()
    assert "new" not in catalog.read(enlarged).index()
    write(
        catalog.workplace.parent / "registries/package-roots.yaml",
        "package_roots: [{id: changed, path: packages}]\n",
    )
    with pytest.raises(CatalogUnavailable, match="selection_mismatch"):
        catalog.read(changed)
    catalog.access = replace(
        catalog.access,
        resource_revision="selection-2",
        workplace_roots=(
            ("changed", (catalog.workplace.parent / "packages").resolve(), "available"),
        ),
    )
    assert catalog.read(changed).index()["shared"]["__package_root_id"] == "changed"


def test_binding_and_revocation(catalog: Catalog) -> None:
    """Require a live allowed decision, matching snapshot bytes and valid scope."""
    previous = catalog.read()
    access = catalog.access
    for changed in (
        replace(access, policy_revision="new"),
        replace(access, resource_revision="changed"),
    ):
        catalog.access = changed
        assert catalog.read(previous) is not previous
    for invalid in (
        replace(access, allowed=False),
        replace(access, project_id="other"),
        replace(access, project_root=catalog.project.parent),
        replace(access, source_root=catalog.project),
        replace(access, workplace_manifest=None),
        replace(access, policy_revision=""),
        replace(access, check={}),
    ):
        catalog.access = invalid
        with pytest.raises(CatalogUnavailable):
            catalog.read(previous)
    check: dict[str, Any]
    for check in (
        {"policy_action": "block"},
        {"status": "stale"},
        {"snapshot_id": "foreign"},
        {"snapshot_sha256": "sha256:" + "f" * 64},
        {"resource_readiness": {}},
        {"execution_readiness": {"status": "blocked", "blockers": ["missing"]}},
    ):
        catalog.access = replace(access, check={**access.check, **check})
        with pytest.raises(CatalogUnavailable):
            catalog.read(previous)
    catalog.access = replace(
        access,
        check={
            **access.check,
            "status": "fresh_with_updates",
            "policy_action": "notify",
        },
    )
    assert catalog.read(previous) is not previous
    catalog.access = access
    marker = write(
        catalog.project / ".pf/runtime/context/project-context.stale.json", "{}"
    )
    with pytest.raises(CatalogUnavailable, match="stale"):
        catalog.read(previous)
    marker.unlink()
    path = catalog.project / ".pf/contexts/project-context.snapshot.yaml"
    for old, new in (("active", "next"), ("2099", "2000")):
        write(path, path.read_text().replace(old, new))
        with pytest.raises(CatalogUnavailable, match="snapshot_mismatch"):
            catalog.read(previous)
        catalog.access = replace(
            access,
            check={
                **access.check,
                "snapshot_id": "next",
                "snapshot_sha256": "sha256:"
                + hashlib.sha256(path.read_bytes()).hexdigest(),
            },
        )
        if new == "next":
            previous = catalog.read(previous)
        else:
            with pytest.raises(CatalogUnavailable, match="expired"):
                catalog.read(previous)


@pytest.mark.parametrize("change", ["stale", "snapshot", "expired"])
@pytest.mark.parametrize("hit", [True, False])
def test_freshness_at_return(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch, change: str, hit: bool
) -> None:
    """Revalidate the selected snapshot even when enumeration changes nothing."""
    saved = catalog.read()
    flow = catalog.project / ".pf"
    snapshot = flow / "contexts/project-context.snapshot.yaml"
    marker = flow / "runtime/context/project-context.stale.json"
    before = snapshot.read_bytes()
    read = Path.read_bytes
    with monkeypatch.context() as patch:

        def intervene(path: Path) -> bytes:
            data = read(path)
            if path == catalog.manifest:
                if change == "stale":
                    write(marker, "{}")
                elif change == "snapshot":
                    snapshot.write_bytes(before + b"\n")
                else:
                    clock = SimpleNamespace(
                        now=lambda tz: datetime(2100, 1, 1, tzinfo=timezone.utc)
                    )
                    patch.setattr(context_dependencies, "datetime", clock)
            return data

        patch.setattr(Path, "read_bytes", intervene)
        with pytest.raises(CatalogUnavailable, match=change):
            catalog.read(saved if hit else None)
    snapshot.write_bytes(before)
    marker.unlink(missing_ok=True)
    assert catalog.read(saved) is saved


@pytest.mark.parametrize("switch", ["registry", "reference"])
def test_approved_selection_before_manifest_reads(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Refuse a new root or explicit reference until its owner approves it."""
    previous = catalog.read()
    wp = catalog.workplace.parent
    flow = catalog.project / ".pf"
    registry = wp / "registries/package-roots.yaml"
    replacement = write(
        wp / "next/new.yaml" if switch == "registry" else flow / "next.yaml",
        "id: replacement\n",
    )
    prior = catalog.access

    def owner() -> CatalogAccess:
        if switch == "registry":
            write(registry, "package_roots: [{id: global, path: next}]\n")
        else:
            write(
                flow / "process-forge.yaml",
                "project: {id: demo}\npackages: [{path: next.yaml}]\n",
            )
        return prior

    read = Path.read_bytes

    def guarded(path: Path) -> bytes:
        assert path != replacement, "read an unapproved manifest"
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", guarded)
        with pytest.raises(CatalogUnavailable, match="selection_mismatch"):
            catalog.reader.checked_index(
                catalog.project,
                catalog.distribution,
                catalog.workplace,
                current=owner,
                previous=previous,
            )
    assert "replacement" not in previous.index()
    catalog.access = replace(
        prior,
        resource_revision="selection-2",
        workplace_roots=(("global", replacement.parent.resolve(), "available"),)
        if switch == "registry"
        else prior.workplace_roots,
        project_paths=(replacement.resolve(),)
        if switch == "reference"
        else prior.project_paths,
    )
    updated = catalog.read(previous)
    assert "replacement" in updated.index() and updated.index() == catalog.live()


def test_publication_fence(catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject pending and overlapping switches, even after an apparent hit."""
    saved = catalog.read()
    path = publication_path(catalog.workplace.parent)
    record = {"schema_version": 1, "generation": "f" * 32, "pending": "update"}
    write(path, json.dumps(record))
    with pytest.raises(PackageUnavailable):
        catalog.read(saved)
    write(path, json.dumps({**record, "pending": ""}))
    published = catalog.read(saved)
    assert published is not saved and published.index() == saved.index()
    original = Path.read_bytes

    def switch(item: Path) -> bytes:
        raw = original(item)
        if item == catalog.manifest:
            write(path, json.dumps({**record, "pending": "", "generation": "b" * 32}))
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", switch)
        with pytest.raises(PackageUnavailable):
            catalog.read(published)
    assert catalog.read(published) is not published


def test_incomplete_catalog(catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tolerant discovery from turning missing active inputs into a hit."""
    saved = catalog.read()
    pack = catalog.distribution / "packs/official/demo"
    path = pack / "package.yaml"
    before = path.read_bytes()
    path.unlink()
    assert "official" not in catalog.live()
    with pytest.raises(PackageUnavailable):
        catalog.read(saved)
    path.write_bytes(before)
    provided = pack / "knowledge-packages/official.yaml"
    provided.unlink()
    with pytest.raises(FileNotFoundError):
        catalog.read(saved)
    write(provided, "id: other\n")
    assert "other" in catalog.live()
    with pytest.raises(CatalogUnavailable, match="provided_mismatch"):
        catalog.read(saved)
    write(provided, "id: official\n")
    roots = catalog.workplace.parent / "registries/package-roots.yaml"
    original_roots = roots.read_bytes()
    write(roots, "package_roots: invalid\n")
    assert "__package_root_id" not in catalog.live()["shared"]
    with pytest.raises(CatalogUnavailable, match="roots_invalid"):
        catalog.read(saved)
    roots.write_bytes(original_roots)
    assert catalog.read(saved) is saved and saved.index() == catalog.live()
    original = Path.iterdir

    def deny(folder: Path) -> Any:
        if folder == catalog.manifest.parent:
            raise PermissionError("fixture cannot enumerate packages")
        return original(folder)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", deny)
        with pytest.raises(PermissionError):
            catalog.read(saved)
    assert catalog.read(saved) is saved
    manifest = catalog.project / ".pf/process-forge.yaml"
    original_project = manifest.read_bytes()
    write(manifest, "project: {id: another}\n")
    with pytest.raises(CatalogUnavailable, match="project_mismatch"):
        catalog.read(saved)
    manifest.write_bytes(original_project)
    write(catalog.manifest, "id: [bad\n")
    with pytest.raises(CatalogUnavailable, match="manifest_invalid"):
        catalog.read(saved)
    assert saved.index()["p"]["id"] == "p"


@pytest.mark.parametrize(
    "damaged", ["process_packs: invalid\n", "schema_version: 1\n", None]
)
def test_incomplete_process_registry(catalog: Catalog, damaged: str | None) -> None:
    """Distinguish a missing declaration from a valid empty selection."""
    registry = catalog.workplace.parent / "registries/process-packs.yaml"
    original = registry.read_bytes()
    saved = catalog.read()
    if damaged is None:
        registry.unlink()
    else:
        write(registry, damaged)
    assert "official" not in catalog.live()
    with pytest.raises(PackageUnavailable):
        catalog.read(saved)
    assert "official" in saved.index()
    registry.write_bytes(original)
    assert catalog.read(saved) is saved and saved.index() == catalog.live()


def test_empty_process_selection(catalog: Catalog) -> None:
    """Allow explicit deactivation and projects without a Workplace."""
    saved = catalog.read()
    write(
        catalog.workplace.parent / "registries/process-packs.yaml",
        "process_packs: []\n",
    )
    catalog.access = replace(catalog.access, resource_revision="selection-2")
    empty = catalog.read(saved)
    assert empty is not saved and empty.index() == catalog.live()
    assert "official" not in empty.index() and "official" in saved.index()
    assert catalog.read(empty) is empty
    standalone = replace(catalog.access, workplace_manifest=None, workplace_roots=())
    local = catalog.reader.checked_index(
        catalog.project,
        catalog.distribution,
        current=lambda: standalone,
        previous=empty,
    )
    assert local.index() == catalog.reader.index(catalog.project, catalog.distribution)
    assert "official" not in local.index()


def test_manifest_digest_and_parse_share_bytes(
    catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace the file at the parse boundary and observe it on the next read."""
    load = YamlDocumentReader.load_bytes
    original = catalog.manifest.read_bytes()

    def replace_before_parse(reader: YamlDocumentReader, raw: bytes) -> dict[str, Any]:
        if raw == original:
            write(catalog.manifest, "id: replacement\n")
        return load(reader, raw)

    monkeypatch.setattr(YamlDocumentReader, "load_bytes", replace_before_parse)
    first = catalog.read()
    assert "p" in first.index() and "replacement" not in first.index()
    second = catalog.read(first)
    assert second is not first and "replacement" in second.index()
