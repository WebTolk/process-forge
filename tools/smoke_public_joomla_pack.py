"""Exercise installation and discovery of the published Joomla process pack."""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import zipfile
from pathlib import Path

import yaml
from smoke_public_core_upgrade import sha256, verify_archive

PACK_ID = "processforge.official.joomla-content-management"
PROCESS_ID = "joomla-content-management"
PACK_VERSION = "1.0.0"
PACK_SHA256 = "21e40095f59bfeab8757821d31eeada7fb976a59a948277c34e6ad3314c9598b"
MANIFEST_URL = (
    "https://github.com/WebTolk/pf-process-joomla-content-management/"
    f"releases/download/v{PACK_VERSION}/joomla-content-management.json"
)


def main() -> int:
    """Install the public package into an isolated copy of the selected Core."""
    if not __debug__:
        raise SystemExit("Package qualification requires enabled assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    archive, root, out = (
        args.candidate.resolve(),
        args.root.resolve(),
        args.out.resolve(),
    )
    release = verify_archive(
        archive, archive.with_suffix(".manifest.json"), args.sha256, args.commit
    )
    root.mkdir(parents=True, exist_ok=False)
    out.mkdir(parents=True, exist_ok=False)
    core, workplace, project = (
        root / name for name in ("core", "workplace", "project")
    )
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(core)
    temp = root / "temp"
    temp.mkdir()
    environment = dict(
        os.environ,
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
        PYTHONUTF8="1",
        LOCALAPPDATA=str(root / "config"),
        XDG_CONFIG_HOME=str(root / "config"),
    )

    def run(label: str, *options: str | Path) -> str:
        """Run an extracted Core command and retain its output."""
        # The repository CLI receives a fixture-built argument vector.
        result = subprocess.run(  # nosec B603
            [sys.executable, "-B", str(core / "bin/pf.py"), *map(str, options)],
            cwd=core,
            env=environment,
            capture_output=True,
            encoding="utf-8",
            timeout=120,
        )
        (out / f"{label}.stdout").write_text(result.stdout, encoding="utf-8")
        (out / f"{label}.stderr").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, f"{label}: {result.stdout}{result.stderr}"
        return result.stdout

    run("workplace-init", "workplace-init", "--workplace", workplace, "--apply")
    catalog = (
        "process-list",
        "--workplace",
        workplace,
        "--origin",
        "official",
        "--active",
    )

    def processes(label: str) -> list[dict[str, str]]:
        output = run(label, *catalog)
        if output.strip() == "No processes found.":
            return []
        rows = csv.DictReader(output.splitlines(), delimiter="\t")
        assert {"id", "active", "origin", "pack_id"} <= set(rows.fieldnames or [])
        return [row for row in rows if row["id"] == PROCESS_ID]

    before = processes("catalog-before")
    assert not before, before
    registry = workplace / "registries"
    sources = registry / "update-sources.yaml"
    update_sites = yaml.safe_load(sources.read_bytes())
    update_sites["sources"] = [
        {
            "id": "public-joomla-release",
            "enabled": True,
            "channel": "stable",
            "manifest_url": MANIFEST_URL,
            "changelog_url": MANIFEST_URL,
            "trust": {"require_https": True, "require_sha256": True},
            "subjects": [{"type": "process_package", "ids": [PACK_ID]}],
        }
    ]
    sources.write_text(yaml.safe_dump(update_sites, sort_keys=False), encoding="utf-8")
    run(
        "discover",
        "update",
        "candidates",
        "refresh",
        "--workplace",
        workplace,
        "--install-pack",
        PACK_ID,
    )
    cache_file = workplace / "runtime/update/candidates.json"
    candidates = json.loads(cache_file.read_bytes())["candidates"]
    (candidate,) = [row for row in candidates if row["subject"]["id"] == PACK_ID]
    assert candidate["available_version"] == PACK_VERSION
    assert candidate["artifact_sha256"] == PACK_SHA256
    selected = ("--workplace", workplace, "--candidate", candidate["id"])
    run("stage", "update", "stage", *selected)
    staged = workplace / "runtime/update/staged" / candidate["id"]
    record = yaml.safe_load((staged / "stage-record.yaml").read_bytes())
    package_hash = sha256((workplace / record["artifact"]["path"]).read_bytes())
    assert package_hash == PACK_SHA256
    run("verify", "update", "verify", *selected)
    run("apply", "update", "apply", *selected, "--confirm")

    subjects = yaml.safe_load((registry / "installed-subjects.yaml").read_bytes())[
        "subjects"
    ]
    (installed,) = [row for row in subjects if row["id"] == PACK_ID]
    assert installed["version"] == PACK_VERSION
    installed_manifest = core / "packs/official/joomla-content-management/package.yaml"
    assert (
        Path(installed["manifest"]) == installed_manifest
        and installed_manifest.is_file()
    )
    run(
        "activate",
        "pack-activate",
        "--id",
        PACK_ID,
        "--workplace",
        workplace,
        "--apply",
    )
    (active,) = processes("catalog-after")
    assert active["active"] == "true" and active["origin"] == "official"
    assert active["pack_id"] == installed["id"]
    project.mkdir()
    run(
        "project-init",
        "project-init",
        "--project-root",
        project,
        "--workplace",
        workplace,
        "--coordination-mode",
        "simple",
        "--process",
        PROCESS_ID,
        "--apply",
    )
    run(
        "process-doctor",
        "process-doctor",
        "--project-root",
        project,
        "--process",
        PROCESS_ID,
        "--contract-only",
    )

    evidence = {
        "source_commit": args.commit,
        "core_version": release["version"],
        "archive_sha256": args.sha256,
        "package": installed["id"],
        "package_version": installed["version"],
        "package_sha256": package_hash,
        "active_process": active["id"],
    }
    (out / "result.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(evidence))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
