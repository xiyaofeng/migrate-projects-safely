---
name: migrate-projects-safely
description: Inventory and safely migrate local Git projects using Python 3.11 and Git. Supports same-volume moves on macOS and Linux and verified cross-volume copies on macOS with a retained original for manual rollback and cleanup. Use for local project consolidation, Git workspace migration, and authorized Codex trust or Desktop source updates.
---

# Migrate Projects Safely

## Operating Rule

Start with read-only inventory. Review the exact source and destination pairs and resolve every plan error before moving. Confirm the user has authorized those moves. Treat Codex trust edits as a separate action with its own authorized config file and paths. Skill activation grants neither action. Use existing authorization when it already covers the plan and action.

Inventory the repositories, dry-run the plan, execute, and verify. Then migrate any authorized trust entries and check Desktop registration when applicable. Work from outside the planned repositories. Identify other shells, editors, tasks, or open Desktop projects that use the old absolute paths before the move.

## 1. Inventory

Locate this SKILL.md and set `migration_skill` to its directory. Use the interpreter with the locked dependency installed. Use a fresh private directory for each plan. The plan may contain sensitive local paths.

```bash
migration_skill="/absolute/path/to/migrate-projects-safely"
migration_python="$migration_skill/.venv/bin/python"
if [ ! -x "$migration_python" ]; then migration_python=python3; fi
"$migration_python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ required")'
migration_script="$migration_skill/scripts/project_migrator.py"
migration_run="$(mktemp -d "${TMPDIR:-/tmp}/project-migration.XXXXXXXX")"
migration_plan="$migration_run/plan.json"

"$migration_python" "$migration_script" plan \
  --source "$HOME/Documents" \
  --destination "$HOME/Documents/Codex workspace" \
  --max-depth 4 \
  --output "$migration_plan"
```

The scanner inventories Git repositories. It reports skipped directories and scan errors, stops at the requested depth, and skips directory symlinks, hidden directories, common tool trees, and the active skill. Name a legitimate hidden repository or an intentional source alias explicitly to scan its real location. Known tool trees and the active skill remain excluded. The plan file is created with mode `0600` at an unused path. Review it before proceeding.

For a registered Codex Desktop project, capture its current source path and project ID using `list_projects`. When that tool is unavailable, record the existing project's source path and any additional sources in Desktop's **Edit project** dialog. If you cannot inspect the path, report that registration remains unverified.

## 2. Preview and Move

```bash
"$migration_python" "$migration_script" execute --plan "$migration_plan"
"$migration_python" "$migration_script" execute --plan "$migration_plan" --execute
```

The first command is a dry run. Run the second after reviewing the preview and confirming the move is authorized. Save the JSON results if you need a record of a batch. A failed move returns a nonzero exit code. A runtime failure reports earlier moves and blocks remaining moves in that run. After resolving the problem, review the same plan in dry-run mode. `already-moved` identifies a repository already verified at its recorded target. Inspect both paths before retrying if the output reports a collision or a rename that completed without verification.

Same-volume moves use exclusive rename and keep the original repository identity. A stale same-volume plan fails if the rename would now cross volumes. Cross-volume moves on macOS require persistent volume UUIDs, a target that supports exclusive rename and the source's required attributes, and a private record directory on a volume other than the target. Before copying, the tool probes the required owners and groups on the target for each relevant entry type. The staged copy is checked for file contents, entry types, link targets, mode including executable bits, ownership, file flags, ACLs and extended attribute values. Unsupported special entries stop the operation. Git history and repository layout are checked before publication and on the actual destination. Copy-time free space remains subject to change.

At cutover, stop writers in both trees, including IDEs, Git maintenance and build tasks. The tool records intent before publishing the copy and before renaming the original on its own volume. The original becomes `<name>-<local rename date plus 30 days>-<operation ID>`. A restart on a later day updates the recorded intent if the original still needs to be renamed. After the rename, the actual backup path stays fixed. The report names the actual copy and record. The date is a naming convention, and you decide when to remove the retained original. The tool never schedules cleanup.

The default private record directory is `~/.local/state/migrate-projects-safely`. Supply `--state-dir PATH` with `plan` to choose another private location. For an external-to-internal migration, use a private directory on the source volume outside the repository, for example `--state-dir /Volumes/SourceVolume/private-migration-state`; unplugging that volume makes the record unavailable. The plan keeps that location for later commands. Use the same location for fresh inventories so already registered backups are recognized. `plan` reports the move method, the estimated space and available space when copying, and whether it retains the original. Repeat `--exclude PATH` to skip scan candidates. Exclusions do not hide the contents of a selected repository.

Cross-copy equivalence ignores only differences in `com.apple.provenance`. The pre-rename checks use strict digests. After either rename, a newly added root `com.apple.provenance` is accepted only when omitting it reproduces the recorded strict digest. In `retain`, once the original has been renamed, the same rule independently allows omitting a newly added `com.apple.macl` from the retained root while hashing every other attribute, including provenance. Omitting one attribute must reproduce the strict digest exactly, so two simultaneously added attributes, replacements, removals, and changes below the root fail. The extended attributes stay on disk.

The verified published target gets its own strict digest before retaining the source. A v2 record without that field uses the staging digest for the pre-retain check. Once the original has been renamed, recovery verifies the published target's identity and Git usability and preserves later work there. A v1 completed record remains verifiable. An incomplete v1 record requires manual inspection. An unavailable or replaced source volume prevents complete verification and trust changes even when the target itself is verified.

