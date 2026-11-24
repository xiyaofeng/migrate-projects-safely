import contextlib
import errno
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "project_migrator.py"
sys.path.insert(0, str(SCRIPT.parent))
import project_migrator as migrator


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source_root = self.root / "sources"
        self.workspace = self.root / "workspace"
        self.output = self.root / "plan.json"
        self.config = self.root / "config.toml"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def git(self, *args):
        return subprocess.run(["git", *map(str, args)], env=self.env, capture_output=True, check=True).stdout

    def repo(self, path, *, commit=False):
        path.mkdir(parents=True)
        self.git("init", "-q", path)
        if commit:
            (path / "tracked.txt").write_text("tracked")
            self.git("-C", path, "add", "tracked.txt")
            self.git("-C", path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "-qm", "fixture")
        return path

    def cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, SCRIPT, *map(str, args)], env=self.env,
                              cwd=cwd, text=True, capture_output=True)

    def save(self, *sources, destination=None):
        options = [arg for source in sources for arg in ("--source", source)]
        return self.cli("plan", *options, "--destination", destination or self.workspace, "--output", self.output)

    def action(self, name, *options):
        return self.cli(name, "--plan", self.output, *options)

    def assert_status(self, command, code, *statuses):
        self.assertEqual(command.returncode, code, command.stderr or command.stdout)
        self.assertEqual([entry["status"] for entry in json.loads(command.stdout)], list(statuses))

    def moved_fixture(self, name="repo"):
        source = self.repo(self.source_root / name)
        plan = migrator.build_migration_plan([source], self.workspace)
        self.assertEqual(plan.errors, [])
        self.assertEqual(migrator.execute_migration_plan(plan, execute=True)[0].status, "moved")
        return source, self.workspace / name, plan

    def test_cli_move_verify_resume_and_git_consumer(self):
        source = self.repo(self.source_root / "repo", commit=True)
        (source / ".gitignore").write_text("ignored\n")
        (source / "ignored").write_text("ignored bytes")
        (source / "local").write_text("untracked bytes")
        head = self.git("-C", source, "rev-parse", "HEAD")
        self.assertEqual(self.save(self.source_root).returncode, 0)
        self.assert_status(self.action("execute"), 0, "dry-run")
        self.assertFalse(self.workspace.exists())
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        self.assert_status(self.action("verify"), 0, "ok")
        self.assert_status(self.action("execute", "--execute"), 0, "already-moved")
        target = self.workspace / source.name
        self.assertFalse(source.exists())
        self.assertEqual(head, self.git("-C", target, "rev-parse", "HEAD"))
        self.assertIn(b"?? local", self.git("-C", target, "status", "--porcelain"))
        self.assertEqual((target / "ignored").read_text(), "ignored bytes")

    def test_stale_target_collision_and_unrelated_repo_after_source_gone(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        target = self.repo(self.workspace / source.name)
        self.assert_status(self.action("execute", "--execute"), 1, "collision")
        self.assert_status(self.action("verify"), 1, "collision")
        source.rename(self.root / "original")
        self.assert_status(self.action("verify"), 1, "bad")
        self.assert_status(self.action("execute", "--execute"), 1, "bad")
        self.assertNotEqual(self.action("trust", "--execute", "--config", self.config,
                                       "--trust-level", "trusted").returncode, 0)
        self.assertFalse(self.config.exists())
        self.assertTrue((target / ".git").is_dir())

    def test_verify_rejects_partial_git_target_without_source(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        source.rename(self.root / "original")
        (self.workspace / source.name / ".git").mkdir(parents=True)
        self.assert_status(self.action("verify"), 1, "bad")

    def test_external_objects_and_refs_block_every_mutating_entry_point(self):
        self.workspace = self.root / "destination/deep/workspace"
        for kind in ("pack directory", "loose object", "branch reference"):
            with self.subTest(kind=kind):
                self.output = self.root / f"{kind}.json"
                source = self.repo(self.source_root / kind, commit=True)
                if kind == "pack directory":
                    self.git("-C", source, "repack", "-ad")
                    self.git("-C", source, "prune-packed")
                    entry = source / ".git/objects/pack"
                elif kind == "loose object":
                    oid = self.git("-C", source, "rev-parse", "HEAD:tracked.txt").decode().strip()
                    entry = source / ".git/objects" / oid[:2] / oid[2:]
                else:
                    ref = self.git("-C", source, "symbolic-ref", "HEAD").decode().strip()
                    entry = source / ".git" / ref
                self.assertEqual(self.save(source).returncode, 0)
                external = self.root / f"external {kind}"
                entry.rename(external)
                entry.symlink_to(os.path.relpath(external, entry.parent), target_is_directory=external.is_dir())
                self.assertEqual(self.git("-C", source, "show", "HEAD:tracked.txt"), b"tracked")
                rejected = migrator.build_migration_plan([source], self.workspace)
                self.assertIn(str(entry), " ".join(rejected.errors))
                self.assert_status(self.action("execute"), 1, "bad")
                self.assert_status(self.action("execute", "--execute"), 1, "bad")
                self.assertTrue(entry.is_symlink())
                target = self.workspace / source.name
                self.workspace.mkdir(parents=True, exist_ok=True)
                source.rename(target)  # Simulate an external move using the previously valid plan.
                with self.assertRaises(subprocess.CalledProcessError):
                    self.git("-C", target, "show", "HEAD:tracked.txt")
                self.assert_status(self.action("verify"), 1, "bad")
                self.assert_status(self.action("execute", "--execute"), 1, "bad")
                for flags in ((), ("--execute",)):
                    result = self.action("trust", "--config", self.config, "--trust-level", "trusted", *flags)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(self.config.exists())

    def test_missing_historical_blob_fails_despite_working_head_and_index(self):
        source = self.repo(self.source_root / "repo", commit=True)
        old_blob = self.git("-C", source, "rev-parse", "HEAD:tracked.txt").decode().strip()
        (source / "tracked.txt").write_text("new content")
        self.git("-C", source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qam", "second")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        target = self.workspace / source.name
        (target / ".git/objects" / old_blob[:2] / old_blob[2:]).unlink()
        self.assertEqual(self.git("-C", target, "show", "HEAD:tracked.txt"), b"new content")
        self.assertIn(b"tracked.txt", self.git("-C", target, "ls-files", "--stage"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("-C", target, "show", "HEAD^:tracked.txt")
        result = self.action("verify")
        self.assert_status(result, 1, "bad")
        self.assertIn(old_blob, result.stdout)
        self.assertNotEqual(self.action("trust", "--config", self.config, "--execute").returncode, 0)
        self.assertFalse(self.config.exists())

    def test_local_pack_keeps_history_and_local_edits(self):
        source = self.repo(self.source_root / "repo", commit=True)
        self.git("-C", source, "repack", "-ad")
        self.git("-C", source, "prune-packed")
        self.assertTrue(list((source / ".git/objects/pack").glob("*.pack")))
        (source / "tracked.txt").write_text("working copy edit")
        (source / "untracked").write_text("local")
        before = self.git("-C", source, "show", "HEAD:tracked.txt")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        self.assert_status(self.action("verify"), 0, "ok")
        target = self.workspace / source.name
        self.assertEqual(self.git("-C", target, "show", "HEAD:tracked.txt"), before)
        self.assertEqual((target / "tracked.txt").read_text(), "working copy edit")
        self.assertEqual((target / "untracked").read_text(), "local")

    def test_legacy_and_invalid_plan_payloads(self):
        source = self.repo(self.source_root / "repo")
        plan = migrator.build_migration_plan([source], self.workspace)
        old = asdict(plan)
        del old["projects"][0]["identity"]
        for data in ([], {"projects": "nope"}, {**old, "destination_root": "relative"}, old):
            self.output.write_text(json.dumps(data))
            for command in ("execute", "verify", "trust"):
                with self.subTest(payload=data, command=command):
                    result = self.action(command, "--execute") if command != "verify" else self.action(command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.workspace.exists())

    def test_private_plan_does_not_overwrite_files_or_symlinks(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        saved = self.output.read_bytes()
        self.assertNotEqual(self.save(source).returncode, 0)
        self.assertEqual(self.output.read_bytes(), saved)
        self.output.unlink()
        target = self.root / "absent"
        self.output.symlink_to(target)
        self.assertNotEqual(self.save(source).returncode, 0)
        self.assertTrue(self.output.is_symlink())
        self.assertFalse(target.exists())

    def test_plan_loader_refuses_symlink_and_fifo(self):
        real_plan = self.root / "other-plan.json"
        real_plan.write_text("{}")
        self.output.symlink_to(real_plan)
        self.assertNotEqual(self.action("verify").returncode, 0)
        self.output.unlink()
        os.mkfifo(self.output)
        self.assertNotEqual(self.action("verify").returncode, 0)

    def test_nested_destination_and_overlapping_sources(self):
        outer = self.repo(self.source_root / "outer")
        inner = self.repo(outer / "inner")
        child_destination = outer / "elsewhere" / "workspace"
        self.assertEqual(self.save(outer, destination=child_destination).returncode, 2)
        self.assertNotEqual(self.action("execute", "--execute").returncode, 0)
        self.assertFalse(child_destination.parent.exists())
        self.output.unlink()
        self.assertEqual(self.save(outer, inner).returncode, 2)
        self.assertNotEqual(self.action("execute", "--execute").returncode, 0)
        self.assertTrue(inner.is_dir())
        self.assertFalse(self.workspace.exists())

    def test_case_unicode_collisions_and_dangling_link(self):
        for names in (("App", "app"), ("caf\N{LATIN SMALL LETTER E WITH ACUTE}", "cafe\N{COMBINING ACUTE ACCENT}")):
            with self.subTest(names=names):
                first = self.repo(self.source_root / names[0])
                second = self.repo(self.root / "other" / names[1])
                plan = migrator.build_migration_plan([first, second], self.workspace)
                self.assertIn("name collision", " ".join(plan.errors))
        self.workspace.mkdir()
        target = self.workspace / first.name
        target.symlink_to(self.root / "absent")
        plan = migrator.build_migration_plan([first], self.workspace)
        self.assertIn("Destination collision", " ".join(plan.errors))
        self.assertTrue(target.is_symlink())

    def test_destination_parent_redirected_after_plan(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        self.workspace.symlink_to(unrelated, target_is_directory=True)
        self.assert_status(self.action("execute", "--execute"), 1, "unsafe")
        self.assertEqual(list(unrelated.iterdir()), [])
        self.assertTrue(source.is_dir())

    def test_working_directory_safety(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        result = self.cli("execute", "--plan", self.output, "--execute", cwd=source)
        self.assert_status(result, 1, "unsafe")
        self.assertFalse(self.workspace.exists())

    def test_linked_worktree_both_directions_and_late_registration(self):
        main = self.repo(self.source_root / "main", commit=True)
        linked = self.root / "linked"
        plan = migrator.build_migration_plan([main], self.workspace)
        self.git("-C", main, "worktree", "add", "--detach", linked)
        for source in (main, linked):
            rejected = migrator.build_migration_plan([source], self.workspace)
            self.assertTrue(rejected.errors)
        self.assertEqual(migrator.execute_migration_plan(plan, execute=True)[0].status, "bad")
        self.assertIn(os.fsencode(linked), self.git("-C", main, "worktree", "list", "--porcelain"))
        self.git("-C", linked, "status")
        self.assertFalse(self.workspace.exists())

    def test_separate_git_dir_and_object_alternates_rejected(self):
        source = self.source_root / "separate"
        source.parent.mkdir()
        self.git("init", "--separate-git-dir", self.root / "metadata", source)
        plan = migrator.build_migration_plan([source], self.workspace)
        self.assertTrue(plan.errors)
        original = self.repo(self.root / "shared-origin", commit=True)
        copy = self.source_root / "shared-copy"
        self.git("clone", "--shared", original, copy)
        plan = migrator.build_migration_plan([copy], self.workspace)
        self.assertIn("alternates", " ".join(plan.errors))

    def test_initialized_submodule_moves_with_parent_only(self):
        origin = self.repo(self.root / "origin", commit=True)
        source = self.repo(self.source_root / "repo", commit=True)
        self.git("-C", source, "-c", "protocol.file.allow=always", "submodule", "add", origin, "libs/sub")
        child = source / "libs/sub"
        self.assertTrue(migrator.build_migration_plan([child], self.workspace).errors)
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        self.assert_status(self.action("verify"), 0, "ok")
        target = self.workspace / "repo/libs/sub"
        self.git("-C", target, "status", "--porcelain")
        self.assertEqual(self.git("-C", target, "show", "HEAD:tracked.txt"), b"tracked")

    def test_deinitialized_submodule_history_is_checked_and_preserved(self):
        origin = self.repo(self.root / "origin", commit=True)
        source = self.repo(self.source_root / "repo", commit=True)
        self.git("-C", source, "-c", "protocol.file.allow=always", "submodule", "add", origin, "libs/sub")
        self.git("-C", source, "submodule", "deinit", "-f", "libs/sub")
        metadata = Path(".git/modules/libs/sub")
        oid = self.git(f"--git-dir={source / metadata}", "rev-parse", "HEAD:tracked.txt").decode().strip()
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        target = self.workspace / source.name / metadata
        self.assertEqual(self.git(f"--git-dir={target}", "show", "HEAD:tracked.txt"), b"tracked")
        (target / "objects" / oid[:2] / oid[2:]).unlink()
        self.assert_status(self.action("verify"), 1, "bad")

    def test_repository_git_include_is_checked_before_moving(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        external = self.root / "git-config"
        external.write_text("[user]\nname = External Name\n")
        config = source / ".git/config"
        original = config.read_text()
        relative = os.path.relpath(external, config.parent)
        (config.parent / "portable").write_bytes(external.read_bytes())
        for block in (
            f"[include]\npath = {relative}\n",
            f'[includeIf "gitdir:{source}/.git"]\npath = portable\n',
        ):
            with self.subTest(block=block):
                config.write_text(original + block)
                self.assertEqual(self.git("-C", source, "config", "user.name").strip(), b"External Name")
                self.assertTrue(migrator.build_migration_plan([source], self.workspace).errors)
                self.assert_status(self.action("execute", "--execute"), 1, "bad")
                self.assertFalse(self.workspace.exists())

    def test_user_global_path_condition_is_outside_repository_include_policy(self):
        source = self.repo(self.source_root / "repo", commit=True)
        global_config = self.root / "user-git-config"
        (self.root / "user-identity").write_text("[user]\nname = User Name\n")
        global_config.write_text(f'[includeIf "gitdir:{source}/.git"]\npath = user-identity\n')
        self.env["GIT_CONFIG_GLOBAL"] = str(global_config)
        self.assertEqual(self.git("-C", source, "config", "user.name").strip(), b"User Name")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        self.assert_status(self.action("verify"), 0, "ok")
        target = self.workspace / source.name
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("-C", target, "config", "user.name")
        self.assertEqual(self.git("-C", target, "show", "HEAD:tracked.txt"), b"tracked")

    def test_internal_relative_includes_survive_and_nested_external_is_blocked(self):
        source = self.repo(self.source_root / "repo", commit=True)
        branch = self.git("-C", source, "symbolic-ref", "--short", "HEAD").decode().strip()
        self.git("-C", source, "config", f"includeIf.onbranch:{branch}.path", "included")
        included = source / ".git/included"
        included.write_text("[include]\npath = ../settings/identity\n")
        identity = source / "settings/identity"
        identity.parent.mkdir()
        identity.write_text("[user]\nname = Portable Name\n")
        external = self.root / "git-config"
        external.write_text("[user]\nname = External Name\n")
        identity.write_text(identity.read_text() + f"[include]\npath = {external}\n")
        self.assertTrue(migrator.build_migration_plan([source], self.workspace).errors)
        identity.write_text("[user]\nname = Portable Name\n")
        self.assertEqual(self.git("-C", source, "config", "user.name").strip(), b"Portable Name")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        self.assert_status(self.action("verify"), 0, "ok")
        self.assertEqual(self.git("-C", self.workspace / source.name, "config", "user.name").strip(), b"Portable Name")

    def test_nested_external_worktree_blocks_parent(self):
        main = self.repo(self.root / "main", commit=True)
        outer = self.repo(self.source_root / "outer")
        self.git("-C", main, "worktree", "add", "--detach", outer / "linked")
        plan = migrator.build_migration_plan([outer], self.workspace)
        self.assertTrue(plan.errors)
        self.assertFalse(self.workspace.exists())

    def test_verified_old_path_alias_requires_exact_target_identity(self):
        source, target, plan = self.moved_fixture()
        source.symlink_to(target, target_is_directory=True)
        self.assertEqual(migrator.verify_migration_plan(plan)[0].status, "ok")
        self.assertEqual(migrator.execute_migration_plan(plan, execute=True)[0].status, "already-moved")
        source.unlink()
        elsewhere = self.repo(self.root / "elsewhere")
        source.symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(migrator.verify_migration_plan(plan)[0].status, "collision")

    def test_batch_runtime_failure_reports_all_items_and_resumes(self):
        sources = [self.repo(self.source_root / name) for name in ("a", "b", "c")]
        plan = migrator.build_migration_plan(sources, self.workspace)
        rename = migrator._rename_exclusive

        def inject(source, target, identity):
            if source.name == "b":
                raise OSError(errno.EXDEV, "injected cross-device rename")
            rename(source, target, identity)

        with patch.object(migrator, "_rename_exclusive", side_effect=inject):
            results = migrator.execute_migration_plan(plan, execute=True)
        self.assertEqual([entry.status for entry in results], ["moved", "unsupported", "blocked"])
        self.assertEqual([entry.status for entry in migrator.verify_migration_plan(plan)], ["ok", "missing", "missing"])
        self.assertTrue(sources[1].is_dir())
        self.assertFalse((self.workspace / "b").exists())
        self.assertEqual([entry.status for entry in migrator.execute_migration_plan(plan, execute=True)],
                         ["already-moved", "moved", "moved"])

    def test_exclusive_rename_protects_target_created_after_preflight(self):
        source = self.repo(self.source_root / "repo")
        plan = migrator.build_migration_plan([source], self.workspace)
        rename = migrator._rename_exclusive

        def race(source, target, identity):
            target.mkdir()
            rename(source, target, identity)

        with patch.object(migrator, "_rename_exclusive", side_effect=race):
            self.assertEqual(migrator.execute_migration_plan(plan, execute=True)[0].status, "collision")
        self.assertTrue((source / ".git").is_dir())
        self.assertEqual(list((self.workspace / "repo").iterdir()), [])

    def test_scan_hidden_tools_library_and_explicit_hidden_source(self):
        home = self.root / "home"
        tooling = self.repo(home / ".nvm" / "tool")
        valid = self.repo(home / "Projects" / "Library" / "business")
        hidden = self.repo(home / ".private" / "private-repo")
        installed = self.repo(home / "custom" / "skill")
        (home / "linked").symlink_to(valid, target_is_directory=True)
        with patch.object(Path, "home", return_value=home), patch.object(migrator, "SKILL_ROOT", installed):
            plan = migrator.build_migration_plan([home], self.workspace)
            self.assertEqual([item.source for item in plan.projects], [str(valid)])
            self.assertIn(str(tooling.parent), " ".join(plan.skipped))
            self.assertIn("active skill", " ".join(plan.skipped))
            self.assertIn("directory symlink", " ".join(plan.skipped))
            explicit = migrator.build_migration_plan([hidden], self.workspace)
            self.assertEqual([item.source for item in explicit.projects], [str(hidden)])
            protected = migrator.build_migration_plan([tooling], self.workspace)
            self.assertFalse(protected.projects)
            self.assertIn("tool tree", " ".join(protected.skipped))
            alias = home / ".NVM" / "tool"
            if alias.exists() and alias.samefile(tooling):
                protected_alias = migrator.build_migration_plan([alias], self.workspace)
                self.assertFalse(protected_alias.projects)
                self.assertIn("tool tree", " ".join(protected_alias.skipped))
            limited = migrator.build_migration_plan([home], self.workspace, max_depth=1)
            self.assertFalse(limited.projects)
            self.assertIn("depth limit", " ".join(limited.skipped))

    def test_inventory_reports_unreadable_and_rejects_fake_git(self):
        blocked = self.source_root / "blocked"
        blocked.mkdir(parents=True)
        (self.source_root / "fake/.git").mkdir(parents=True)
        blocked.chmod(0)
        try:
            plan = migrator.build_migration_plan([self.source_root], self.workspace)
        finally:
            blocked.chmod(0o700)
        if os.geteuid() != 0:
            self.assertIn("Cannot scan", " ".join(plan.errors))
        self.assertIn("fake", " ".join(plan.errors))
        self.assertFalse(plan.projects)

    def test_trust_blocks_unmoved_and_error_plans(self):
        source = self.repo(self.source_root / "repo")
        plan = migrator.build_migration_plan([source], self.workspace)
        before = b'# retained\nmodel = "sample"\n'
        self.config.write_bytes(before)
        for candidate in (plan, replace(plan, errors=["collision"])):
            for execute in (False, True):
                with self.assertRaises(migrator.ProjectMigrationError):
                    migrator.update_codex_trust_paths(candidate, self.config, execute=execute)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(list(self.root.glob("config.toml.before-*")), [])

    def test_trust_toml_forms_escaping_semantics_and_restart(self):
        source, target, plan = self.moved_fixture('a"\\b')
        old, new = map(lambda path: json.dumps(str(path)), (source, target))
        note = f"note = '''\n[projects.{old}]\n[projects.{new}]\n'''\n"
        unrelated = f"{note}number = nan\n# keep me\n"
        variants = [
            (f"[ projects . {old} ]\ntrust_level = 'trusted'\n"
             f"[projects.'{target}']\ntrust_level = 'untrusted'\n", "untrusted"),
            (f"[projects.'{source}']\ntrust_level = 'untrusted'\n"
             f"[projects.{new}.settings]\nflag = true\n", "untrusted"),
            (f"projects.{old}.trust_level = 'trusted'\n", "trusted"),
            (f"projects = {{ {old} = {{ trust_level = 'trusted', enabled = true }} }}\n", "trusted"),
        ]
        for suffix, desired in variants:
            with self.subTest(suffix=suffix):
                original = (unrelated + suffix).encode()
                self.config.write_bytes(original)
                previous_backups = set(self.root.glob("config.toml.before-*"))
                result = migrator.update_codex_trust_paths(plan, self.config, execute=True)
                self.assertEqual(result.status, "updated")
                backups = set(self.root.glob("config.toml.before-*")) - previous_backups
                self.assertEqual(len(backups), 1)
                backup, = backups
                self.assertEqual(backup.read_bytes(), original)
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                rewritten = self.config.read_text()
                self.assertIn(unrelated, rewritten)
                parsed = tomllib.loads(rewritten)["projects"]
                self.assertEqual(parsed[str(target)]["trust_level"], desired)
                self.assertNotIn("trust_level", parsed.get(str(source), {}))
                if "settings" in suffix:
                    self.assertEqual(parsed[str(target)]["settings"], {"flag": True})
                if "enabled" in suffix:
                    self.assertTrue(parsed[str(source)]["enabled"])
                self.assertNotIn(str(self.workspace), parsed)
                self.assertEqual(migrator.update_codex_trust_paths(plan, self.config, execute=True).status, "unchanged")
                self.assertEqual(self.config.read_text(), rewritten)

    def test_trust_default_does_not_create_file_and_explicit_scopes(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        options = ("--config", self.config, "--execute")
        self.assert_status(self.action("trust", *options), 0, "unchanged")
        self.assertFalse(self.config.exists())
        self.assertNotEqual(self.action("trust", *options, "--trust-level", "not-a-level").returncode, 0)
        self.assertNotEqual(self.action("trust", *options, "--include-workspace").returncode, 0)
        self.assertFalse(self.config.exists())
        self.config.write_text(f'# [projects.{json.dumps(str(self.workspace / "repo"))}]\n')
        self.assert_status(self.action("trust", *options, "--trust-level", "trusted"), 0, "updated")
        data = tomllib.loads(self.config.read_text())
        self.assertEqual(data["projects"], {str(self.workspace / "repo"): {"trust_level": "trusted"}})
        self.assert_status(self.action("trust", *options, "--trust-level", "untrusted", "--include-workspace"),
                           0, "updated")
        data = tomllib.loads(self.config.read_text())
        self.assertEqual(data["projects"][str(self.workspace)]["trust_level"], "untrusted")
        self.assertEqual(data["projects"][str(self.workspace / "repo")]["trust_level"], "trusted")

    def test_trust_preview_and_write_show_exact_transfer_and_workspace_scope(self):
        source = self.repo(self.source_root / "repo")
        self.assertEqual(self.save(source).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        target = self.workspace / source.name
        for level in ("trusted", "untrusted"):
            project_only = self.action("trust", "--config", self.config, "--trust-level", level)
            self.assert_status(project_only, 0, "dry-run")
            self.assertEqual(json.loads(project_only.stdout)[0]["changes"], [
                {"action": "add", "path": str(target), "before": None, "after": level, "source": None},
            ])
        self.assertFalse(self.config.exists())
        options = ("--config", self.config, "--include-workspace")
        original = f"[projects.{json.dumps(str(source))}]\ntrust_level = 'untrusted'\n"
        self.config.write_text(original)
        preview = self.action("trust", *options, "--trust-level", "trusted")
        inverse = self.action("trust", *options, "--trust-level", "untrusted")
        self.assert_status(preview, 0, "dry-run")
        self.assert_status(inverse, 0, "dry-run")
        changes = json.loads(preview.stdout)[0]["changes"]
        self.assertEqual(changes, [
            {"action": "transfer", "path": str(target), "before": None, "after": "untrusted",
             "source": str(source)},
            {"action": "remove", "path": str(source), "before": "untrusted", "after": None, "source": None},
            {"action": "add", "path": str(self.workspace), "before": None, "after": "trusted", "source": None},
        ])
        self.assertNotEqual(inverse.stdout, preview.stdout)
        self.assertEqual(self.config.read_text(), original)
        self.assertFalse(list(self.root.glob("config.toml.before-*")))
        written = self.action("trust", *options, "--trust-level", "trusted", "--execute")
        self.assert_status(written, 0, "updated")
        self.assertEqual(json.loads(written.stdout)[0]["changes"], changes)
        repeat = self.action("trust", *options, "--trust-level", "untrusted")
        self.assert_status(repeat, 0, "dry-run")
        self.assertEqual(json.loads(repeat.stdout)[0]["changes"], [])

    def test_trust_preview_lists_removal_only_when_target_has_explicit_trust(self):
        source, target, plan = self.moved_fixture()
        self.config.write_text(
            f"[projects.{json.dumps(str(source))}]\ntrust_level = 'trusted'\n"
            f"[projects.{json.dumps(str(target))}]\ntrust_level = 'untrusted'\n"
        )
        preview = migrator.update_codex_trust_paths(plan, self.config)
        self.assertEqual([(item.action, item.path, item.before, item.after) for item in preview.changes],
                         [("remove", str(source), "trusted", None)])
        written = migrator.update_codex_trust_paths(plan, self.config, execute=True)
        self.assertEqual(written.changes, preview.changes)
        parsed = tomllib.loads(self.config.read_text())["projects"]
        self.assertEqual(parsed[str(target)]["trust_level"], "untrusted")

    def test_trust_prepare_and_replace_failures_preserve_config(self):
        _, _, plan = self.moved_fixture()
        self.config.write_text("invalid = [\n")
        with self.assertRaises(migrator.ProjectMigrationError):
            migrator.update_codex_trust_paths(plan, self.config, execute=True, trust_level="trusted")
        self.assertEqual(self.config.read_text(), "invalid = [\n")
        self.assertFalse(list(self.root.glob("config.toml.before-*")))
        original = "# preserve config\n"
        self.config.write_text(original)
        with patch.object(migrator.os, "replace", side_effect=OSError("injected pre-replacement failure")):
            with self.assertRaises(migrator.ProjectMigrationError):
                migrator.update_codex_trust_paths(plan, self.config, execute=True, trust_level="trusted")
        self.assertEqual(self.config.read_text(), original)
        backup, = self.root.glob("config.toml.before-*")
        self.assertEqual(backup.read_text(), original)
        self.assertFalse(list(self.root.glob(".config.toml.pending-*")))

    def test_trust_detects_other_writer_before_replacement(self):
        _, _, plan = self.moved_fixture()
        self.config.write_text("# original\n")
        write = migrator._write_temp

        def concurrent(parent, prefix, content, mode=0o600):
            result = write(parent, prefix, content, mode)
            if ".before-" in prefix:
                self.config.write_text("# external edit\n")
            return result

        with patch.object(migrator, "_write_temp", side_effect=concurrent):
            with self.assertRaisesRegex(migrator.ProjectMigrationError, "changed before replacement"):
                migrator.update_codex_trust_paths(plan, self.config, execute=True, trust_level="trusted")
        self.assertEqual(self.config.read_text(), "# external edit\n")

    def test_trust_rechecks_target_replaced_during_preparation(self):
        _, target, plan = self.moved_fixture()
        original = "# original\n"
        self.config.write_text(original)
        write = migrator._write_temp

        def swap_target(parent, prefix, content, mode=0o600):
            result = write(parent, prefix, content, mode)
            if ".before-" in prefix:
                target.rename(self.root / "original")
                self.repo(target)
            return result

        with patch.object(migrator, "_write_temp", side_effect=swap_target):
            with self.assertRaisesRegex(migrator.ProjectMigrationError, "identity differs"):
                migrator.update_codex_trust_paths(plan, self.config, execute=True, trust_level="trusted")
        self.assertEqual(self.config.read_text(), original)

    def test_concurrent_trust_invocations_preserve_both_updates(self):
        first = self.repo(self.source_root / "first")
        second = self.repo(self.source_root / "second")
        self.assertEqual(self.save(first).returncode, 0)
        self.assert_status(self.action("execute", "--execute"), 0, "moved")
        other_plan = self.root / "other-plan.json"
        self.assertEqual(self.cli("plan", "--source", second, "--destination", self.workspace,
                                  "--output", other_plan).returncode, 0)
        self.assert_status(self.cli("execute", "--plan", other_plan, "--execute"), 0, "moved")
        self.config.write_text("# existing\n")
        commands = [
            [sys.executable, SCRIPT, "trust", "--plan", path, "--config", self.config,
             "--trust-level", "trusted", "--execute"]
            for path in (self.output, other_plan)
        ]
        with contextlib.ExitStack() as stack:
            processes = [stack.enter_context(subprocess.Popen(command, env=self.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)) for command in commands]
            for process in processes:
                _stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stderr)
        settings = tomllib.loads(self.config.read_text())["projects"]
        self.assertEqual(settings, {str(self.workspace / path.name): {"trust_level": "trusted"}
                                    for path in (first, second)})
        self.assertEqual(len(list(self.root.glob("config.toml.before-*"))), 2)

    def test_main_uses_explicit_empty_argument_list(self):
        with patch.object(sys, "argv", ["host", "verify", "--plan", str(self.output)]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                migrator.main([])
        self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
