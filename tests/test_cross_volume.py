import errno
import datetime
import json
import os
import subprocess
import stat
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_migrator as migration


@unittest.skipUnless(sys.platform == "darwin", "macOS metadata and copy tools")
class CrossVolumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source/repo"
        self.source.mkdir(parents=True)
        self.workspace = self.root / "target-volume"
        self.workspace.mkdir()
        self.target = self.workspace / "repo"
        self.state = self.root / "state"
        self.system_uuid = "source-fixture"
        self.target_uuid = "target-fixture"
        volumes = patch.object(migration.cross, "volume_uuid", side_effect=self.volume_uuid)
        volumes.start()
        self.addCleanup(volumes.stop)
        self.git("init", "-q")
        (self.source / "tracked").write_text("history")
        self.git("add", "tracked")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def volume_uuid(self, path):
        return self.target_uuid if path.is_relative_to(self.workspace) else self.system_uuid

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(["git", "-C", self.source, *args], env=env)

    def plan(self):
        plan = migration.build_migration_plan([self.source], self.workspace, state_dir=self.state)
        self.assertEqual(plan.errors, [])
        # Real external-device selection is exercised separately. Use two synthetic
        # volume identifiers here to run the macOS state machine without mounting.
        project, = plan.projects
        return replace(plan, projects=[replace(project, method="copy", operation_id="a" * 32, retain_original=True)])

    def record(self):
        return json.loads(next(self.state.glob("*.json")).read_text())

    def move(self, plan, status):
        items = migration.execute_migration_plan(plan, execute=True)
        self.assertEqual(items[0].status, status, items[0].message)
        return items[0]

    def test_copy_retains_original_and_reports_manual_cleanup(self):
        (self.source / "local").write_text("local")
        (self.source / "exec").write_text("executable")
        (self.source / "exec").chmod(0o750)
        (self.source / "link").symlink_to("local")
        hook = self.source / "tools/hooks/pre-commit"
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\nprintf 'copied-hook'\n")
        hook.chmod(0o750)
        (self.source / ".hooks").symlink_to("tools/hooks")
        self.git("config", "core.hooksPath", ".hooks")
        identity = self.source.stat().st_ino
        plan = self.plan()
        self.assertEqual(migration.execute_migration_plan(plan)[0].status, "dry-run")
        self.assertFalse(self.state.exists())
        self.move(plan, "moved")
        record = self.record()
        backup = Path(record["backup"])
        self.assertEqual(record["phase"], "complete")
        self.assertEqual(backup.name, f"repo-{date.today() + timedelta(days=30)}-{'a' * 32}")
        self.assertEqual(backup.stat().st_ino, identity)
        self.assertFalse(self.source.exists())
        result = subprocess.run(["git", "-C", self.target, "hook", "run", "pre-commit"],
                                capture_output=True, check=True)
        self.assertEqual(result.stdout + result.stderr, b"copied-hook")
        self.assertEqual(os.readlink(self.target / "link"), "local")
        self.assertEqual((self.target / "exec").stat().st_mode & 0o777, 0o750)
        self.move(plan, "already-moved")
        self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
        inventory = migration.build_migration_plan([backup.parent], self.root / "workspace", state_dir=self.state)
        self.assertFalse(inventory.projects)
        self.assertIn(str(backup), " ".join(inventory.skipped))
        backup.rename(self.root / "retained-by-user")
        result = migration.verify_migration_plan(plan)[0]
        self.assertEqual(result.status, "ok")
        self.assertIn("Rollback copy is no longer available", result.message)

    def test_resume_published_target_and_post_rename_edits(self):
        plan = self.plan()
        rename = migration._rename_exclusive
        write = migration.cross.RecordStore.write

        def interrupted_publish(source, target, identity):
            rename(source, target, identity)
            if target == self.target:
                raise OSError("interrupted after publication")

        with patch.object(migration, "_rename_exclusive", side_effect=interrupted_publish):
            self.move(plan, "failed")
        self.assertTrue(self.source.exists() and self.target.exists())
        self.assertEqual(self.record()["phase"], "publish")
        self.assertEqual(migration.verify_migration_plan(plan)[0].status, "incomplete")
        with self.assertRaises(migration.ProjectMigrationError):
            migration.update_codex_trust_paths(plan, self.root / "config", execute=True, trust_level="trusted")
        self.assertFalse((self.root / "config").exists())

        def interrupted_completion(store, record, **options):
            if record["phase"] == "complete":
                raise OSError("interrupted before completion record")
            write(store, record, **options)

        with patch.object(migration.cross.RecordStore, "write", interrupted_completion):
            self.move(plan, "failed")
        self.assertFalse(self.source.exists())
        record = self.record()
        self.assertEqual(record["phase"], "retain")
        self.assertTrue(Path(record["backup"]).is_dir())
        (self.target / "new-work").write_text("keep me")
        self.move(plan, "moved")
        self.assertEqual(self.record()["backup"], record["backup"])
        self.assertEqual((self.target / "new-work").read_text(), "keep me")

    def test_enospc_and_source_change_keep_original(self):
        plan = self.plan()
        copy = migration.cross.copy_repository

        def partial(source, stage):
            stage.mkdir()
            (stage / "partial").touch()
            raise OSError(errno.ENOSPC, "simulated copy failure")

        with patch.object(migration.cross, "copy_repository", side_effect=partial):
            self.move(plan, "failed")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())
        self.assertEqual(migration.verify_migration_plan(plan)[0].status, "incomplete")
        self.move(plan, "failed")

        def change_during_copy(source, stage):
            copy(source, stage)
            (source / "new").touch()

        project, = plan.projects
        changed = replace(plan, projects=[replace(project, operation_id="b" * 32)])
        with patch.object(migration.cross, "copy_repository", side_effect=change_during_copy):
            self.move(changed, "failed")
        self.assertTrue((self.source / "new").exists())
        self.assertFalse(self.target.exists())

    def test_changed_volume_is_rejected_before_creating_state(self):
        plan = self.plan()
        self.target_uuid = "replacement"
        self.move(plan, "unsafe")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())

    def test_special_entry_is_early_failure(self):
        plan = self.plan()
        os.mkfifo(self.source / "fifo")
        self.move(plan, "failed")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())

    def test_ownership_limit_is_reported_before_copying_repository(self):
        plan = self.plan()
        probe = migration.cross._probe_ownership

        def exercise_unsupported_group(directory, required):
            actual = (directory / "file").stat()
            probe(directory, required._replace(ownership=((stat.S_IFREG, actual.st_uid, actual.st_gid + 1),)))

        with patch.object(migration.cross, "_probe_ownership", side_effect=exercise_unsupported_group), \
                patch.object(os, "chown", side_effect=PermissionError(errno.EPERM, "group unavailable")), \
                patch.object(migration.cross, "copy_repository") as copy:
            result = self.move(plan, "failed")
        self.assertIn("group GID", result.message)
        self.assertIn("before copy", result.message)
        copy.assert_not_called()
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())

    def test_cross_day_recovery_refreshes_unperformed_rename_only(self):
        class Clock(date):
            day = date(2026, 11, 25)

            @classmethod
            def today(cls):
                return cls.day

        plan = self.plan()
        rename = migration._rename_exclusive

        def interrupt(before):
            def apply(source, target, identity):
                if before and source == self.source:
                    raise OSError("stopped before rename")
                rename(source, target, identity)
                if not before and source == self.source:
                    raise OSError("stopped after rename")
            return apply

        with patch.object(datetime, "date", Clock):
            with patch.object(migration, "_rename_exclusive", side_effect=interrupt(True)):
                self.move(plan, "failed")
            abandoned = Path(self.record()["backup"])
            self.assertIn("2026-12-25", abandoned.name)
            self.assertTrue(self.source.exists())
            Clock.day = date(2026, 11, 26)
            collision = abandoned.with_name(abandoned.name.replace("2026-12-25", "2026-12-26"))
            collision.mkdir()
            self.move(plan, "collision")
            self.assertTrue(collision.exists() and self.source.exists())
            self.assertEqual(Path(self.record()["backup"]), abandoned)
            collision.rmdir()
            with patch.object(migration, "_rename_exclusive", side_effect=interrupt(False)):
                self.move(plan, "failed")
            actual = Path(self.record()["backup"])
            self.assertEqual(actual, collision)
            self.assertTrue(actual.is_dir())
            self.assertFalse(self.source.exists() or abandoned.exists())
            Clock.day = date(2026, 11, 27)
            self.move(plan, "moved")
            self.assertEqual(Path(self.record()["backup"]), actual)


if __name__ == "__main__":
    unittest.main()
