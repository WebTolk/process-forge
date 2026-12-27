"""Exercise the cold handoff inventory and its joins before SQL publication."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from processforge_core.maintenance import work_inventory
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.maintenance.work_handoffs import prepare_handoffs
from processforge_core.maintenance.work_inventory import inventory
from processforge_core.work.mutation_model import MutationError
from tests.work.test_catalog_import import _kit

_INPUTS = [".pf/artifacts/a.md", ".pf/artifacts/b.md", ".pf/artifacts/a.md"]
_OUTPUTS = ["report.md", "notes.md", "report.md"]
_NAMES = (
    "handoff.yaml",
    "input-manifest.yaml",
    "expected-output.yaml",
    "return-package.yaml",
)


def _files(ident: str = "transfer", **fields: object) -> dict[str, bytes]:
    common = {"schema_version": 1, "handoff_id": ident}
    documents = {
        "handoff.yaml": {
            "schema_version": 1,
            "id": ident,
            "status": "in_progress" if "target" in fields else "waiting_for_agent",
            "route_id": "review",
            "from": {"run_id": "origin", "process": "source"},
            "to": {"process": "target"},
            "input_artifacts": _INPUTS,
            "expected_results": _OUTPUTS,
            "return_to": {"process": "source", "run_id": "origin"},
            **fields,
        },
        "input-manifest.yaml": {**common, "artifacts": _INPUTS},
        "expected-output.yaml": {**common, "expected_results": _OUTPUTS},
        "return-package.yaml": {**common, "status": "pending", "artifacts": []},
    }
    return {
        f"handoffs/{ident}/{name}": json.dumps(data).encode()
        for name, data in documents.items()
    }


def _publish(project: Path, files: dict[str, bytes]) -> None:
    for name, raw in files.items():
        path = project / ".pf" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return _kit(tmp_path, empty=True).project


def test_reports_and_formal_runs_handoff_share_one_directory(project: Path) -> None:
    original = inventory(project)
    root = project / ".pf/handoffs"
    (root / "runs").mkdir(parents=True)
    assert inventory(project) == original
    (root / "project-ready-handoff.md").write_bytes(b"onboarding")
    (root / "notes.txt").write_bytes(b"notes")
    (root / "runs/origin-handoff.md").write_bytes(b"completion")
    assert inventory(project) == original

    files = _files("runs") | _files()
    files["handoffs/transfer/write.lock.guard"] = b""
    _publish(project, files)
    (root / "runs/handoff.md").write_bytes(b"summary")
    source = inventory(project)
    assert source.documents == original.documents | files
    assert len(prepare_handoffs(source.documents, {}, "project")) == 2
    for name in _NAMES:
        path = root / "runs" / name
        raw = path.read_bytes()
        path.write_bytes(raw + b"\n")
        assert inventory(project).fingerprint != source.fingerprint
        path.write_bytes(raw)
    (root / "runs/handoff.md").write_bytes(b"changed")
    assert inventory(project) == source


@pytest.mark.parametrize("ident", ["transfer", "runs"])
@pytest.mark.parametrize("missing", _NAMES)
def test_incomplete_package(project: Path, ident: str, missing: str) -> None:
    files = _files(ident)
    del files[f"handoffs/{ident}/{missing}"]
    _publish(project, files)
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        inventory(project)
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        prepare_handoffs(files, {}, "project")


@pytest.mark.parametrize(
    "extra",
    [
        "handoffs/stray.yaml",
        "handoffs/runs/extra.yml",
        "handoffs/transfer/unexpected.YAML",
        "handoffs/transfer/handoff.yaml.tmp",
        "handoffs/transfer/handoff.yaml.tmp.",
        "handoffs/transfer/.YaMl",
        "handoffs/transfer/.yml.bak",
        "handoffs/transfer/rejected.LOCK.",
        "handoffs/empty/HANDOFF.MD",
        "handoffs/runs/Handoff.md",
        "handoffs/team/notes/backup.YAML.",
        "handoffs/transfer/subfolder/report.md",
        "handoffs/runs/handoff.md",
        "handoffs/empty/handoff.md",
    ],
)
def test_unexpected_or_incomplete_entry(project: Path, extra: str) -> None:
    _publish(project, _files() | {extra: b""})
    # Win32 creates the plain active lock for a name ending in ".LOCK.".
    code = "work_import_invalid_catalog"
    if extra.endswith(".LOCK.") and (project / ".pf" / extra[:-1]).is_file():
        code = "work_import_source_not_cold"
    with pytest.raises(MaintenanceError, match=code):
        inventory(project)


@pytest.mark.parametrize("name", ["handoffs", "handoffs/runs"])
def test_file_in_place_of_directory(project: Path, name: str) -> None:
    _publish(project, {name: b"replaced"})
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        inventory(project)


@pytest.mark.parametrize("ident", ["Transfer", "not_an_id"])
def test_noncanonical_id(project: Path, ident: str) -> None:
    _publish(project, _files(ident))
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        inventory(project)


def test_exact_filename_even_on_case_insensitive_volumes(project: Path) -> None:
    files = _files()
    raw = files.pop("handoffs/transfer/handoff.yaml")
    files["handoffs/transfer/Handoff.yaml"] = raw
    _publish(project, files)
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        inventory(project)


@pytest.mark.parametrize("folder", ["", "runs/", "transfer/"])
@pytest.mark.parametrize(
    "name,raw",
    [
        ("write.lock", b""),
        ("write.lock.guard", b"x"),
        ("write.LOCK", b""),
        ("write.LoCk.GuArD", b"x"),
    ],
)
def test_active_lock(project: Path, folder: str, name: str, raw: bytes) -> None:
    _publish(project, _files() | {f"handoffs/{folder}{name}": raw})
    with pytest.raises(MaintenanceError, match="work_import_source_not_cold"):
        inventory(project)


def test_handoff_directory_redirect(project: Path) -> None:
    _publish(project, _files())
    folder = project / ".pf/handoffs/transfer"
    other = folder.rename(project / "elsewhere")
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(other), str(folder))
    else:
        folder.symlink_to(other, target_is_directory=True)
    with pytest.raises(MaintenanceError, match="migration_source_symlink"):
        inventory(project)


def test_directory_replaced_during_scan(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even byte-identical files must belong to one directory throughout a pass."""
    files = _files()
    _publish(project, files)
    read = work_inventory.isolated_bytes

    def replace_after_read(path: Path, limit: int) -> bytes | None:
        raw = read(path, limit)
        if path.name == "expected-output.yaml":
            path.parent.rename(project / "previous")
            _publish(project, files)
        return raw

    monkeypatch.setattr(work_inventory, "isolated_bytes", replace_after_read)
    with pytest.raises(MaintenanceError, match="migration_source_changed"):
        inventory(project)


