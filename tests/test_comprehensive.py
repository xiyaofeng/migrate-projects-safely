import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/project_migrator.py"
sys.path.insert(0, str(SCRIPT.parent))
import project_migrator as migration


class ComprehensiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.dst = self.root / "workspace/deep"
        self.env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def git(self, path, *args):
        return subprocess.check_output(["git", "-C", path, *args], env=self.env, stderr=subprocess.STDOUT)

    def repo(self, relative):
        path = self.root / relative
        path.mkdir(parents=True)
        self.git(path, "init", "-q")
        return path

    def plan(self, *sources, **options):
        return migration.build_migration_plan(sources, self.dst, **options)

    def move(self, plan):
        result, = migration.execute_migration_plan(plan, execute=True)
        self.assertEqual(result.status, "moved", result.message)
        return Path(result.path)

    def test_aliases_and_compatibility_symlink_keep_target_untrusted(self):
        source = self.repo("source/Café")
        alias = source.with_name("CAFE\N{COMBINING ACUTE ACCENT}")
        if not alias.exists() or not alias.samefile(source):
            self.skipTest("Fixture volume does not equate these spellings")
        plan = self.plan(alias, source)
        self.assertEqual(len(plan.projects), 1)
        self.assertIn(str(alias), plan.projects[0].source_spellings)
        target = self.move(plan)
        source.symlink_to(target.with_name(target.name.swapcase()), target_is_directory=True)
        self.assertTrue(source.samefile(target))
        config = self.root / "settings.toml"
        target_alias = target.with_name(target.name.swapcase())
        config.write_text(
            f'[projects.{json.dumps(str(alias))}]\ntrust_level="trusted"\ncustom=true\n'
            f'[projects.{json.dumps(str(target_alias))}]\ntrust_level="untrusted"\n'
        )
        preview = migration.update_codex_trust_paths(plan, config)
        self.assertIn("untrusted", [item.after for item in preview.changes])
        result = migration.update_codex_trust_paths(plan, config, execute=True)
        self.assertEqual(result.changes, preview.changes)
        entries = tomllib.loads(config.read_text())["projects"]
        self.assertEqual(entries[str(target)]["trust_level"], "untrusted")
        self.assertEqual(entries[str(alias)], {"custom": True})
        self.assertEqual(entries[str(target_alias)]["trust_level"], "untrusted")

    def test_conflicting_source_aliases_leave_config_bytes_untouched(self):
        source = self.repo("source/Repo")
        alias = source.with_name("repo")
        if not alias.exists():
            self.skipTest("Fixture volume is case sensitive")
        plan = self.plan(source)
        self.move(plan)
        config = self.root / "settings.toml"
        content = (
            f'[projects.{json.dumps(str(source))}]\ntrust_level="trusted"\n'
            f'[projects.{json.dumps(str(alias))}]\ntrust_level="untrusted"\n'
        )
        config.write_text(content)
        with self.assertRaisesRegex(migration.ProjectMigrationError, "Conflicting trust levels"):
            migration.update_codex_trust_paths(plan, config, execute=True)
        self.assertEqual(config.read_text(), content)

    def test_unrecorded_symlink_trust_key_is_never_reassigned(self):
        for compatibility_link in (False, True):
            with self.subTest(compatibility_link=compatibility_link):
                source = self.repo(f"source-{compatibility_link}/repo-{compatibility_link}")
                alias_dir = self.root / f"elsewhere-{compatibility_link}"
                alias_dir.mkdir()
                first = alias_dir / "intermediate"
                first.symlink_to(os.path.relpath(source, alias_dir), target_is_directory=True)
                alias = self.root / f"registered-{compatibility_link}"
                alias.symlink_to(first, target_is_directory=True)
                self.assertTrue(alias.samefile(source))
                plan = self.plan(source)
                target = self.move(plan)
                if compatibility_link:
                    source.symlink_to(target, target_is_directory=True)
                config = alias_dir / "config.toml"
                original = f'[projects.{json.dumps(str(alias))}]\ntrust_level="untrusted"\n'
                config.write_text(original)
                for level in (None, "trusted"):
                    for execute in (False, True):
                        with self.assertRaisesRegex(migration.ProjectMigrationError, "Unrecorded Codex trust alias"):
                            migration.update_codex_trust_paths(plan, config, execute=execute, trust_level=level)
                        self.assertEqual(config.read_text(), original)
                        self.assertFalse(list(alias_dir.glob("config.toml.before-*")))

    def test_explicit_source_symlink_transfers_and_other_dangling_links_are_unchanged(self):
        source = self.repo("source/repo")
        alias = self.root / "selected alias"
        alias.symlink_to(source, target_is_directory=True)
        unrelated = self.root / "unrelated stale path"
        unrelated.symlink_to(self.root / "gone")
        plan = self.plan(source, alias)
        self.assertEqual(plan.projects[0].source_spellings, tuple(sorted((str(source), str(alias)))))
        target = self.move(plan)
        config = self.root / "config.toml"
        config.write_text(
            f'[projects.{json.dumps(str(alias))}]\ntrust_level="untrusted"\n'
            f'[projects.{json.dumps(str(unrelated))}]\ntrust_level="trusted"\n'
        )
        migration.update_codex_trust_paths(plan, config, execute=True, trust_level="trusted")
        entries = tomllib.loads(config.read_text())["projects"]
        self.assertEqual(entries[str(target)]["trust_level"], "untrusted")
        self.assertEqual(entries[str(unrelated)]["trust_level"], "trusted")

    def test_damaged_completed_item_blocks_pending_items_before_first_move(self):
        pending = self.repo("sources/a")
        completed = self.repo("sources/z")
        (completed / "old").write_text("history")
        self.git(completed, "add", "old")
        self.git(completed, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        batch = self.plan(pending, completed)
        target = self.move(self.plan(completed))
        oid = self.git(target, "rev-parse", "HEAD:old").decode().strip()
        blob = target / ".git/objects" / oid[:2] / oid[2:]
        retained = self.root / "retained-blob"
        blob.rename(retained)
        failed = migration.execute_migration_plan(batch, execute=True)
        self.assertEqual([item.status for item in failed], ["blocked", "bad"])
        self.assertTrue(pending.is_dir())
        self.assertFalse((self.dst / pending.name).exists())
        retained.rename(blob)
        recovered = migration.execute_migration_plan(batch, execute=True)
        self.assertEqual([item.status for item in recovered], ["moved", "already-moved"])

    def test_scan_excludes_unreadable_venv_and_reports_all_conflicts(self):
        first = self.repo("first/One")
        second = self.repo("second/One")
        third = self.repo("third/Two")
        fourth = self.repo("fourth/Two")
        blocked = self.root / "first/blocked"
        blocked.mkdir()
        blocked.chmod(0)
        try:
            venv = self.repo("first/environment/dependency")
            (venv.parent / "pyvenv.cfg").touch()
            plan = self.plan(first.parent, second, third, fourth, exclude=[blocked])
        finally:
            blocked.chmod(0o700)
        summary = " ".join(plan.errors)
        self.assertIn("name collision", summary)
        self.assertIn(str(first), summary)
        self.assertIn(str(third), summary)
        self.assertNotIn("Permission denied", summary)
        self.assertIn("Python virtual environment", " ".join(plan.skipped))
        self.assertIn(str(blocked), " ".join(plan.skipped))

    def test_parent_selection_checks_independent_nested_repo_even_if_excluded(self):
        outer = self.repo("src/outer")
        nested = self.repo("src/outer/vendor/inner")
        plan = self.plan(outer, exclude=[nested])
        self.assertIn("Independent nested Git repository", " ".join(plan.errors))

    def test_hooks_and_local_remote_paths_follow_actual_git_behavior(self):
        source = self.repo("src/repo")
        hook = source / "hooks/pre-commit"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nprintf 'fixture-hook'\n")
        hook.chmod(0o755)
        self.git(source, "config", "core.hooksPath", str(hook.parent))
        self.assertEqual(self.git(source, "hook", "run", "pre-commit"), b"fixture-hook")
        self.assertIn("core.hooksPath", " ".join(self.plan(source).errors))
        self.git(source, "config", "core.hooksPath", "hooks")
        self.git(source, "remote", "add", "local", str(source))
        self.assertIn("remote.local.url", " ".join(self.plan(source).errors))
        stable = self.repo("remote")
        self.git(source, "remote", "set-url", "local", str(stable))
        self.git(source, "remote", "add", "network", "https://example.invalid/repo.git")
        target = self.move(self.plan(source))
        self.assertEqual(self.git(target, "hook", "run", "pre-commit"), b"fixture-hook")
        self.assertEqual(self.git(target, "remote", "get-url", "local").strip(), os.fsencode(stable))

    def test_relative_hook_symlinks_still_run_after_moving(self):
        for chained in (False, True):
            with self.subTest(chained=chained):
                source = self.repo(f"src/repo-{chained}")
                hook = source / "tools/hooks/pre-commit"
                hook.parent.mkdir(parents=True)
                hook.write_text("#!/bin/sh\nprintf 'relocated-hook'\n")
                hook.chmod(0o755)
                if chained:
                    (source / "config").mkdir()
                    (source / "config/current").symlink_to("../tools")
                    (source / ".hooks").symlink_to("config/current/hooks")
                else:
                    (source / ".hooks").symlink_to("tools/hooks")
                self.git(source, "config", "core.hooksPath", ".hooks")
                self.assertEqual(self.git(source, "hook", "run", "pre-commit"), b"relocated-hook")
                self.assertFalse((self.dst / source.name).exists())
                plan = self.plan(source)
                self.assertEqual(plan.errors, [])
                self.assertEqual(migration.execute_migration_plan(plan)[0].status, "dry-run")
                target = self.move(plan)
                self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
                self.assertEqual(self.git(target, "hook", "run", "pre-commit"), b"relocated-hook")

    def test_projected_root_aliases_use_target_volume_rules(self):
        self.dst = self.root / "Workspace/Deep"
        exercised = 0
        for name, alternate in (("repo", "REPO"), ("café", "cafe\N{COMBINING ACUTE ACCENT}")):
            with self.subTest(name=name, alternate=alternate):
                source = self.repo(f"src/{name}")
                original_alias = source.with_name(alternate)
                if not original_alias.exists() or not source.samefile(original_alias):
                    continue
                exercised += 1
                hook = source / "tools/hooks/pre-commit"
                hook.parent.mkdir(parents=True)
                hook.write_text("#!/bin/sh\nprintf 'alias-hook'\n")
                hook.chmod(0o755)
                (source / ".hooks").symlink_to(f"../{alternate}/tools/hooks")
                self.git(source, "config", "core.hooksPath", ".hooks")
                self.assertEqual(self.git(source, "hook", "run", "pre-commit"), b"alias-hook")
                target = self.move(self.plan(source))
                self.assertEqual(self.git(target, "hook", "run", "pre-commit"), b"alias-hook")
        if not exercised:
            self.skipTest("Fixture filesystem does not support the tested aliases")

    def test_batch_dependency_checks_run_before_any_move(self):
        provider = self.repo("source/a")
        consumer = self.repo("source/z")
        hook = provider / "hooks/pre-commit"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nprintf 'batch-hook'\n")
        hook.chmod(0o755)
        saved = self.plan(provider, consumer)
        self.assertEqual(saved.errors, [])
        self.git(consumer, "config", "core.hooksPath", str(hook.parent))
        self.assertEqual(self.git(consumer, "hook", "run", "pre-commit"), b"batch-hook")
        rejected = self.plan(provider, consumer)
        self.assertIn("core.hooksPath", " ".join(rejected.errors))
        for execute in (False, True):
            items = migration.execute_migration_plan(saved, execute=execute)
            self.assertEqual([item.status for item in items], ["blocked", "bad"])
            self.assertIn(str(provider), items[1].message)
            self.assertTrue(provider.exists() and consumer.exists())
            self.assertFalse(self.dst.exists())
        moved = self.move(self.plan(consumer))
        self.assertTrue(provider.exists())
        self.assertEqual(self.git(moved, "hook", "run", "pre-commit"), b"batch-hook")

    def test_batch_relative_dependency_survives_provider_moving_first(self):
        provider = self.repo("source/a")
        consumer = self.repo("source/b")
        hook = provider / "hooks/pre-commit"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nprintf 'sibling-hook'\n")
        hook.chmod(0o755)
        self.git(consumer, "config", "core.hooksPath", "../a/hooks")
        self.assertEqual(self.git(consumer, "hook", "run", "pre-commit"), b"sibling-hook")
        saved = self.plan(provider, consumer)
        self.assertEqual(saved.errors, [])
        self.move(self.plan(provider))
        states = migration.execute_migration_plan(saved, execute=True)
        self.assertEqual([item.status for item in states], ["already-moved", "moved"])
        self.assertEqual([item.status for item in migration.verify_migration_plan(saved)], ["ok", "ok"])
        self.assertEqual(self.git(self.dst / "b", "hook", "run", "pre-commit"), b"sibling-hook")

    def test_verify_and_trust_reject_a_legacy_batch_with_a_vacated_dependency(self):
        consumer = self.repo("source/a")
        provider = self.repo("source/b")
        saved = self.plan(consumer, provider)
        self.assertEqual(saved.errors, [])
        hook = provider / "hooks/pre-commit"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\nprintf 'legacy-hook'\n")
        hook.chmod(0o755)
        self.git(consumer, "config", "core.hooksPath", str(hook.parent))
        self.assertEqual(self.git(consumer, "hook", "run", "pre-commit"), b"legacy-hook")
        self.dst.mkdir(parents=True)
        consumer.rename(self.dst / consumer.name)
        provider.rename(self.dst / provider.name)
        self.assertEqual([item.status for item in migration.verify_migration_plan(saved)], ["bad", "ok"])
        config = self.root / "config.toml"
        with self.assertRaisesRegex(migration.ProjectMigrationError, "core.hooksPath"):
            migration.update_codex_trust_paths(saved, config, execute=True, trust_level="trusted")
        self.assertFalse(config.exists())

    def test_batch_projection_also_checks_remote_and_submodule_paths(self):
        consumer = self.repo("source/a")
        provider = self.repo("source/b")
        self.git(provider, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "fixture")
        self.git(consumer, "remote", "add", "origin", str(provider))
        oid = self.git(provider, "rev-parse", "HEAD").decode().strip()
        self.assertIn(oid.encode(), self.git(consumer, "ls-remote", "origin", "HEAD"))
        self.assertIn("remote.origin.url", " ".join(self.plan(consumer, provider).errors))
        self.git(consumer, "remote", "remove", "origin")
        (consumer / ".gitmodules").write_text(
            '[submodule "part"]\npath = vendor/part\nurl = https://example.invalid/part.git\n'
        )
        self.git(consumer, "add", ".gitmodules")
        self.git(consumer, "update-index", "--add", "--cacheinfo", f"160000,{oid},vendor/part")
        self.git(consumer, "config", "submodule.part.url", str(provider))
        self.assertIn("submodule.part.url", " ".join(self.plan(consumer, provider).errors))
        self.git(consumer, "config", "submodule.part.url", "../b")
        plan = self.plan(consumer, provider)
        self.assertEqual(plan.errors, [])
        self.assertEqual([item.status for item in migration.execute_migration_plan(plan, execute=True)],
                         ["moved", "moved"])
        moved = self.dst / consumer.name
        self.git(moved, "-c", "protocol.file.allow=always", "-c", "protocol.https.allow=never",
                 "submodule", "update", "--init")
        self.assertEqual(self.git(moved / "vendor/part", "rev-parse", "HEAD").decode().strip(), oid)
        self.assertEqual([item.status for item in migration.verify_migration_plan(plan)], ["ok", "ok"])

    def test_hook_symlink_must_not_break_or_change_its_dependency(self):
        source = self.repo("source/repo")
        inside = source / "tools/hooks"
        old_sibling = source.parent / "shared"
        new_sibling = self.dst / "shared"
        for directory, output in ((inside, "inside"), (old_sibling, "old"), (new_sibling, "new")):
            directory.mkdir(parents=True)
            hook = directory / "pre-commit"
            hook.write_text(f"#!/bin/sh\nprintf '{output}'\n")
            hook.chmod(0o755)
        self.git(source, "config", "core.hooksPath", ".hooks")
        alias = source / ".hooks"
        alias.symlink_to("tools/hooks")
        plan = self.plan(source)
        self.assertEqual(plan.errors, [])
        for link, output in ((inside, b"inside"), ("../shared", b"old")):
            with self.subTest(link=link):
                alias.unlink()
                alias.symlink_to(link)
                self.assertEqual(self.git(source, "hook", "run", "pre-commit"), output)
                self.assertIn("core.hooksPath", " ".join(self.plan(source).errors))
                self.assertEqual(migration.execute_migration_plan(plan, execute=True)[0].status, "bad")
                self.assertTrue(source.is_dir())
                self.assertFalse((self.dst / source.name).exists())

        stable = self.root / "shared"
        stable.mkdir()
        (old_sibling / "pre-commit").rename(stable / "pre-commit")
        # The same relative escape can be valid when both layouts reach the same directory.
        self.dst = self.root / "workspace"
        alias.unlink()
        alias.symlink_to("../../shared")
        self.assertEqual(self.git(source, "hook", "run", "pre-commit"), b"old")
        target = self.move(self.plan(source))
        self.assertEqual(self.git(target, "hook", "run", "pre-commit"), b"old")

    def test_local_remote_and_submodule_can_use_a_relocated_symlink(self):
        upstream = self.repo("seed/upstream")
        (upstream / "story").write_text("local history")
        self.git(upstream, "add", "story")
        self.git(upstream, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        oid = self.git(upstream, "rev-parse", "HEAD").decode().strip()
        source = self.repo("src/repo")
        (source / "tools").mkdir()
        self.git(upstream, "clone", "--quiet", "--bare", str(upstream), str(source / "tools/remote.git"))
        (source / ".mirror").symlink_to("tools/remote.git")
        self.git(source, "remote", "add", "origin", "./.mirror")
        (source / ".gitmodules").write_text('[submodule "part"]\npath = vendor/part\nurl = https://example.invalid/part.git\n')
        self.git(source, "add", ".gitmodules")
        self.git(source, "update-index", "--add", "--cacheinfo", f"160000,{oid},vendor/part")
        self.git(source, "config", "submodule.part.url", "./.mirror")
        advertised = self.git(source, "ls-remote", "origin", "HEAD")
        self.assertIn(oid.encode(), advertised)
        target = self.move(self.plan(source))
        self.assertEqual(self.git(target, "ls-remote", "origin", "HEAD"), advertised)
        self.git(target, "-c", "protocol.file.allow=always", "-c", "protocol.https.allow=never",
                 "submodule", "update", "--init")
        self.assertEqual(self.git(target / "vendor/part", "show", "HEAD:story"), b"local history")

    def test_relative_submodule_url_uses_the_parent_default_remote(self):
        child = self.repo("remotes/child")
        (child / "story").write_text("submodule history")
        self.git(child, "add", "story")
        self.git(child, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "fixture")
        parent = self.repo("source/parent")
        default_remote = self.root / "remotes/parent"
        self.git(parent, "remote", "add", "origin", str(default_remote))
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "../child", "module")
        self.assertEqual(self.git(parent, "config", "--file", ".gitmodules", "submodule.module.url").strip(), b"../child")
        target = self.move(self.plan(parent))
        self.git(target, "submodule", "sync")
        self.assertEqual(self.git(target / "module", "remote", "get-url", "origin").strip(), os.fsencode(child))
        self.assertEqual(self.git(target / "module", "show", "HEAD:story"), b"submodule history")

    def test_submodule_url_override_uses_worktree_and_shadows_gitmodules(self):
        upstream = self.repo("sources/upstream")
        (upstream / "story").write_text("upstream history")
        self.git(upstream, "add", "story")
        self.git(upstream, "-c", "user.name=Test", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        oid = self.git(upstream, "rev-parse", "HEAD").decode().strip()
        parent = self.repo("sources/parent")
        self.git(parent, "remote", "add", "origin", "https://example.invalid/parent.git")
        (parent / ".gitmodules").write_text('[submodule "part"]\npath = vendor/part\nurl = https://example.invalid/part.git\n')
        self.git(parent, "add", ".gitmodules")
        self.git(parent, "update-index", "--add", "--cacheinfo", f"160000,{oid},vendor/part")
        self.git(parent, "config", "submodule.part.url", "../upstream")
        self.git(parent, "-c", "protocol.file.allow=always", "-c", "protocol.https.allow=never",
                 "submodule", "update", "--init")
        self.assertEqual(self.git(parent / "vendor/part", "show", "HEAD:story"), b"upstream history")
        self.assertIn("submodule.part.url", " ".join(self.plan(parent).errors))
        self.assertFalse(self.dst.exists())

        stable = self.repo("sources/stable")
        (stable / ".gitmodules").write_text('[submodule "part"]\npath = vendor/part\nurl = ../upstream\n')
        self.git(stable, "add", ".gitmodules")
        self.git(stable, "update-index", "--add", "--cacheinfo", f"160000,{oid},vendor/part")
        self.git(stable, "config", "submodule.part.url", str(upstream))
        target = self.move(self.plan(stable))
        self.git(target, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
        self.assertEqual(self.git(target / "vendor/part", "show", "HEAD:story"), b"upstream history")

    def test_cli_tilde_paths_and_python_resolution_errors(self):
        source = self.repo("src/repo")
        env = dict(self.env, HOME=str(self.root))
        for cmd in (
            ("plan", "--source", source, "--destination", self.dst, "--output", "~/plan.json"),
            ("execute", "--plan", "~/plan.json", "--execute"),
            ("verify", "--plan", "~/plan.json"),
        ):
            result = subprocess.run([sys.executable, "-B", SCRIPT, *cmd], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(migration.ProjectMigrationError):
            self.plan(self.root / "missing")
        dangling = self.root / "dangling"
        dangling.symlink_to(self.root / "absent")
        with self.assertRaises(migration.ProjectMigrationError):
            migration.build_migration_plan([self.dst / "repo"], dangling / "child")

    def test_fsck_counts_and_late_in_place_corruption_before_trust(self):
        source = self.repo("src/repo")
        (source / "file").write_text("history")
        self.git(source, "add", "file")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        calls = []
        git = migration._git

        def report(repo, *args, **options):
            if "fsck" in args:
                calls.append(repo)
            return git(repo, *args, **options)

        with patch.object(migration, "_git", side_effect=report):
            plan = self.plan(source)
            self.assertEqual(len(calls), 1)
            calls.clear()
            target = self.move(plan)
            self.assertEqual(len(calls), 2)
            calls.clear()
            self.assertEqual(migration.verify_migration_plan(plan)[0].status, "ok")
            self.assertEqual(len(calls), 1)
            calls.clear()
            config = self.root / "trust.toml"
            config.write_text("# original\n")
            write = migration._write_temp
            oid = self.git(target, "rev-parse", "HEAD:file").decode().strip()

            def corrupt_after_prepare(parent, prefix, content, mode=0o600):
                result = write(parent, prefix, content, mode)
                if ".before-" in prefix:
                    (target / ".git/objects" / oid[:2] / oid[2:]).unlink()
                return result

            with patch.object(migration, "_write_temp", side_effect=corrupt_after_prepare):
                with self.assertRaises(migration.ProjectMigrationError):
                    migration.update_codex_trust_paths(plan, config, execute=True, trust_level="trusted")
            self.assertEqual(len(calls), 1)
            self.assertEqual(config.read_text(), "# original\n")


if __name__ == "__main__":
    unittest.main()