A stopped copy or cutover leaves the source, published target or identifiable staging material available. Re-run the same approved plan after addressing the reported issue. A partial stage that fails verification is preserved. Inspect it and plan again from the intact source when a safe retry of the original plan is unavailable. Remount at the planned path to continue. A changed UUID or unconfirmed anchor stops recovery. Keep the record even after manually cleaning up a backup.

In `retain`, a scan that detects a changing entry names the path and changed stat fields. Keep both repositories quiescent and re-run the same plan once the entry is stable. A stable digest mismatch calls for checking the retained original against the recorded baseline before resuming. The failure output identifies the failed check, phase, source, target, backup and record. Verification and trust updates require durable completion.

Linked worktrees, standalone submodules, external Git metadata, partial clones, and symbolic links inside object and reference storage need separate procedures. Independent nested repositories are blocked even when excluded from inventory. Initialized submodules registered in the parent with absorbed Git metadata and deinitialized submodule history are supported. Old-style embedded submodule Git directories require a separate migration.

Repository-local includes must stay inside the project. Location-specific includes are blocked. For supported Git hook and local remote paths, the tool projects the entire approved batch and checks that the paths still reach the same dependencies. Future symbolic links are resolved using the target volume's known naming rules. An absolute path into another repository's old location blocks the batch if that move would vacate the path. It checks a repository-configured submodule URL override from the parent worktree. A relative URL initialized from `.gitmodules` uses the parent's default remote. User-level Git rules, absolute paths in virtual environments, IDE settings and scheduled tasks may need separate updates. Inspect these before using the project in its new location.

## 3. Verify

```bash
"$migration_python" "$migration_script" verify --plan "$migration_plan"
```

Each target must pass Git checks and match the recorded repository identity. Cross-volume targets also require a complete durable record. When the retained original has been removed manually, verification reports that rollback is unavailable. The tool checks history with `git fsck --full`, including objects reachable through refs and reflogs, for the repository and stored submodules. The check can take time for large histories. The original path must be vacant or an exact symlink to the verified target. Earlier plans with an identity remain eligible for same-volume verification where the old identity and paths still match. Re-plan before executing a legacy plan when volume or spelling evidence is required. Earlier plans cannot prove a cross-volume copy. Regenerate plans that lack identity from intact sources. If a legacy plan's source has already been moved, verify the old and new locations manually using independent evidence before changing trust.

## 4. Optionally Update Codex Trust

Run after verification and with authorization for the intended trust changes. Preview first. An explicit destination setting, including a physically equivalent key, takes precedence. Conflicting equivalent keys stop the update. The preview may include an alias action to carry that same value to the physical destination spelling. When the destination has none, the old explicit setting is transferred. The old `trust_level` field is removed. Other project fields are preserved. A project without an explicit setting and the workspace root keep their existing state by default.

During planning, include known source symlink aliases used in Codex trust settings as additional `--source` arguments. The plan records their connection to the same repository. If a configured but unrecorded symlink chain still leads through the old source after the move, trust preview and execution stop. Review the original relationship and handle the trust entry explicitly. This also applies when an old-path compatibility link has made the unrecorded alias resolve to the new target.

```bash
"$migration_python" "$migration_script" trust --plan "$migration_plan" --config "$HOME/.codex/config.toml"
"$migration_python" "$migration_script" trust --plan "$migration_plan" --config "$HOME/.codex/config.toml" --execute
```

When explicitly authorized, use `--trust-level trusted` or `--trust-level untrusted` to fill in unset project entries. To also set an unset workspace root, include `--include-workspace` and review its broader scope independently. Use the same options for preview and execution. Only use exact absolute paths in Codex project keys.

Inspect the `changes` array in the preview. Each entry gives the affected path, the action, and the before and after trust levels. A transfer names its source, and a removal has a null after value. An empty array indicates there are no settings to change. Execution reports the actual changes calculated from the current config.

The command verifies the complete migration again. It validates the candidate TOML before writing and atomically replaces an existing config after saving a private `config.toml.before-*` copy. Keep the copy to recover the original content. Avoid editing the config concurrently in another application. Review the resulting configuration using the installed Codex CLI, for example `codex doctor --summary` where available. CLI config loading and Desktop registration are separate checks.

### Restore the retained original manually

Use the saved record to identify the original, the final target and the retained copy. Verify the completed migration first and inspect the target for new commits and local files. Keep the target and new work in place. Check that the original pathname is vacant, including dangling links, and that the retained directory is the recorded original on the expected volume. With the user's rollback authorization, rename that directory back to the original pathname using a same-volume no-overwrite rename and verify Git history and local files at that path. Keep the old record as evidence. Once restored, the old migration should fail verification because its original path is occupied. Coordinate any Desktop source or Codex trust change separately with the user.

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

- `build_migration_plan(sources, destination, max_depth=4, *, exclude=(), state_dir=None)` returns a `MigrationPlan`.
- `execute_migration_plan(plan, execute=False)` and `verify_migration_plan(plan)` return per-project `OperationResult` entries. Inspect every status. Invalid or error-bearing plans raise `ProjectMigrationError`.
- `update_codex_trust_paths(plan, config_path, execute=False, trust_level=None, *, include_workspace=False)` returns a `TrustResult` with the standard operation fields and a tuple of `TrustChange` entries. Failures raise `ProjectMigrationError`.

## Dependencies and Regression Tests

Use Python 3.11 or newer and Git. The migration uses native exclusive rename on macOS and Linux filesystems that support it. Cross-volume copying uses the macOS system copy tool and requires verified metadata and volume identities. Both trust preview and execution with nonempty changes require the pinned TOML Kit wheel in `requirements.txt`, installed in the same interpreter with the hash-locked installation command in [README.md](README.md). See that file for the test command.
