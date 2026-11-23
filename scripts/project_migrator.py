#!/usr/bin/env python3
"""Inventory, move, trust, and verify local project migrations.

The module is intentionally dependency-free and defaults to dry-run behavior.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence


class ProjectMigrationError(RuntimeError):
    """Raised when a migration plan is unsafe or cannot be completed."""


@dataclass(frozen=True)
class ProjectRecord:
    source: str
    destination: str
    name: str
    kind: str


@dataclass(frozen=True)
class MigrationPlan:
    destination_root: str
    projects: list[ProjectRecord]
    skipped: list[str]
    errors: list[str]


@dataclass(frozen=True)
class OperationResult:
    action: str
    path: str
    status: str
    message: str


IGNORE_DIR_NAMES = {
    ".Trash",
    ".cache",
    ".codex",
    ".git",
    ".local",
    ".npm",
    ".pyenv",
    "Applications",
    "Library",
    "node_modules",
}


def _resolve(path: Path) -> Path:
    return path.expanduser().resolve()


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _depth_from(root: Path, path: Path) -> int:
    try:
        return len(path.relative_to(root).parts)
    except ValueError:
        return 999_999


def _find_git_roots(source: Path, destination: Path, max_depth: int) -> tuple[list[Path], list[str]]:
    repos: list[Path] = []
    skipped: list[str] = []
    source = _resolve(source)
    destination = _resolve(destination)

    if not source.exists():
        raise ProjectMigrationError(f"Source does not exist: {source}")
    if not source.is_dir():
        raise ProjectMigrationError(f"Source is not a directory: {source}")

    for current, dirnames, _filenames in os.walk(source):
        current_path = Path(current)
        if _is_relative_to(current_path, destination):
            skipped.append(str(current_path))
            dirnames[:] = []
            continue

        if _depth_from(source, current_path) > max_depth:
            dirnames[:] = []
            continue

        dirnames[:] = [name for name in dirnames if name not in IGNORE_DIR_NAMES]

        if (current_path / ".git").exists():
            repos.append(current_path)
            dirnames[:] = []

    return sorted(set(repos)), skipped


def build_migration_plan(
    sources: Sequence[Path],
    destination: Path,
    max_depth: int = 4,
) -> MigrationPlan:
    """Build a dry-run-safe migration plan for Git repo roots.

    Args:
        sources: Directories to scan for Git repositories.
        destination: Workspace directory that should contain the projects.
        max_depth: Maximum directory depth to scan under each source.

    Returns:
        MigrationPlan with projects, skipped paths, and safety errors.

    Raises:
        ProjectMigrationError: If arguments are invalid.
    """

    if max_depth < 0:
        raise ProjectMigrationError("max_depth must be non-negative")

    destination_root = _resolve(destination)
    all_repos: list[Path] = []
    skipped: list[str] = []
    errors: list[str] = []

    for source in sources:
        repos, source_skipped = _find_git_roots(source, destination_root, max_depth)
        all_repos.extend(repos)
        skipped.extend(source_skipped)

    unique_repos = sorted(set(all_repos))
    seen_destinations: dict[str, str] = {}
    projects: list[ProjectRecord] = []

    for repo in unique_repos:
        target = destination_root / repo.name
        target_key = str(target)
        if target_key in seen_destinations:
            errors.append(
                f"Multiple sources map to {target}: {seen_destinations[target_key]} and {repo}"
            )
            continue
        seen_destinations[target_key] = str(repo)

        if target.exists() and _resolve(target) != _resolve(repo):
            errors.append(f"Destination collision: {target} already exists for source {repo}")
            continue

        projects.append(
            ProjectRecord(
                source=str(repo),
                destination=str(target),
                name=repo.name,
                kind="git",
            )
        )

    return MigrationPlan(
        destination_root=str(destination_root),
        projects=projects,
        skipped=sorted(set(skipped)),
        errors=errors,
    )


def execute_migration_plan(plan: MigrationPlan, execute: bool = False) -> list[OperationResult]:
    """Move planned project roots into the destination workspace."""

    if plan.errors:
        raise ProjectMigrationError("Plan contains errors; fix collisions before executing")

    destination_root = Path(plan.destination_root)
    results: list[OperationResult] = []

    if execute:
        destination_root.mkdir(parents=True, exist_ok=True)

    for project in plan.projects:
        source = Path(project.source)
        destination = Path(project.destination)

        if not source.exists():
            results.append(
                OperationResult("move", str(source), "missing", "Source no longer exists")
            )
            continue
        if destination.exists() and _resolve(destination) != _resolve(source):
            results.append(
                OperationResult("move", str(destination), "collision", "Destination exists")
            )
            continue
        if _resolve(source) == _resolve(destination):
            results.append(
                OperationResult("move", str(source), "skipped", "Already at destination")
            )
            continue

        if execute:
            shutil.move(str(source), str(destination))
            status = "moved"
        else:
            status = "dry-run"
        results.append(
            OperationResult("move", str(destination), status, f"{source} -> {destination}")
        )

    return results


def _plan_from_json(path: Path) -> MigrationPlan:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        projects = [ProjectRecord(**item) for item in raw.get("projects", [])]
        return MigrationPlan(
            destination_root=raw["destination_root"],
            projects=projects,
            skipped=list(raw.get("skipped", [])),
            errors=list(raw.get("errors", [])),
        )
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ProjectMigrationError(f"Cannot read migration plan {path}: {exc}") from exc


def _write_plan_json(plan: MigrationPlan, output: Path | None) -> None:
    text = json.dumps(asdict(plan), ensure_ascii=False, indent=2) + "\n"
    if output:
        output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


def _toml_project_header(path: str) -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'[projects."{escaped}"]'


def update_codex_trust_paths(
    plan: MigrationPlan,
    config_path: Path,
    execute: bool = False,
    trust_level: str = "trusted",
) -> OperationResult:
    """Add or replace Codex project trust entries for destination paths."""

    config_path = config_path.expanduser()
    desired_paths = [plan.destination_root] + [project.destination for project in plan.projects]
    desired_paths = sorted(set(desired_paths))

    try:
        text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    except OSError as exc:
        raise ProjectMigrationError(f"Cannot read Codex config {config_path}: {exc}") from exc

    old_to_new = {project.source: project.destination for project in plan.projects}
    for old, new in old_to_new.items():
        old_header = re.escape(_toml_project_header(old))
        text = re.sub(old_header, _toml_project_header(new), text)

    additions: list[str] = []
    for path in desired_paths:
        if _toml_project_header(path) not in text:
            additions.append(f'{_toml_project_header(path)}\ntrust_level = "{trust_level}"\n')

    if additions:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n" + "\n".join(additions)

    if execute:
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise ProjectMigrationError(f"Cannot write Codex config {config_path}: {exc}") from exc

    status = "updated" if execute else "dry-run"
    return OperationResult(
        "trust",
        str(config_path),
        status,
        f"{len(desired_paths)} trust paths ensured; {len(additions)} new entries",
    )


def verify_migration_plan(plan: MigrationPlan) -> list[OperationResult]:
    """Verify destination project roots and .git directories after migration."""

    results: list[OperationResult] = []
    for project in plan.projects:
        destination = Path(project.destination)
        git_path = destination / ".git"
        if destination.exists() and git_path.exists():
            status = "ok"
            message = ".git present at destination"
        elif not destination.exists():
            status = "missing"
            message = "Destination does not exist"
        else:
            status = "bad"
            message = ".git missing at destination"
        results.append(OperationResult("verify", str(destination), status, message))
    return results


def _print_results(results: Sequence[OperationResult]) -> None:
    print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    plan_parser = sub.add_parser("plan", help="Inventory repos and write a migration plan")
    plan_parser.add_argument("--source", action="append", required=True, help="Source root to scan")
    plan_parser.add_argument("--destination", required=True, help="Destination workspace root")
    plan_parser.add_argument("--max-depth", type=int, default=4)
    plan_parser.add_argument("--output", help="Write JSON plan to this path")

    execute_parser = sub.add_parser("execute", help="Execute or dry-run a saved plan")
    execute_parser.add_argument("--plan", required=True, help="JSON plan path")
    execute_parser.add_argument("--execute", action="store_true", help="Actually move directories")

    trust_parser = sub.add_parser("trust", help="Update Codex trust paths from a saved plan")
    trust_parser.add_argument("--plan", required=True, help="JSON plan path")
    trust_parser.add_argument("--config", default="~/.codex/config.toml")
    trust_parser.add_argument("--trust-level", default="trusted")
    trust_parser.add_argument("--execute", action="store_true", help="Actually write config")

    verify_parser = sub.add_parser("verify", help="Verify migrated destinations")
    verify_parser.add_argument("--plan", required=True, help="JSON plan path")

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:])
    try:
        if args.command == "plan":
            plan = build_migration_plan(
                sources=[Path(item) for item in args.source],
                destination=Path(args.destination),
                max_depth=args.max_depth,
            )
            _write_plan_json(plan, Path(args.output) if args.output else None)
            return 2 if plan.errors else 0

        if args.command == "execute":
            plan = _plan_from_json(Path(args.plan))
            _print_results(execute_migration_plan(plan, execute=args.execute))
            return 0

        if args.command == "trust":
            plan = _plan_from_json(Path(args.plan))
            result = update_codex_trust_paths(
                plan,
                config_path=Path(args.config),
                execute=args.execute,
                trust_level=args.trust_level,
            )
            _print_results([result])
            return 0

        if args.command == "verify":
            plan = _plan_from_json(Path(args.plan))
            results = verify_migration_plan(plan)
            _print_results(results)
            return 1 if any(result.status != "ok" for result in results) else 0

        raise ProjectMigrationError(f"Unknown command: {args.command}")
    except ProjectMigrationError as exc:
        print(f"project_migrator: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
