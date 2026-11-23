---
name: migrate-projects-safely
description: Safely migrate local project directories, especially Git repos, into a preferred workspace by inventorying first, checking destination collisions, moving whole repo roots to preserve .git/history/untracked files, updating Codex trust paths, and verifying the final state. Use when the user asks to migrate existing projects, consolidate repos into a workspace, fix Codex project placement/trust paths, or repeat the prior "project migration" workflow.
---

# Migrate Projects Safely

## Operating Rule

Start read-only. Do not move files, rewrite config, or delete anything until the current inventory and migration plan are visible. The proven sequence is:

1. Inventory likely project roots and Git repos.
2. Check destination names for collisions.
3. Move whole project directories, not selected contents.
4. Verify every migrated repo still has `.git` at the new root.
5. Update Codex trust paths only after the destination paths are known.
6. Verify Codex config parsing and check the Desktop project path when applicable.
7. Preserve historical file links when requested, then verify where they resolve.

## Standard Workflow

Use `scripts/project_migrator.py` for repeatable mechanics. Run these examples from the skill directory, and adjust the source and destination for your machine.

### 1. Inventory

```bash
python3 scripts/project_migrator.py plan \
  --source "$HOME/Documents" \
  --destination "$HOME/Documents/Codex workspace" \
  --max-depth 4 \
  --output /tmp/project-migration-plan.json
```

Review the JSON before executing. It includes discovered repos, skipped paths already inside the destination, and collision errors. For a project registered in Codex Desktop, capture its current path and project ID with `list_projects` so you can verify the same entry after migration.

### 2. Execute

Run only after reviewing the plan:

```bash
python3 scripts/project_migrator.py execute \
  --plan /tmp/project-migration-plan.json \
  --execute
```

Without `--execute`, the command is a dry run.

### 3. Update Codex Trust Paths

After migration, add the workspace and migrated repo paths to `~/.codex/config.toml`:

```bash
python3 scripts/project_migrator.py trust \
  --plan /tmp/project-migration-plan.json \
  --config "$HOME/.codex/config.toml" \
  --execute
```

This appends or replaces `[projects."..."]` entries with `trust_level = "trusted"` and keeps unrelated config intact.

### 4. Verify

```bash
python3 scripts/project_migrator.py verify \
  --plan /tmp/project-migration-plan.json
```

If available, also run:

```bash
/Applications/Codex.app/Contents/Resources/codex doctor --summary
```

Treat `config loaded` as evidence that config parsing succeeded. A `TERM=dumb` failure is terminal-mode related, not proof that migration failed.

### 5. Verify the Codex Desktop Project Path

After verification and any requested old-path link setup, check `list_projects` again. Match the original project ID and confirm that its reported path is the new absolute path. Desktop may resolve a symbolic link at the old location to the new repository and report the new path under the same ID. Check the actual result for each migration.

If the entry still reports the old path, use **Edit project** in the existing project's sidebar menu when available. Select the new source folder, make it primary if the project has multiple sources, and replace only the old source entry. Verify the project ID and path after saving. Report a stale registration if Desktop editing is unavailable. Trust configuration and Desktop project registration require separate verification.

### 6. Preserve Links in Existing Chats

Use the new absolute path in newly generated file links. Historical messages keep their literal old paths. If the user wants those links to keep opening, create a directory symbolic link from the old project path to the new absolute path after the migrated project has been verified. Confirm the old path is vacant, including checking for a dangling symbolic link. Stop on a collision to preserve whatever is there.

Verify that the old path resolves to the new repo root and that a representative old file path resolves to the same file as its new path, for example with Python's `Path.resolve(strict=True)` and `os.path.samefile`. Report the alias and its dependency on the destination remaining mounted. If an old link names a file that was also renamed or removed, the directory alias alone cannot restore that link.

## Standardized Code API

With the `scripts` directory on your Python import path, you can call the same functions directly:

```python
from pathlib import Path
from project_migrator import build_migration_plan, execute_migration_plan

plan = build_migration_plan(
    sources=[Path.home() / "Documents"],
    destination=Path("$HOME/Documents/Codex workspace"),
    max_depth=4,
)

result = execute_migration_plan(plan, execute=False)
```

Main types:

- `build_migration_plan(sources: Sequence[Path], destination: Path, max_depth: int = 4) -> MigrationPlan`
- `execute_migration_plan(plan: MigrationPlan, execute: bool = False) -> list[OperationResult]`
- `update_codex_trust_paths(plan: MigrationPlan, config_path: Path, execute: bool = False, trust_level: str = "trusted") -> OperationResult`
- `verify_migration_plan(plan: MigrationPlan) -> list[OperationResult]`

## Dependencies

- Python 3.10+.
- No third-party packages.
- Optional: Codex CLI or `/Applications/Codex.app/Contents/Resources/codex` for final config verification.

## Caveats

- Never copy partial repo contents when the goal is migration. Move the repo root so `.git`, branches, hooks, ignored files, and untracked work stay together.
- Before moving a repository whose `.git` is a file, inspect its Git directory and worktree registration. Linked worktrees and repositories with separate Git directories may need Git-specific migration steps.
- Stop on destination collisions. Do not merge directories automatically.
- Treat old memory paths as stale after migration; check the current workspace first.
- `~/.codex/config.toml` does not have a validated public key that forces Codex Desktop's default new-project location. Trust-path updates are useful, but do not claim they change every App-internal default.
- Use exact absolute paths in Codex trust entries. Tilde expansion inside TOML section names is not equivalent to `$HOME`.
- Keep dry-run output in a file so execution and verification use the same plan.
