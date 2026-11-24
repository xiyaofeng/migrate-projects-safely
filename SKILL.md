---
name: migrate-projects-safely
description: Safely migrate local project directories, especially Git repos, into a preferred workspace by inventorying first, checking destination collisions, moving whole repo roots to preserve .git/history/untracked files, updating Codex trust paths, and verifying the final state. Use when the user asks to migrate existing projects, consolidate repos into a workspace, fix Codex project placement/trust paths, or repeat the prior "project migration" workflow.
---

# Migrate Projects Safely

## Operating Rule

Start with read-only inventory. Review the exact source and destination pairs and resolve every plan error before moving. Confirm the user has authorized those moves. Treat Codex trust edits as a separate action with its own authorized config file and paths. Skill activation grants neither action. Use existing authorization when it already covers the plan and action.

Inventory the repositories, dry-run the plan, execute, and verify. Then migrate any authorized trust entries and check Desktop registration when applicable. Work from outside the planned repositories. Identify other shells, editors, tasks, or open Desktop projects that use the old absolute paths before the move.

## 1. Inventory

Locate `scripts/project_migrator.py` relative to this SKILL.md. Set `migration_script` to its actual absolute path. Use a fresh private directory for each plan. The plan may contain sensitive local paths.

```bash
migration_script="/absolute/path/to/migrate-projects-safely/scripts/project_migrator.py"
migration_run="$(mktemp -d "${TMPDIR:-/tmp}/project-migration.XXXXXXXX")"
migration_plan="$migration_run/plan.json"

python3 "$migration_script" plan \
  --source "$HOME/Documents" \
  --destination "$HOME/Documents/Codex workspace" \
  --max-depth 4 \
  --output "$migration_plan"
```

The scanner inventories Git repositories. It reports skipped directories and scan errors, stops at the requested depth, and skips directory symlinks, hidden directories, common tool trees, and the active skill. Name a legitimate hidden repository or an intentional source alias explicitly to scan its real location. Known tool trees and the active skill remain excluded. The plan file is created with mode `0600` at an unused path. Review it before proceeding.

For a registered Codex Desktop project, capture its current source path and project ID using `list_projects`. When that tool is unavailable, record the existing project's source path and any additional sources in Desktop's **Edit project** dialog. If you cannot inspect the path, report that registration remains unverified.

## 2. Preview and Move

```bash
python3 "$migration_script" execute --plan "$migration_plan"
python3 "$migration_script" execute --plan "$migration_plan" --execute
```

The first command is a dry run. Run the second after reviewing the preview and confirming the move is authorized. Save the JSON results if you need a record of a batch. A failed move returns a nonzero exit code. A runtime failure reports earlier moves and blocks remaining moves in that run. After resolving the problem, review the same plan in dry-run mode. `already-moved` identifies a repository already verified at its recorded target. Inspect both paths before retrying if the output reports a collision or a rename that completed without verification.

Moves require an exclusive same-filesystem rename. Cross-filesystem paths are flagged in the plan and a later `EXDEV` failure leaves the source in place. Linked worktrees, standalone submodules and separate Git directories, and external Git object alternates require a Git-aware procedure. Moving a parent repository with ordinary initialized submodules is supported. The planner queries case sensitivity on macOS and conservatively treats case variants as collisions when the rules are unknown. Unicode-normalization equivalents are treated as collisions. The tool stops before moving projects listed in a plan with errors.

Object and reference storage must use ordinary in-tree files and directories. Partial clones and symlinks in those trees require a separate procedure. Git config includes declared by the repository must use real relative paths that stay inside the project, including nested includes. The tool permits `onbranch` and `hasconfig:remote.*.url` conditions with those paths. It rejects location-based conditions such as `gitdir` and `gitdir/i`. The checks use repository config independently of user and system config. Review any user-level rules keyed to the old path separately.

## 3. Verify

```bash
python3 "$migration_script" verify --plan "$migration_plan"
```