@pytest.mark.parametrize("name", ["handoff.yaml", "input-manifest.yaml", "handoff.md"])
def test_hard_link_to_external_file(project: Path, name: str) -> None:
    _publish(project, _files() | {"handoffs/transfer/handoff.md": b"summary"})
    path = project / ".pf/handoffs/transfer" / name
    (project / "alias").hardlink_to(path)
    with pytest.raises(MaintenanceError, match="workplace_import_file_invalid"):
        inventory(project)


def test_handoffs_share_catalog_limits(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = inventory(project)
    files = _files()
    _publish(project, files)
    all_files = initial.documents | files
    limits = {
        "_MAX_DOCUMENTS": len(all_files),
        "_MAX_BYTES": sum(map(len, all_files.values())),
        "MAX_START_BYTES": max(map(len, files.values())),
    }
    for name, limit in limits.items():
        with monkeypatch.context() as scoped:
            scoped.setattr(work_inventory, name, limit - 1)
            with pytest.raises(MaintenanceError, match="too_large"):
                inventory(project)


@pytest.mark.parametrize("name", _NAMES)
def test_strict_yaml_for_each_document(name: str) -> None:
    files = _files()
    path = f"handoffs/transfer/{name}"
    body = yaml.safe_dump(json.loads(files[path]))
    files[path] = (body + "extra: &shared [one]\ncopy: *shared\n").encode()
    with pytest.raises(ValueError, match="unexpected alias"):
        prepare_handoffs(files, {}, "project")


@pytest.mark.parametrize(
    "name,field",
    [
        ("input-manifest.yaml", "artifacts"),
        ("expected-output.yaml", "expected_results"),
    ],
)
@pytest.mark.parametrize("fault", ["identity", "version", "boolean", "order", "repeat"])
def test_manifest_must_match(name: str, field: str, fault: str) -> None:
    files = _files()
    path = f"handoffs/transfer/{name}"
    manifest = json.loads(files[path])
    values = manifest[field]
    changes = {
        "identity": {"handoff_id": "other"},
        "version": {"schema_version": 2},
        "boolean": {"schema_version": True},
        "order": {field: [values[0], values[2], values[1]]},
        "repeat": {field: values[:-1]},
    }
    manifest.update(changes[fault])
    files[path] = json.dumps(manifest).encode()
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        prepare_handoffs(files, {}, "project")


@pytest.mark.parametrize("name", _NAMES)
def test_foreign_project_in_document(name: str) -> None:
    files = _files()
    path = f"handoffs/transfer/{name}"
    data = json.loads(files[path])
    data["project_id"] = "other"
    files[path] = json.dumps(data).encode()
    with pytest.raises((MaintenanceError, MutationError)):
        prepare_handoffs(files, {}, "project")


def _runs() -> dict[str, dict[str, Any]]:
    return {
        "origin": {"id": "origin", "process": "source"},
        "dest": {"id": "dest", "process": "target", "project_id": "project"},
    }


def test_run_links_are_explicit() -> None:
    runs = _runs()
    files = _files(target={"run_id": "dest"})
    assert len(prepare_handoffs(files, runs, "project")) == 1
    del runs["origin"]
    assert len(prepare_handoffs(files, runs, "project")) == 1
    runs["transfer-target"] = {"id": "transfer-target", "process": "other"}
    assert len(prepare_handoffs(_files(), runs, "project")) == 1
    del runs["dest"]
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        prepare_handoffs(files, runs, "project")


@pytest.mark.parametrize("run_id", ["origin", "dest"])
@pytest.mark.parametrize("field", ["process", "project_id", "id"])
def test_run_conflict(run_id: str, field: str) -> None:
    runs = _runs()
    runs[run_id][field] = "other"
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        prepare_handoffs(_files(target={"run_id": "dest"}), runs, "project")


@pytest.mark.parametrize("link", ["from", "to", "target", "return_to"])
def test_foreign_project_in_link(link: str) -> None:
    files = _files(target={"run_id": "dest"})
    path = "handoffs/transfer/handoff.yaml"
    data = json.loads(files[path])
    data[link]["project_id"] = "other"
    files[path] = json.dumps(data).encode()
    with pytest.raises((MaintenanceError, MutationError)):
        prepare_handoffs(files, _runs(), "project")


@pytest.mark.parametrize(
    "target", [None, {}, {"run_id": ""}, {"run_id": "dest", "process": "other"}]
)
def test_incomplete_or_contradictory_target(target: object) -> None:
    with pytest.raises((MaintenanceError, MutationError)):
        prepare_handoffs(_files(target=target), _runs(), "project")


def test_recipient_disagrees_with_target_run() -> None:
    files = _files(
        to={"process": "target", "run_id": "other"}, target={"run_id": "dest"}
    )
    with pytest.raises((MaintenanceError, MutationError)):
        prepare_handoffs(files, _runs(), "project")


@pytest.mark.parametrize("key", ["process", "to_process"])
def test_return_process_matches_run(key: str) -> None:
    destination = {"run_id": "origin", key: "other"}
    with pytest.raises(MaintenanceError, match="work_import_invalid_catalog"):
        prepare_handoffs(_files(return_to=destination), _runs(), "project")
    assert prepare_handoffs(_files(return_to={key: "other"}), _runs(), "project")
    assert prepare_handoffs(_files(), {}, "project")


@pytest.mark.parametrize(
    "name",
    [
        "serial-transfer.rst",
        "transfer",
        "team/transfer.md",
        "team/TRANSFER",
        "team/notes/2026/TRANSFER",
    ],
)
def test_ownership_document_is_not_a_package(project: Path, name: str) -> None:
    original = inventory(project)
    _publish(project, {"handoffs/" + name: b"Ownership transferred"})
    assert inventory(project) == original


@pytest.mark.parametrize("name", ["handoff.yaml", "stale.YML", "write.LOCK"])
def test_document_folders_cannot_hide_work_state(project: Path, name: str) -> None:
    _publish(project, {"handoffs/team/notes/" + name: b"state"})
    with pytest.raises(MaintenanceError):
        inventory(project)
