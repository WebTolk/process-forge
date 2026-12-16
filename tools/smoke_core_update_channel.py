"""Compare the channel and direct Core installers using verified release archives."""

from __future__ import annotations

import argparse
import json
import os
import platform as host_info
import subprocess  # nosec B404  # Fixture subprocesses use reviewed argument vectors.
import sys
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml
from smoke_public_core_upgrade import sha256, snapshot, verify_archive

PUBLIC_VERSION = "1.3.1"
PUBLIC_COMMIT = "8de06f773909db7e320d1a43d64f549ce9f041ce"
PUBLIC_SHA256 = "464329c6ad2da66ccc6a73bba2321f9df5fbea99215154732d2037015589f29a"
PUBLIC_SIDECAR_SHA256 = (
    "d73f7f2e443b1389f8f143ddbeb88888fd62dd2dc918c440beabbcbd3b2c437c"
)


def canonical_result(stdout: str) -> dict[str, Any]:
    """Extract the installer result payload from channel command output."""
    # Channel commands also print the candidate and installer they selected.
    lines = stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("{"))
    return json.loads("\n".join(lines[start:]))


def retained_release(
    workplace: Path, output: str, metadata: dict[str, Any]
) -> tuple[Path, dict[str, str]]:
    """Check the exact recovery kit left by a failed channel installation."""
    (saved,) = workplace.glob("pf-core-release-*")
    archive = saved / "release.zip"
    lines = output.splitlines()
    assert f"CORE_INSTALLER: {saved / 'installer'}" in lines
    assert f"CORE_ARCHIVE: {archive}" in lines
    expected = {
        "release.zip": metadata["archive"]["sha256"],
        **{f"installer/{row['path']}": row["sha256"] for row in metadata["files"]},
    }
    assert snapshot(saved) == expected
    return archive, {
        f"{saved.name}/{path}": digest for path, digest in expected.items()
    }


@contextmanager
def prevent_replacement(target: Path) -> Iterator[None]:
    """Hold the version file open to exercise the replacement failure."""
    if os.name == "nt":
        # The Windows CRT opens this file without FILE_SHARE_DELETE.
        with (target / "VERSION").open("rb"):
            yield
    else:
        directory = target / "tools"
        mode = directory.stat().st_mode
        directory.chmod(0o555)
        try:
            yield
        finally:
            directory.chmod(mode)