Each target must pass Git checks and match the recorded source's filesystem identity. The tool checks history with `git fsck --full`, including objects reachable through refs and reflogs, for the repository and stored submodules. The check can take time for large histories. The original path must be vacant or an exact symlink to the verified target. Identity is local to the filesystem and is intended for the same-volume migration. It cannot establish identity after a copy or restore. Regenerate legacy plans from intact sources. If a legacy plan's source has already been moved, verify the old and new locations manually using independent evidence before changing trust.

## 4. Optionally Update Codex Trust

Run after verification and with authorization for the intended trust changes. Preview first. An explicit destination setting takes precedence. When the destination has none, the old explicit setting is transferred. The old `trust_level` field is removed. Other project fields are preserved. A project without an explicit setting and the workspace root keep their existing state by default.

```bash
python3 "$migration_script" trust --plan "$migration_plan" --config "$HOME/.codex/config.toml"
python3 "$migration_script" trust --plan "$migration_plan" --config "$HOME/.codex/config.toml" --execute
```

When explicitly authorized, use `--trust-level trusted` or `--trust-level untrusted` to fill in unset project entries. To also set an unset workspace root, include `--include-workspace` and review its broader scope independently. Use the same options for preview and execution. Only use exact absolute paths in Codex project keys.

Inspect the `changes` array in the preview. Each entry gives the affected path, the action, and the before and after trust levels. A transfer names its source, and a removal has a null after value. An empty array indicates there are no settings to change. Execution reports the actual changes calculated from the current config.

The command verifies the complete migration again. It validates the candidate TOML before writing and atomically replaces an existing config after saving a private `config.toml.before-*` copy. Keep the copy to recover the original content. Avoid editing the config concurrently in another application. Review the resulting configuration using the installed Codex CLI, for example `codex doctor --summary` where available. CLI config loading and Desktop registration are separate checks.

## 5. Check Codex Desktop Registration

Match the original project ID and verify its source path using `list_projects` when available. Otherwise open the same existing entry and inspect its sources using **Edit project**. If needed and authorized, select the migrated folder, replace the old source, preserve any other sources, and verify the saved path. Report a stale or unverified registration when the tools or permissions do not allow inspection and correction.

## 6. Preserve Links in Existing Chats

Use the new absolute path for new links. Historical messages keep their literal old paths. If the user requests that historical links stay usable, first verify the migration and confirm the old path is vacant, including dangling symlinks. Then create a directory symlink from that old path to the verified target.

Check that the old root resolves to the new root and that a representative old file path resolves to the same file as the new path using `Path.resolve(strict=True)` and `os.path.samefile`. The alias depends on the target remaining mounted. An old link to a renamed or removed file needs a separate mapping.

## Python API

With the `scripts` directory on the import path, call the same functions directly.

```python
from pathlib import Path
from project_migrator import build_migration_plan, execute_migration_plan

plan = build_migration_plan(
    sources=[Path.home() / "Documents"],
    destination=Path.home() / "Documents" / "Codex workspace",
    max_depth=4,
)

results = execute_migration_plan(plan, execute=False)
```

- `build_migration_plan(sources, destination, max_depth=4)` returns a `MigrationPlan`.
- `execute_migration_plan(plan, execute=False)` and `verify_migration_plan(plan)` return per-project `OperationResult` entries. Inspect every status. Invalid or error-bearing plans raise `ProjectMigrationError`.
- `update_codex_trust_paths(plan, config_path, execute=False, trust_level=None, *, include_workspace=False)` returns a `TrustResult` with the standard operation fields and a tuple of `TrustChange` entries. Failures raise `ProjectMigrationError`.

## Dependencies and Regression Tests

Use Python 3.11 or newer and Git. The migration uses native exclusive rename on macOS and Linux filesystems that support it. TOML edits also require the pinned TOML Kit wheel in `requirements.txt`. See [README.md](README.md) for installation and the test command.
