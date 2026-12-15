"""Verify that context freshness and its SHA-256 describe the same file read."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from processforge_core.common.yaml_dump import dump_yaml
from processforge_core.documents.reader import YamlDocumentReader
from processforge_core.project.context_read import _build_project_context_check

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def project_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, bytes, bytes]:
    """Record two versions of a real snapshot for an isolated file-only project."""
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    cli = import_module("processforge")
    for variable in ("XDG_CONFIG_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(tmp_path / "device"))

    project = tmp_path / "project with spaces"
    path = cli.project_context_snapshot_paths(project)[0]
    path.parent.mkdir(parents=True)
    (project / ".pf/process-forge.yaml").write_bytes(
        b"schema_version: 1\nproject:\n  id: digest-fixture\n"
        b"process_forge:\n  mode: file_only\n"
    )
    document_a = cli.build_project_context_snapshot(project)
    document_a["snapshot"]["id"] = "digest-a"
    document_b = deepcopy(document_a)
    document_b["snapshot"].update(id="digest-b", valid_until="2000-01-01T00:00:00Z")
    document_b["context_policy"]["on_session_start"]["if_stale"] = "notify_director"
    raw_a = (
        dump_yaml(document_a).encode("utf-8").replace(b"\n", b"\r\n")
        + b"\r\n# Invalid UTF-8 is replaced for parsing: \xff\r\n"
    )
    raw_b = dump_yaml(document_b).encode("utf-8")
    path.write_bytes(raw_a)
    return project, path, raw_a, raw_b


def assert_freshness(
    result: dict[str, Any],
    raw: bytes,
    snapshot_id: str,
    status: str,
    policy_action: str,
    reasons: list[dict[str, str]],
) -> None:
    assert result["snapshot_id"] == snapshot_id
    assert result["status"] == status
    assert result["policy_action"] == policy_action
    assert result["stale_resources"] == reasons
    assert result["broken_refs"] == []
    assert result["snapshot_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("entry", ["cli", "core"])
def test_snapshot_replaced_after_parse(
    project_snapshots: tuple[Path, Path, bytes, bytes],
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    """Replace the file inside the old window between parsing and digesting."""
    project, path, raw_a, raw_b = project_snapshots
    cli = import_module("processforge")
    check = cli.project_context_check_result
    if entry == "core":
        check = _build_project_context_check(
            distribution_root=lambda: ROOT,
            build_current_snapshot=lambda: cli.build_project_context_snapshot,
        )
    assert_freshness(check(project), raw_a, "digest-a", "fresh", "continue", [])

    staged = path.with_suffix(".next")
    staged.write_bytes(raw_b)
    load_text = YamlDocumentReader.load_text

    def replace_after_parse(
        reader: YamlDocumentReader, text: str, fields: tuple[str, ...] | None = None
    ) -> dict[str, Any]:
        document = load_text(reader, text, fields)
        if document.get("snapshot", {}).get("id") == "digest-a":
            assert path.read_bytes() == raw_a
            os.replace(staged, path)
            assert path.read_bytes() == raw_b
        return document

    with monkeypatch.context() as patch:
        patch.setattr(YamlDocumentReader, "load_text", replace_after_parse)
        result = check(project)
    assert not staged.exists()
    assert path.read_bytes() == raw_b
    assert_freshness(result, raw_a, "digest-a", "fresh", "continue", [])
    assert_freshness(
        check(project),
        raw_b,
        "digest-b",
        "stale",
        "notify_director",
        [{"reason": "valid_until expired"}],
    )


@pytest.mark.parametrize("raw", [None, b"snapshot: [\r\n"], ids=["missing", "invalid"])
def test_broken_snapshot(
    project_snapshots: tuple[Path, Path, bytes, bytes], raw: bytes | None
) -> None:
    """Keep the established broken responses for missing and invalid snapshots."""
    project, path, _, _ = project_snapshots
    if raw is None:
        path.unlink()
    else:
        path.write_bytes(raw)
    result = import_module("processforge").project_context_check_result(project)
    assert result["status"] == "broken"
    assert result["policy_action"] == "block"
    assert result["recommended_action"] == "project-context-refresh"
    if raw is None:
        assert result["snapshot_id"] is None
        assert "snapshot_sha256" not in result
        assert result["broken_refs"] == [{"reason": "project context snapshot missing"}]
    else:
        assert result["snapshot_id"] == "project-context"
        assert result["snapshot_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        assert {"reason": "snapshot schema invalid: missing snapshot"} in result[
            "broken_refs"
        ]


def test_project_context_check_json(
    project_snapshots: tuple[Path, Path, bytes, bytes],
) -> None:
    """Verify the public CLI reports the digest of a stable CRLF snapshot."""
    project, _, raw_a, _ = project_snapshots
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "bin/pf.py"),
            "project-context-check",
            "--project-root",
            str(project),
            "--json",
        ],
        cwd=project,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    assert_freshness(
        json.loads(completed.stdout), raw_a, "digest-a", "fresh", "continue", []
    )