def main() -> None:
    """Compare the channel and direct Core installers using verified release archives."""
    if not __debug__:
        raise SystemExit("Channel qualification requires enabled assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("public-dir", "candidate", "sidecar", "root", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()

    root, out = args.root.resolve(), args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    out.mkdir(parents=True, exist_ok=False)
    old = args.public_dir / f"processforge-{PUBLIC_VERSION}.zip"
    old_sidecar = args.public_dir / f"processforge-{PUBLIC_VERSION}.manifest.json"
    assert sha256(old_sidecar.read_bytes()) == PUBLIC_SIDECAR_SHA256
    verify_archive(old, old_sidecar, PUBLIC_SHA256, PUBLIC_COMMIT)
    archive = args.candidate.resolve()
    meta = verify_archive(archive, args.sidecar, args.sha256, args.commit)
    version = meta["version"]
    assert version != PUBLIC_VERSION

    direct, channel, recovery_target = (root / name for name in ("a", "b", "c"))
    client = root / "client"
    direct_wp, workplace, recovery_wp = (root / name for name in ("wa", "wb", "wc"))
    targets = (
        (direct, direct_wp),
        (channel, workplace),
        (recovery_target, recovery_wp),
    )
    with zipfile.ZipFile(old) as bundle:
        published_client = root / "published-client"
        bundle.extractall(published_client)
        for target, _ in targets:
            bundle.extractall(target)
            (target / "user-notes.txt").write_bytes(b"local\x00data")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(client)
        target_manifest = bundle.read("processforge-core.manifest.json")
    temp = root / "temp"
    temp.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "PYTHONPATH" and not key.startswith(("PF_", "PROCESSFORGE_"))
    }
    env.update(
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
        PYTHONUTF8="1",
        LOCALAPPDATA=str(root / "config"),
        XDG_CONFIG_HOME=str(root / "config"),
    )

    def run(
        label: str,
        cli: Path,
        *options: str | Path,
        expected: int = 0,
        offline: bool = False,
    ) -> str:
        cmd = [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(cli / "bin/pf.py"),
            *map(str, options),
        ]
        run_env = env.copy()
        if offline:
            for name in ("http_proxy", "https_proxy", "all_proxy"):
                run_env[name] = run_env[name.upper()] = "http://127.0.0.1:1"
            run_env["no_proxy"] = run_env["NO_PROXY"] = ""
        # Windows can spend over three minutes backing up the full installation
        # before the intentional replacement failure. Keep ordinary probes short.
        writes_core = label in {
            "default-apply",
            "direct-apply",
            "channel-apply",
            "interrupted",
            "resume",
        }
        timeout = 360 if os.name == "nt" and writes_core else 180
        # The fixture builds the selected Core CLI argument vector.
        result = subprocess.run(  # nosec B603
            cmd, cwd=root, env=run_env, capture_output=True, timeout=timeout
        )
        (out / (label + ".stdout")).write_bytes(result.stdout)
        (out / (label + ".stderr")).write_bytes(result.stderr)
        text = result.stdout.decode("utf-8")
        assert result.returncode == expected, (
            label,
            result.returncode,
            text,
            result.stderr,
        )
        assert b"Traceback" not in result.stderr, (label, result.stderr)
        return text

    # Exercise default source discovery from genuinely older installed Core.
    old_public = args.public_dir / "processforge-1.3.0.zip"
    old_meta = args.public_dir / "processforge-1.3.0.manifest.json"
    assert (
        sha256(old_meta.read_bytes())
        == "7c338d0546c3c081cf7b568a79922caa8ef4cc0f76f4b2cdd3039a1b21442518"
    )
    verify_archive(
        old_public,
        old_meta,
        "80a4f15b1f4cfdce66dec44d15fbc9a9cc1fd615d8dc4c9c75ab872be679684a",
        "804c53a775b963aceddc5759f8d94a8ed4b8d533",
    )
    older_target = root / "official-target"
    with zipfile.ZipFile(old_public) as bundle:
        bundle.extractall(older_target)
        [official] = yaml.safe_load(
            bundle.read("updates/processforge-update-index.yaml")
        )["update_sites"]
    clean = root / "clean-workplace"
    run(
        "clean-init",
        published_client,
        "workplace-init",
        "--workplace",
        clean,
        "--apply",
    )
    run(
        "default-refresh",
        client,
        "update",
        "candidates",
        "refresh",
        "--workplace",
        clean,
        "--core-root",
        older_target,
    )
    official_cache = json.loads((clean / "runtime/update/candidates.json").read_bytes())
    [release] = [
        row
        for row in official_cache["candidates"]
        if row["subject"]["id"] == "processforge"
        and row["subject"]["type"] == "processforge_core"
    ]
    assert (
        release["installed_version"] == "1.3.0"
        and release["available_version"] != "1.3.0"
    )
    assert (
        release["manifest_url"] == official["manifest_url"]
        and release["source_id"] == official["id"]
    )
    assert (
        release["download_url"].startswith("https://") and len(release["sha256"]) == 64
    )
    chooser = ("--workplace", clean, "--candidate", release["id"])
    run("default-stage", client, "update", "stage", *chooser)
    run(
        "default-verify",
        client,
        "update",
        "verify",
        *chooser,
        "--core-root",
        older_target,
    )
    default_apply = canonical_result(
        run(
            "default-apply",
            client,
            "update",
            "apply",
            *chooser,
            "--core-root",
            older_target,
            "--confirm",
        )
    )
    assert default_apply["status"] == "applied"
    default_status = canonical_result(
        run(
            "default-status",
            older_target,
            "core-update",
            "status",
            "--core-root",
            older_target,
        )
    )
    assert (
        default_status["version"] == release["available_version"]
        and not default_status["incomplete_update"]
    )

    # Each installed Core owns a complete, independently initialized Workplace.
    for target, selected in targets:
        run(
            "init-" + target.name,
            target,
            "workplace-init",
            "--workplace",
            selected,
            "--apply",
        )
        (selected / "private-data.bin").write_bytes(b"keep workplace data")
        # The published bootstrap requires every owned file during initialization.
        (target / "NOTICE").unlink()
    initial = snapshot(direct)
    assert snapshot(channel) == snapshot(recovery_target) == initial
    feed_path = root / "channel.json"
    source = workplace / "packages/processforge/package.yaml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        yaml.safe_dump(
            {
                "id": "processforge",
                "type": "processforge_distribution",
                "version": PUBLIC_VERSION,
                "update_sites": [
                    {
                        "id": "local-release",
                        "enabled": True,
                        "manifest_url": feed_path.as_uri(),
                        "channel": "stable",
                        "priority": 10,
                        "trust": {"require_https": False, "require_sha256": True},
                        "changelog_url": feed_path.as_uri(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def refresh(
        label: str,
        selected_version: str,
        kind: str = "processforge_core",
        *,
        legacy: bool = False,
        selected: Path = workplace,
        target: Path = channel,
    ) -> dict[str, Any]:
        feed = {
            "schema_version": 1,
            "product": {"id": "processforge"},
            "channels": {"stable": {"latest": selected_version}},
            "subjects": [
                {
                    "type": kind,
                    "id": "processforge",
                    "versions": [
                        {
                            "version": selected_version,
                            "channels": ["stable"],
                            "artifacts": [
                                {
                                    "type": "distribution",
                                    "format": "zip",
                                    "url": archive.as_uri(),
                                    "size": archive.stat().st_size,
                                    "sha256": args.sha256,
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        feed_path.write_text(json.dumps(feed), encoding="utf-8")
        entry = published_client if legacy else client
        run(
            label + "-refresh",
            entry,
            "update",
            "candidates",
            "refresh",
            "--workplace",
            selected,
            *(() if legacy else ("--core-root", target)),
        )
        return json.loads((selected / "runtime/update/candidates.json").read_bytes())

    def stage(
        label: str,
        selected_version: str,
        *,
        legacy: bool = False,
        selected: Path = workplace,
        target: Path = channel,
    ) -> tuple[str, Path]:
        cache = refresh(
            label, selected_version, legacy=legacy, selected=selected, target=target
        )
        [candidate] = cache["candidates"]
        assert candidate["installed_version"] == PUBLIC_VERSION
        assert candidate["subject"]["type"] == "processforge_core"
        assert candidate["subject"]["id"] == "processforge"
        assert candidate["available_version"] == selected_version
        assert candidate["sha256"] == args.sha256
        ident = candidate["id"]
        run(
            label + "-stage",
            published_client if legacy else client,
            "update",
            "stage",
            "--candidate",
            ident,
            "--workplace",
            selected,
        )
        stage_record = selected / "runtime/update/staged" / ident / "stage-record.yaml"
        record = yaml.safe_load(stage_record.read_bytes())
        staged = selected / record["artifact"]["path"]
        assert sha256(staged.read_bytes()) == args.sha256
        return ident, staged

    registered = yaml.safe_load(source.read_bytes())
    registry = workplace / "registries/update-sources.yaml"
    registry.parent.mkdir(exist_ok=True)
    declared = {
        **registered["update_sites"][0],
        "subjects": [{"type": "processforge_distribution", "ids": ["processforge"]}],
    }

    def configure(enabled: bool, *, require_signature: bool = False) -> None:
        trust = {**declared["trust"], "signature_required": require_signature}
        registry.write_text(
            yaml.safe_dump(
                {
                    "schema_version": 1,
                    "product": "processforge",
                    "sources": [{**declared, "enabled": enabled, "trust": trust}],
                }
            ),
            encoding="utf-8",
        )

    # The published release writes JSON. Finish its scenario before the first
    # SQL publication in this Workplace, as an operator upgrading in place would.
    configure(True)
    old_id, _ = stage("published", version, legacy=True)
    old_result = run(
        "published-verify",
        published_client,
        "update",
        "verify",
        "--candidate",
        old_id,
        "--workplace",
        workplace,
        expected=1,
    )
    assert "artifact subject id mismatch" in old_result
    source.unlink()

    legacy = workplace / "runtime/update/notifications.json"
    notices = json.loads(legacy.read_bytes())["notifications"]
    [notice] = [row for row in notices if row["candidate_id"] == old_id]
    run(
        "published-acknowledge",
        published_client,
        "update",
        "notifications",
        "acknowledge",
        "--workplace",
        workplace,
        "--notification",
        notice["id"],
    )
    original = legacy.read_bytes()
    imported = json.loads(original)["notifications"]
    [confirmed] = [row for row in imported if row["id"] == notice["id"]]
    assert confirmed["status"] == "acknowledged" and confirmed["acknowledged_at"]
    inbox = ("update", "notifications")
    where = ("--workplace", workplace)
    listing = (*inbox, "list", *where, "--json")
    import_command = (*inbox, "migrate", *where)
    assert "migration_required" in run("pending-list", client, *listing, expected=1)
    assert "NOTIFICATIONS: pending" in run("import-plan", client, *import_command)
    assert legacy.read_bytes() == original
    run("import", client, *import_command, "--apply", "--offline-confirmed")
    assert not legacy.exists()
    assert legacy.with_suffix(".json.migrated").read_bytes() == original
    assert json.loads(run("imported-list", client, *listing)) == {
        "schema_version": 1,
        "notifications": imported,
    }

    configure(False)
    disabled = refresh("disabled", version)
    assert disabled["candidates"] == []
    for local_type in ("process_package", "processforge_distribution"):
        source.write_text(
            yaml.safe_dump({**registered, "type": local_type}), encoding="utf-8"
        )
        cache = refresh("package-site-" + local_type, version)
        assert cache["candidates"] == []
        assert snapshot(channel) == initial
    source.unlink()
    configure(True, require_signature=True)
    signed = refresh("signature-required", version)
    assert signed["candidates"] == []
    assert [row["reason"] for row in signed["conflicts"]] == [
        "Core update source requires signature verification, which is unavailable"
    ]
    configure(True)
    for selected in (direct_wp, recovery_wp):
        (selected / "registries/update-sources.yaml").write_bytes(registry.read_bytes())
    cache = refresh("wrong-type", version, "process_package")
    assert cache["candidates"] == []
    assert [row["reason"] for row in cache["conflicts"]] == [
        "Core update source subject mismatch"
    ]
    wrong_version = version.split("-")[0].split("+")[0] + "-qualification.99"
    ident, _ = stage("wrong-version", wrong_version)
    before_refusal = snapshot(workplace)
    wrong = run(
        "wrong-version",
        client,
        "update",
        "verify",
        "--candidate",
        ident,
        "--workplace",
        workplace,
        "--core-root",
        channel,
        expected=1,
    )
    assert "FAIL: core_version_mismatch:" in wrong
    assert snapshot(channel) == initial and snapshot(workplace) == before_refusal

    ident, staged = stage("core", version)
    refreshed = json.loads(run("refreshed-list", client, *listing))["notifications"]
    assert confirmed in refreshed and not legacy.exists()
    selection = ("--candidate", ident, "--workplace", workplace)
    apply = ("update", "apply", *selection, "--core-root", channel)
    run("fixed-verify", client, "update", "verify", *selection, "--core-root", channel)
    before_refusal = snapshot(workplace)
    unconfirmed = run("no-confirm", client, *apply, expected=1)
    assert unconfirmed.strip() == "FAIL: update apply requires --confirm"
    assert snapshot(channel) == initial and snapshot(workplace) == before_refusal
    with staged.open("ab") as handle:
        handle.write(b"damaged staging")
    result = run("corrupt", client, *apply, "--confirm", expected=1)
    assert "archive_checksum_mismatch" in result and snapshot(channel) == initial
    ident, staged = stage("restaged", version)
    assert ident == selection[1]

    recovery_id, recovery_staged = stage(
        "recovery", version, selected=recovery_wp, target=recovery_target
    )
    assert recovery_staged != staged
    local = ("--archive", archive, "--workplace-root", direct_wp, "--core-root", direct)
    unavailable_feed = feed_path.with_suffix(".offline")
    feed_path.rename(unavailable_feed)
    plan_a = canonical_result(
        run("direct-plan", client, "core-update", "plan", *local, offline=True)
    )
    plan_b = canonical_result(
        run("channel-plan", client, *apply, "--dry-run", "--confirm")
    )
    fields = (
        "status",
        "blockers",
        "counts",
        "added",
        "changed",
        "removed",
        "restored",
        "missing_owned",
    )
    assert {k: plan_a[k] for k in fields} == {k: plan_b[k] for k in fields}
    assert plan_a["status"] == "planned" and not plan_a["blockers"]
    assert "NOTICE" in plan_a["missing_owned"]
    assert snapshot(channel) == snapshot(direct) == snapshot(recovery_target) == initial
    for plan, selected in ((plan_a, direct_wp), (plan_b, workplace)):
        migration = plan["workplace_migration"]
        assert Path(migration["workplace_root"]) == selected
        assert migration["status"] == "not_applicable" and not migration["operations"]
    before_update = {selected: snapshot(selected) for _, selected in targets}

    result_a = canonical_result(
        run(
            "direct-apply",
            client,
            "core-update",
            "apply",
            *local,
            "--confirm",
            offline=True,
        )
    )
    unavailable_feed.rename(feed_path)
    result_b = canonical_result(run("channel-apply", client, *apply, "--confirm"))
    recovery_apply = (
        "update",
        "apply",
        "--candidate",
        recovery_id,
        "--workplace",
        recovery_wp,
        "--core-root",
        recovery_target,
        "--confirm",
    )
    with prevent_replacement(recovery_target):
        interrupted = run("interrupted", client, *recovery_apply, expected=1)
        rejected = canonical_result(interrupted)
        assert rejected["error"]["code"] == "file_operation_failed"
    saved_archive, retained = retained_release(recovery_wp, interrupted, meta)
    assert retained.keys().isdisjoint(before_update[recovery_wp])
    repaired = canonical_result(
        run(
            "resume",
            client,
            "core-update",
            "repair",
            "--resume",
            "--archive",
            saved_archive,
            "--core-root",
            recovery_target,
            "--workplace-root",
            recovery_wp,
            "--confirm",
        )
    )
    assert repaired["resumed"] and repaired["failure_history"]
    results = (result_a, result_b, repaired)
    for (target, selected), applied in zip(targets, results, strict=True):
        assert (
            applied["status"] == "applied" and applied["available_version"] == version
        )
        assert applied["archive_sha256"] == args.sha256
        assert applied["maintenance_mode"] == "file_only"
        assert applied["workplace_migration"] is None
        assert applied["backed_up"]["NOTICE"] is None
        assert (selected / "private-data.bin").read_bytes() == b"keep workplace data"
        after = snapshot(selected)
        for guard in (
            "runtime/pf-runtime/.runtime.lock.lock.guard",
            "registries/.installed-subjects.yaml.lock.guard",
        ):
            if guard in after and guard not in before_update[selected]:
                assert after.pop(guard) == sha256(b"")
        expected = before_update[selected]
        if selected == recovery_wp:
            expected = expected | retained
        assert after == expected, target.name
        status = canonical_result(
            run(
                "status-" + target.name,
                target,
                "core-update",
                "status",
                "--core-root",
                target,
            )
        )
        assert status["version"] == version and not status["incomplete_update"]
        assert (
            target / "processforge-core.manifest.json"
        ).read_bytes() == target_manifest
        for item in json.loads(target_manifest)["files"]:
            assert (
                sha256((target / item["relative_path"]).read_bytes()) == item["sha256"]
            ), item["relative_path"]
        assert all(not (target / path).exists() for path in plan_a["removed"])
        assert (target / "user-notes.txt").read_bytes() == b"local\x00data"
    run(
        "refresh-after-apply",
        client,
        "update",
        "candidates",
        "refresh",
        "--workplace",
        workplace,
        "--core-root",
        channel,
    )
    cache = json.loads((workplace / "runtime/update/candidates.json").read_bytes())
    assert cache["candidates"] == [] and cache["conflicts"] == []
    for target, selected in ((older_target, clean), *targets):
        diagnostics = run(
            "doctor-" + target.name, target, "doctor-workplace", "--root", selected
        )
        assert "FAIL:" not in diagnostics
        for check in (
            "PASS: configuration.yaml valid",
            "PASS: workplace manifest matches workplace.schema.json",
            "PASS: path constant PF_DISTRIBUTION resolves",
        ):
            assert check in diagnostics, (target.name, check)
    evidence = {
        "os": host_info.platform(),
        "python": sys.version,
        "predecessor_sha256": PUBLIC_SHA256,
        "source_commit": args.commit,
        "candidate_version": version,
        "candidate_sha256": args.sha256,
        "default_source": release["manifest_url"],
        "default_available_version": release["available_version"],
        "default_archive_sha256": release["sha256"],
        "verified_files": len(json.loads(target_manifest)["files"]),
        "plan_counts": plan_a["counts"],
        "workplace_migration": plan_a["workplace_migration"]["status"],
        "isolated_workplaces": len(before_update),
        "recovery_resumed": repaired["resumed"],
        "verified_recovery_files": len(retained),
        "verified_installations": len(results),
    }
    (out / "result.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(evidence))


if __name__ == "__main__":
    main()
