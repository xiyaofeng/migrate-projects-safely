import errno
import datetime
import json
import os
import subprocess
import stat
import sys
import tempfile
import tomllib
import unittest
import io
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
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

    def test_retaining_original_accepts_added_root_provenance(self):
        original_metadata = migration.cross._mac_metadata
        plan = self.plan()
        inode = self.source.stat().st_ino

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key != migration.cross.PROVENANCE]
            if path.parent == self.source.parent and path != self.source:
                attrs.append((migration.cross.PROVENANCE, "added"))
            return sorted(attrs), acl

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            self.move(plan, "moved")
            record = self.record()
            self.assertEqual(record["phase"], "complete")
            self.assertEqual(record["provenance_count"], 0)
            self.assertEqual(Path(record["backup"]).stat().st_ino, inode)
            self.assertFalse(self.source.exists())
            self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
            self.move(plan, "already-moved")

    def test_retaining_original_accepts_added_root_macl_with_existing_provenance(self):
        plan = self.plan()
        macl = b"com.apple.macl".hex()
        provenance = migration.cross.PROVENANCE
        original_metadata = migration.cross._mac_metadata
        inode = self.source.stat().st_ino

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key not in (macl, provenance)]
            if path == self.source or path.parent == self.source.parent:
                attrs.append((provenance, "original"))
            if path.parent == self.source.parent and path != self.source:
                attrs.append((macl, "added"))
            return sorted(attrs), acl

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            self.move(plan, "moved")
            record = self.record()
            backup = Path(record["backup"])
            self.assertEqual(record["phase"], "complete")
            self.assertEqual(record["backup_identity"], record["source_identity"])
            self.assertEqual(backup.stat().st_ino, inode)
            self.assertEqual(dict(metadata(backup)[0])[macl], "added")
            self.assertEqual(dict(metadata(backup)[0])[provenance], "original")
            self.assertFalse(self.source.exists())
            self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
            self.move(plan, "already-moved")

    def test_retain_integrity_and_cli_gates(self):
        plan = self.plan()
        plan_path = self.root / "plan.json"
        migration._write_plan_json(plan, plan_path)
        plan_bytes = plan_path.read_bytes()
        config = self.root / "config.toml"
        config.write_text(f"[projects.{json.dumps(str(self.source))}]\ntrust_level = 'trusted'\n")
        config_bytes = config.read_bytes()
        record_path = self.state / (plan.projects[0].operation_id + ".json")
        macl = b"com.apple.macl".hex()
        provenance = migration.cross.PROVENANCE
        original_metadata = migration.cross._mac_metadata
        rename = migration._rename_exclusive
        retained_macl = "original"
        child_macl = False

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key not in (macl, provenance)]
            if path == self.source or path == self.target or path.name == "repository":
                attrs.append((macl, "original"))
            elif path.parent == self.source.parent:
                if retained_macl is not None:
                    attrs.append((macl, retained_macl))
            elif child_macl and path.name == "tracked" and path.parent.parent == self.source.parent:
                attrs.append((macl, "added"))
            return sorted(attrs), acl

        def interrupt(source, target, identity):
            rename(source, target, identity)
            if source == self.source:
                raise OSError("interrupted after retaining original")

        def cli(command, exit_code, status=None, *args):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                actual = migration.main([command, "--plan", str(plan_path), *args])
            self.assertEqual(actual, exit_code, stdout.getvalue() + stderr.getvalue())
            if status is not None:
                result, = json.loads(stdout.getvalue())
                self.assertEqual(result["status"], status, result)
                return result["message"]
            return stderr.getvalue()

        def rejected(message):
            self.assertIn(message, cli("execute", 1, "failed", "--execute"))
            cli("verify", 1, "incomplete")
            self.assertIn("Phase: retain", cli("trust", 1, None, "--config", str(config), "--execute"))
            self.assertEqual(record_path.read_bytes(), record_bytes)
            self.assertEqual(config.read_bytes(), config_bytes)
            self.assertEqual(plan_path.read_bytes(), plan_bytes)
            self.assertEqual((self.target / "new-work").read_bytes(), b"local edit")
            self.assertEqual(backup.stat().st_ino, inode)

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            with patch.object(migration, "_rename_exclusive", side_effect=interrupt):
                self.assertIn("interrupted after retaining original", cli("execute", 1, "failed", "--execute"))
            record = self.record()
            record_bytes = record_path.read_bytes()
            backup = Path(record["backup"])
            inode = backup.stat().st_ino
            self.assertEqual(record["phase"], "retain")
            (self.target / "new-work").write_bytes(b"local edit")
            for retained_macl in (None, "replaced"):
                with self.subTest(retained_macl=retained_macl):
                    rejected("stable digest differs")
            retained_macl = "original"
            child_macl = True
            rejected("stable digest differs")
            child_macl = False
            subprocess.run(["chmod", "+a", "everyone allow read", backup / "tracked"], check=True)
            rejected("stable digest differs")
            subprocess.run(["chmod", "-N", backup / "tracked"], check=True)
            tracked_mode = stat.S_IMODE((backup / "tracked").stat().st_mode)
            (backup / "tracked").chmod(tracked_mode ^ stat.S_IXUSR)
            rejected("stable digest differs")
            (backup / "tracked").chmod(tracked_mode)

            lstat = Path.lstat
            real_tree = migration.cross.tree

            def unstable_tree(path, *args, **options):
                if path != backup:
                    return real_tree(path, *args, **options)
                root_samples = 0

                def changing_stat(entry):
                    nonlocal root_samples
                    info = lstat(entry)
                    if entry == backup:
                        root_samples += 1
                        if root_samples == 3:
                            return SimpleNamespace(**{
                                field: getattr(info, field) + (field == "st_ctime_ns")
                                for field in migration.cross.INSPECTION_FIELDS
                            })
                    return info

                with patch.object(Path, "lstat", changing_stat):
                    return real_tree(path, *args, **options)

            with patch.object(migration.cross, "tree", side_effect=unstable_tree):
                for _ in range(2):
                    rejected(f"changed during inspection: {backup} (st_ctime_ns)")
            (backup / "tracked").write_bytes(b"changed")
            rejected("stable digest differs")
            (backup / "tracked").write_bytes(b"history")

            def occupy_old_path(path, *args, **options):
                snapshot = real_tree(path, *args, **options)
                if path == backup:
                    self.source.symlink_to("missing")
                return snapshot

            with patch.object(migration.cross, "tree", side_effect=occupy_old_path):
                self.assertIn("became occupied", cli("execute", 1, "failed", "--execute"))
            self.assertTrue(self.source.is_symlink())
            self.source.unlink()
            self.assertEqual(record_path.read_bytes(), record_bytes)
            self.assertEqual(config.read_bytes(), config_bytes)
            for path, status in ((backup, "failed"), (self.target, "bad")):
                saved = path.with_suffix(".saved")
                path.rename(saved)
                subprocess.run(["ditto", saved, path], check=True)
                try:
                    self.assertIn("Repository identity differs", cli("execute", 1, status, "--execute"))
                    self.assertEqual(record_path.read_bytes(), record_bytes)
                    self.assertEqual(config.read_bytes(), config_bytes)
                finally:
                    path.rename(path.with_suffix(".replacement"))
                    saved.rename(path)
            self.target_uuid = "replacement-volume"
            self.assertIn("volume", cli("execute", 1, "unsafe", "--execute"))
            self.assertEqual(record_path.read_bytes(), record_bytes)
            self.assertEqual(config.read_bytes(), config_bytes)
            self.target_uuid = "target-fixture"
            cli("execute", 0, "moved", "--execute")
            self.assertEqual(self.record()["backup_identity"], record["source_identity"])
            cli("verify", 0, "ok")
            cli("execute", 0, "already-moved", "--execute")
            cli("trust", 0, "updated", "--config", str(config), "--execute")
            projects = tomllib.loads(config.read_text())["projects"]
            self.assertEqual(projects[str(self.target)]["trust_level"], "trusted")
            self.assertNotIn("trust_level", projects.get(str(self.source), {}))
            self.assertEqual((self.target / "new-work").read_bytes(), b"local edit")
            self.assertEqual(backup.stat().st_ino, inode)

    def test_resume_after_retain_checks_all_other_backup_changes(self):
        plan = self.plan()
        original_metadata = migration.cross._mac_metadata
        rename = migration._rename_exclusive
        child = self.source / "child"
        child.mkdir()
        added_child_provenance = False

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key != migration.cross.PROVENANCE]
            if ((path.parent == self.source.parent and path != self.source)
                    or (path.name == child.name and added_child_provenance)):
                attrs.append((migration.cross.PROVENANCE, "added"))
            return sorted(attrs), acl

        def interrupt_after_rename(source, target, identity):
            rename(source, target, identity)
            if source == self.source:
                raise OSError("interrupted after retaining original")

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            with patch.object(migration, "_rename_exclusive", side_effect=interrupt_after_rename):
                self.assertIn("interrupted after retaining original", self.move(plan, "failed").message)
            record = self.record()
            self.assertEqual(record["phase"], "retain")
            backup = Path(record["backup"])
            (self.target / "new-work").write_text("keep me")
            added_child_provenance = True
            self.assertIn("Cannot verify the retained original", self.move(plan, "failed").message)
            added_child_provenance = False
            subprocess.run(["xattr", "-w", "com.example.business", "changed", backup], check=True)
            self.assertIn("Cannot verify the retained original", self.move(plan, "failed").message)
            subprocess.run(["xattr", "-d", "com.example.business", backup], check=True)
            tracked = backup / "tracked"
            tracked.write_text("changed")
            self.assertIn("Cannot verify the retained original", self.move(plan, "failed").message)
            self.assertEqual(self.record(), record)
            tracked.write_text("history")
            self.move(plan, "moved")
            self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
            self.assertEqual((self.target / "new-work").read_text(), "keep me")

    def test_retaining_original_rejects_replaced_or_removed_root_provenance(self):
        plan = self.plan()
        original_metadata = migration.cross._mac_metadata
        retained_provenance = "replaced"

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key != migration.cross.PROVENANCE]
            if path == self.source:
                attrs.append((migration.cross.PROVENANCE, "present"))
            elif path.parent == self.source.parent and retained_provenance is not None:
                attrs.append((migration.cross.PROVENANCE, retained_provenance))
            return sorted(attrs), acl

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            self.assertIn("Cannot verify the retained original", self.move(plan, "failed").message)
            record = self.record()
            self.assertEqual(record["phase"], "retain")
            self.assertTrue(Path(record["backup"]).is_dir())
            retained_provenance = None
            self.assertIn("Cannot verify the retained original", self.move(plan, "failed").message)
            self.assertEqual(self.record(), record)

    def test_resume_publication_checks_then_pins_strict_target_digest(self):
        plan = self.plan()
        original_metadata = migration.cross._mac_metadata
        rename = migration._rename_exclusive
        write = migration.cross.RecordStore.write
        target_provenance = "added"
        target_macl = False
        changed_child = True

        def metadata(path):
            attrs, acl = original_metadata(path)
            attrs = [(key, value) for key, value in attrs if key != migration.cross.PROVENANCE]
            if path == self.target:
                attrs.append((migration.cross.PROVENANCE, target_provenance))
                if target_macl:
                    attrs.append((migration.cross.MACL, "added"))
            if path == self.target / "tracked" and changed_child:
                attrs.append((migration.cross.PROVENANCE, "child changed"))
            return sorted(attrs), acl

        def interrupt_publication(source, target, identity):
            rename(source, target, identity)
            if target == self.target:
                raise OSError("interrupted after publication")

        def interrupt_retain(store, record, **options):
            write(store, record, **options)
            if record["phase"] == "retain":
                raise OSError("interrupted before retaining original")

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            with patch.object(migration, "_rename_exclusive", side_effect=interrupt_publication):
                self.assertIn("interrupted after publication", self.move(plan, "failed").message)
            self.assertEqual(self.record()["phase"], "publish")
            self.assertIn("Final target or source differs", self.move(plan, "failed").message)
            self.assertTrue(self.source.exists())
            changed_child = False
            target_macl = True
            self.assertIn("Final target or source differs", self.move(plan, "failed").message)
            self.assertEqual(self.record()["phase"], "publish")
            target_macl = False
            with patch.object(migration.cross.RecordStore, "write", interrupt_retain):
                self.assertIn("interrupted before retaining original", self.move(plan, "failed").message)
            record = self.record()
            self.assertEqual(record["phase"], "retain")
            self.assertNotEqual(record["stage_digest"], record["target_digest"])
            self.assertEqual(record["provenance_count"], 0)
            target_provenance = "changed after verification"
            self.assertIn("changed before retaining the original", self.move(plan, "failed").message)
            self.assertTrue(self.source.exists())
            target_provenance = "added"
            legacy_v2 = dict(record)
            del legacy_v2["target_digest"]
            migration.cross.RecordStore(self.state).write(legacy_v2)
            self.assertIn("changed before retaining the original", self.move(plan, "failed").message)
            migration.cross.RecordStore(self.state).write(record)
            self.move(plan, "moved")
            self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")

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

    def test_provenance_comparison_and_strict_source(self):
        original = migration.cross._mac_metadata
        plan = self.plan()

        def metadata(path):
            attrs, acl = original(path)
            attrs = [(key, val) for key, val in attrs if key != migration.cross.PROVENANCE]
            if path.name == "tracked":
                attrs.append((migration.cross.PROVENANCE, "target" if path.is_relative_to(self.workspace) else "source"))
            return sorted(attrs), acl

        with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
            result = self.move(plan, "moved")
            self.assertIn("1 entries", result.message)
            self.assertEqual(self.record()["provenance_count"], 1)
            self.assertNotEqual(self.record()["digest"], self.record()["stage_digest"])
            self.assertIn("1 entries", self.move(plan, "already-moved").message)

    def test_non_provenance_differences_still_fail(self):
        original = migration.cross._mac_metadata
        for index, attribute in enumerate(("com.apple.macl", "com.apple.quarantine", "business", "ACL")):
            with self.subTest(attribute=attribute):
                plan = self.plan()
                project, = plan.projects
                plan = replace(plan, projects=[replace(project, operation_id=str(index) * 32)])

                def metadata(path):
                    attrs, acl = original(path)
                    if path.name == "tracked" and path.is_relative_to(self.workspace):
                        attrs = list(attrs) + [(migration.cross.PROVENANCE, "different")]
                        if attribute == "ACL":
                            acl = "different"
                        else:
                            attrs.append((attribute.encode().hex(), "different"))
                    return attrs, acl

                with patch.object(migration.cross, "_mac_metadata", side_effect=metadata):
                    result = self.move(plan, "failed")
                self.assertIn("tracked: ACL/xattrs", result.message)
                self.assertTrue(self.source.exists())
                self.assertFalse(self.target.exists())

    def test_real_stage_mutations_block_publication(self):
        copy = migration.cross.copy_repository
        (self.source / "untracked").write_text("local payload")
        subprocess.run(["xattr", "-w", "com.example.business", "original", self.source / "tracked"], check=True)
        for index, mutation in enumerate(("delete", "xattr", "acl")):
            plan = self.plan()
            project, = plan.projects
            plan = replace(plan, projects=[replace(project, operation_id=str(index) * 32)])

            def damaged(source, stage):
                copy(source, stage)
                if mutation == "delete":
                    (stage / "untracked").unlink()
                elif mutation == "xattr":
                    subprocess.run(["xattr", "-w", "com.example.business", "changed", stage / "tracked"], check=True)
                else:
                    subprocess.run(["chmod", "+a", "everyone allow read", stage / "tracked"], check=True)

            with patch.object(migration.cross, "copy_repository", side_effect=damaged):
                result = self.move(plan, "failed")
            self.assertIn("untracked" if mutation == "delete" else "tracked: ACL/xattrs", result.message)
            self.assertEqual((self.source / "untracked").read_text(), "local payload")
            self.assertFalse(self.target.exists())

    def test_complete_stage_resume_and_equal_length_source_change(self):
        plan = self.plan()
        write = migration.cross.RecordStore.write

        def stop_before_publish(store, record, **options):
            if record["phase"] == "publish":
                raise OSError("injected interruption before publish intent")
            write(store, record, **options)

        with patch.object(migration.cross.RecordStore, "write", stop_before_publish):
            self.move(plan, "failed")
        self.assertEqual(self.record()["phase"], "copying")
        self.assertFalse(self.target.exists())
        self.move(plan, "moved")
        self.assertEqual(self.record()["phase"], "complete")

    def test_equal_length_source_change_before_publication(self):
        plan = self.plan()
        write = migration.cross.RecordStore.write

        def change_after_verified_stage(store, record, **options):
            write(store, record, **options)
            if record["phase"] == "publish":
                (self.source / "tracked").write_text("changed")

        with patch.object(migration.cross.RecordStore, "write", change_after_verified_stage):
            result = self.move(plan, "failed")
        self.assertIn("changed before publication", result.message)
        self.assertFalse(self.target.exists())
        self.assertEqual((self.source / "tracked").read_text(), "changed")

    def test_offline_source_and_unrelated_backup_warning(self):
        plan = self.plan()
        self.move(plan, "moved")
        backup = Path(self.record()["backup"])
        config = self.root / "config.toml"
        config.write_text("# unchanged\n")
        self.system_uuid = "replacement"
        result = migration.verify_migration_plan(plan)[0]
        self.assertEqual(result.status, "unsafe")
        self.assertIn("Target identity and Git verified", result.message)
        with self.assertRaises(migration.ProjectMigrationError):
            migration.update_codex_trust_paths(plan, config, execute=True, trust_level="trusted")
        self.assertEqual(config.read_text(), "# unchanged\n")
        self.system_uuid = "source-fixture"
        self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
        objects = backup / ".git/objects"
        objects.rename(backup / ".git/old-objects")
        objects.mkdir()
        inventory = migration.build_migration_plan([self.target], self.root / "new", state_dir=self.state)
        self.assertEqual(inventory.errors, [])
        self.assertTrue(inventory.projects)
        self.assertIn("Warning:", " ".join(inventory.skipped))
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            exit_code = migration.main(["plan", "--source", str(self.target), "--destination", str(self.root / "new"),
                                        "--state-dir", str(self.state)])
        self.assertEqual(exit_code, 0)
        self.assertIn("Warning:", " ".join(json.loads(stdout.getvalue())["skipped"]))
        for scan in (backup.parent, backup, backup / ".git"):
            inventory = migration.build_migration_plan([scan], self.root / "new", state_dir=self.state)
            self.assertTrue(inventory.errors)
            self.assertFalse(inventory.projects)

    def test_legacy_completed_record_remains_readable(self):
        plan = self.plan()
        self.move(plan, "moved")
        record = self.record()
        record["version"] = 1
        for key in ("digest_format", "stage_digest", "target_digest", "provenance_count"):
            del record[key]
        store = migration.cross.RecordStore(self.state)
        store.write(record)
        self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
        for phase in ("copying", "publish", "retain"):
            record["phase"] = phase
            store.write(record)
            result = self.move(plan, "incomplete")
            self.assertIn("Legacy v1", result.message)
        record["version"] = 99
        store.write(record)
        self.assertIn(str(store.record_path(record["id"])), migration.verify_migration_plan(plan)[0].message)

    def test_provenance_path_count_matrix(self):
        provenance = migration.cross.PROVENANCE
        def row(attrs, acl=None):
            return (0o100644, 501, 20, 0, (attrs, acl), ["hash", "file"])
        left = {"same": row([(provenance, "same")]), "missing": row([(provenance, "a")]),
                "added": row([]), "different": row([(provenance, "b")]), "neither": row([])}
        right = {"same": row([(provenance, "same")]), "missing": row([]),
                 "added": row([(provenance, "new")]), "different": row([(provenance, "c")]), "neither": row([])}
        self.assertEqual(migration.cross.compare_entries(left, right), (None, 3))
        right["different"] = row([(provenance, "c"), ("business".encode().hex(), "lost")])
        self.assertEqual(migration.cross.compare_entries(left, right), ("different: ACL/xattrs", 0))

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
            legacy_v2 = self.record()
            abandoned = Path(legacy_v2["backup"])
            del legacy_v2["target_digest"]
            migration.cross.RecordStore(self.state).write(legacy_v2)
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
