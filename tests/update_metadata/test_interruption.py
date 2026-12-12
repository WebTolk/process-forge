"""Crash ordinary package commands at real filesystem boundaries in a private Workplace."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "src")]
from smoke_update_stage_verify_apply_file_provider import snapshot_tree  # noqa: E402
from update_smoke_helpers import (  # noqa: E402
    first_candidate_id,
    make_update_fixture,
    require_ok,
    run_pf,
    sha256,
    write_json,
)

SUBJECT = "acme.software-processes"
DEFINITION = "processes/example.yaml"


def child(point: str, workplace: Path, candidate: str) -> None:
    """Run a package update child with a fault at the selected boundary."""
    import processforge as cli

    from processforge_core.maintenance import update_metadata
    from processforge_core.process_catalog import service

    live = workplace / "packages" / SUBJECT

    def barrier() -> None:
        print("AT_BOUNDARY", flush=True)
        if sys.stdin.readline().strip() != "continue":
            raise RuntimeError("parent closed the boundary")

    def extract(archive: Path, target: Path) -> None:
        with zipfile.ZipFile(archive) as staged:
            target.mkdir(exist_ok=True)
            (target / "package.yaml").write_bytes(staged.read("package.yaml"))
        if point == "disk-full":
            raise OSError(errno.ENOSPC, "test disk full")
        os._exit(73)

    rename = Path.rename
    replace = os.replace
    write = update_metadata._write
    resolve = service._resolve_process_definition

    def move(source, target):
        result = rename(source, target)
        if source == live:
            barrier()
            os._exit(73)
        return result

    def publish(source, target):
        result = replace(source, target)
        if Path(target) == live:
            os._exit(73)
        return result

    def registry(path, data):
        write(path, data)
        if path == workplace / "registries/installed-subjects.yaml":
            os._exit(73)

    def read(*args, **kwargs):
        result = resolve(*args, **kwargs)
        barrier()
        return result

    with ExitStack() as stack:
        if point in ("disk-full", "extract-exit"):
            stack.enter_context(patch.object(cli, "safe_extract_zip", extract))
        elif point == "read-across-switch":
            stack.enter_context(
                patch.object(service, "_resolve_process_definition", read)
            )
        elif point in ("parked", "rollback-parked"):
            stack.enter_context(patch.object(Path, "rename", move))
        elif point == "new-visible":
            stack.enter_context(patch.object(os, "replace", publish))
        elif point == "registry-published":
            stack.enter_context(patch.object(update_metadata, "_write", registry))
        elif point == "invalidation-failed":
            from processforge_core.resources.index_maintenance import (
                IndexMaintenanceError,
            )

            stack.enter_context(
                patch.object(
                    cli.WorkplaceIndexMaintenanceService,
                    "mark_dirty",
                    side_effect=IndexMaintenanceError(
                        "search_maintenance_state_write_failed"
                    ),
                )
            )
        else:
            raise AssertionError(point)
        if point == "read-across-switch":
            sys.argv = [
                "pf",
                "process-show",
                str(live / DEFINITION),
                "--project-root",
                str(workplace),
                "--workplace",
                str(workplace),
            ]
        else:
            action = "rollback" if point == "rollback-parked" else "apply"
            sys.argv = [
                "pf",
                "update",
                action,
                "--candidate",
                candidate,
                "--workplace",
                str(workplace),
            ]
            if action == "apply":
                sys.argv.append("--confirm")
        raise SystemExit(cli.main())


class PackageInterruption(unittest.TestCase):
    """Exercise package activation and recovery when a process is interrupted."""

    def setUp(self) -> None:
        """Prepare a workplace with an installed package and update candidate."""
        temporary = tempfile.TemporaryDirectory(prefix="pf-package-switch-")
        self.addCleanup(temporary.cleanup)
        self.workplace = Path(temporary.name).resolve()
        fixture = make_update_fixture(self.workplace)
        (self.workplace / "workplace.yaml").write_text(
            "schema_version: 1\n", encoding="utf-8"
        )
        self.live = self.workplace / "packages" / SUBJECT
        self.definition = self.live / DEFINITION
        self.definition.parent.mkdir()
        self.definition.write_text(
            "id: old-definition\ntitle: Old definition\nstages: []\n", encoding="utf-8"
        )
        if os.name == "nt":
            from processforge_core.egress.windows import current_sid

            subprocess.run(
                [
                    "icacls",
                    str(self.definition),
                    "/inheritance:r",
                    "/grant:r",
                    f"*{current_sid()}:(F)",
                ],
                check=True,
                stdout=subprocess.PIPE,
            )
            self.definition.chmod(stat.S_IREAD)
        else:
            self.definition.chmod(0o751)
        from processforge_platforms.file_security import native_file_security

        self.security = native_file_security()
        self.descriptor = self.security.fingerprint(self.definition)
        self.mode = stat.S_IMODE(self.definition.stat().st_mode)
        self.before = snapshot_tree(self.live)
        self.registry = self.workplace / "registries/installed-subjects.yaml"
        self.original = self.registry.read_bytes()
        archive = Path(fixture["artifact"])
        with zipfile.ZipFile(archive, "a") as out:
            out.writestr(
                DEFINITION, "id: new-definition\ntitle: New definition\nstages: []\n"
            )
        self.site = Path(fixture["manifest"])
        manifest = json.loads(self.site.read_bytes())
        manifest["channels"]["stable"]["versions"][0]["sha256"] = sha256(archive)
        write_json(self.site, manifest)
        require_ok(
            run_pf(
                "update", "candidates", "refresh", "--workplace", str(self.workplace)
            )
        )
        self.candidate = first_candidate_id(self.workplace)
        require_ok(self.update("stage"))
        self.runtime = self.workplace / "runtime/update"
        self.receipt = self.runtime / "applied" / self.candidate / "apply-record.yaml"
        self.backup = self.runtime / "backups" / self.candidate

    def update(self, action, *options):
        """Run the chosen package update operation against the fixture."""
        return run_pf(
            "update",
            action,
            "--workplace",
            str(self.workplace),
            "--candidate",
            self.candidate,
            *options,
        )

    def observe(self):
        """Read the package's current observable state through the CLI."""
        return run_pf(
            "process-show",
            str(self.definition),
            "--project-root",
            str(self.workplace),
            "--workplace",
            str(self.workplace),
        )

    @contextmanager
    def launch(self, point):
        """Start the update child with the selected interruption point."""
        with subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__)),
                "--child",
                point,
                str(self.workplace),
                self.candidate,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            try:
                yield process
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise

    def reach(self, process):
        """Wait for the child to reach its expected update boundary."""
        lines = []
        completed = threading.Event()

        def read_output():
            for line in process.stdout:
                lines.append(line.strip())
                if lines[-1] == "AT_BOUNDARY":
                    break
            completed.set()

        threading.Thread(target=read_output, daemon=True).start()
        if not completed.wait(90):
            process.kill()
            self.fail(f"timeout waiting for boundary: {lines}")
        self.assertIn("AT_BOUNDARY", lines, lines)

    def offline(self):
        """Remove update discovery inputs to exercise offline recovery."""
        (self.runtime / "candidates.json").unlink(missing_ok=True)
        self.site.unlink(missing_ok=True)

    def assert_restored(self):
        """Confirm restored package state on repeated reads."""
        for _ in range(2):
            require_ok(self.update("rollback"))
            self.assertEqual(self.before, snapshot_tree(self.live))
            self.assertEqual(stat.S_IMODE(self.definition.stat().st_mode), self.mode)
            self.assertEqual(
                self.security.fingerprint(self.definition), self.descriptor
            )
            self.assertEqual(
                yaml.safe_load(self.registry.read_bytes())["subjects"],
                yaml.safe_load(self.original)["subjects"],
            )
        self.assertIn("old-definition", require_ok(self.observe()))

    def test_preparation_preserves_the_old_generation(self):
        """Preserve the old generation through package update preparation."""
        for point, expected in (("disk-full", 1), ("extract-exit", 73)):
            with self.subTest(point=point), self.launch(point) as process:
                output, _ = process.communicate(timeout=90)
                self.assertEqual(process.returncode, expected, output)
                self.assertEqual(self.original, self.registry.read_bytes())
                self.assertEqual(self.before, snapshot_tree(self.live))
                self.assertFalse(self.receipt.exists())
                self.assertIn("old-definition", require_ok(self.observe()))
        require_ok(self.update("apply", "--confirm"))
        self.assertIn("new-definition", require_ok(self.observe()))
        self.assertEqual(
            yaml.safe_load(self.receipt.read_bytes())["installed_version"], "1.1.0"
        )
        self.assertTrue(
            (self.workplace / "runtime/search/invalidation.token").is_file()
        )
        self.offline()
        self.assert_restored()

    def test_reader_and_offline_recovery_between_directory_renames(self):
        """Keep reading and offline recovery safe across the directory rename gap."""
        with self.launch("parked") as process:
            try:
                self.reach(process)
                self.assertFalse(self.live.exists())
                result = self.observe()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("package_temporarily_unavailable", result.stdout)
            finally:
                process.communicate("continue\n", timeout=90)
            self.assertEqual(process.returncode, 73)
        self.assertFalse(self.receipt.exists())
        original_backup = snapshot_tree(self.backup)
        refused = self.update("apply", "--confirm")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(snapshot_tree(self.backup), original_backup)
        self.offline()
        doctor = run_pf("update", "doctor", "--workplace", str(self.workplace))
        self.assertEqual(doctor.returncode, 1, doctor.stdout)
        self.assertIn(f"update rollback --candidate {self.candidate}", doctor.stdout)
        self.assert_restored()

    def test_published_payload_and_registry_can_each_be_rolled_back(self):
        """Roll back payload publication and registry changes independently."""
        for point, version in (
            ("new-visible", "1.0.0"),
            ("registry-published", "1.1.0"),
        ):
            with self.subTest(point=point), self.launch(point) as process:
                output, _ = process.communicate(timeout=90)
                self.assertEqual(process.returncode, 73, output)
                self.assertIn(b"new-definition", self.definition.read_bytes())
                self.assertEqual(
                    yaml.safe_load(self.registry.read_bytes())["subjects"][0][
                        "version"
                    ],
                    version,
                )
                self.assertFalse(self.receipt.exists())
                self.assertIn("package_temporarily_unavailable", self.observe().stdout)
                cache = self.runtime / "candidates.json"
                saved = cache.read_bytes()
                cache.unlink()
                self.assert_restored()
                cache.write_bytes(saved)

    def test_failed_invalidation_cannot_report_success(self):
        """Require invalidation to succeed before reporting success."""
        with self.launch("invalidation-failed") as process:
            output, _ = process.communicate(timeout=90)
            self.assertEqual(process.returncode, 1, output)
            self.assertIn("search_maintenance_state_write_failed", output)
            self.assertNotIn("APPLIED:", output)
        self.assertFalse(self.receipt.exists())
        self.assertIn("package_temporarily_unavailable", self.observe().stdout)
        self.offline()
        self.assert_restored()

    def test_version_one_interrupted_history_blocks_reads_until_rollback(self):
        """Refuse reads through interrupted version-one history until rollback."""
        require_ok(self.update("apply", "--confirm"))
        metadata_path = self.backup / "installed-subject.yaml"
        data = yaml.safe_load(metadata_path.read_bytes())
        data.pop("package_publication")
        data["phase"] = "backup_ready"
        metadata_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        (self.runtime / "package-publication.json").unlink()
        self.receipt.unlink()
        self.registry.write_bytes(self.original)
        self.definition.unlink()
        self.offline()
        result = self.observe()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("package_temporarily_unavailable", result.stdout)
        self.assert_restored()

    def test_interrupted_rollback_preserves_the_only_backup(self):
        """Keep the only backup recoverable when rollback is interrupted."""
        require_ok(self.update("apply", "--confirm"))
        before = snapshot_tree(self.backup)
        self.offline()
        with self.launch("rollback-parked") as process:
            try:
                self.reach(process)
                self.assertIn("package_temporarily_unavailable", self.observe().stdout)
            finally:
                process.communicate("continue\n", timeout=90)
            self.assertEqual(process.returncode, 73)
        self.assertEqual(before, snapshot_tree(self.backup))
        self.assert_restored()

    def test_preparation_can_be_cancelled_offline(self):
        """Cancel prepared work using only the installed transaction state."""
        with self.launch("extract-exit") as process:
            output, _ = process.communicate(timeout=90)
            self.assertEqual(process.returncode, 73, output)
        self.offline()
        self.assert_restored()
        self.assertFalse((self.runtime / "preparing" / self.candidate).exists())

    def test_reader_started_before_a_complete_update(self):
        """Complete a read started before a concurrent update finishes."""
        with self.launch("read-across-switch") as process:
            try:
                self.reach(process)
                require_ok(self.update("apply", "--confirm"))
            finally:
                output, _ = process.communicate("continue\n", timeout=90)
            self.assertEqual(process.returncode, 1, output)
            self.assertIn("package_temporarily_unavailable", output)
            self.assertNotIn("old-definition", output)
        self.assertIn("new-definition", require_ok(self.observe()))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(sys.argv[2], Path(sys.argv[3]), sys.argv[4])
    else:
        unittest.main()
