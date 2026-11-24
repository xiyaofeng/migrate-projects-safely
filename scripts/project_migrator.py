#!/usr/bin/env python3
"""Inventory, move, verify, and migrate Codex trust for local Git projects."""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import json
import math
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence


class ProjectMigrationError(RuntimeError):
    """Raised when a migration plan is unsafe or cannot be completed."""


@dataclass(frozen=True)
class ProjectRecord:
    source: str
    destination: str
    name: str
    kind: str
    identity: tuple[int, ...] = ()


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


@dataclass(frozen=True)
class TrustChange:
    action: str
    path: str
    before: str | None
    after: str | None
    source: str | None = None


@dataclass(frozen=True)
class TrustResult(OperationResult):
    changes: tuple[TrustChange, ...] = ()


TRUST_LEVELS = ("trusted", "untrusted")
SKILL_ROOT = Path(__file__).resolve().parents[1]
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _existing_ancestor(path: Path) -> Path:
    while not os.path.lexists(path):
        path = path.parent
    return path


def _occupied(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _contains(parent: Path, child: Path) -> bool:
    """Also recognize ancestor aliases on case-insensitive filesystems."""
    if child.is_relative_to(parent):
        return True
    if not parent.exists():
        return False
    return any(item.exists() and item.samefile(parent) for item in (child, *child.parents))


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _case_sensitive(directory: Path) -> bool:
    if sys.platform != "darwin":
        return False  # Use conservative comparison where the volume's rules are unknown.
    try:
        return os.pathconf(directory, 11) == 1  # Darwin _PC_CASE_SENSITIVE
    except OSError:
        return False


def _git(repo: Path, *args: str, absent_ok: bool = False) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False,
    )
    if result.returncode == 1 and absent_ok:
        return b""
    if result.returncode:
        detail = os.fsdecode(result.stderr or result.stdout).strip()
        raise ProjectMigrationError(f"Git could not inspect {repo}: {detail}")
    return result.stdout


def _git_path(output: bytes) -> Path:
    return Path(os.fsdecode(output.removesuffix(b"\n")))


def _check_git_reference(base: Path, reference: Path, root: Path) -> Path:
    if reference.is_absolute():
        raise ProjectMigrationError(f"Absolute Git path is unsupported: {base} -> {reference}")
    current = base
    for part in reference.parts:
        current = current.parent if part == ".." else current / part
        if not current.is_relative_to(root) or current.is_symlink():
            raise ProjectMigrationError(f"Git path leaves the relocation root: {base} -> {reference}")
    return current


def _check_git_configs(repo: Path, git_dir: Path, root: Path) -> None:
    pending = [git_dir / "config", git_dir / "config.worktree"]
    checked = set()
    while pending:
        config = pending.pop()
        if config in checked or not _occupied(config):
            continue
        checked.add(config)
        if not stat.S_ISREG(config.lstat().st_mode):
            raise ProjectMigrationError(f"Git config must be a regular file: {config}")
        entries = _git(repo, "config", "--file", str(config), "--no-includes", "--null", "--list")
        for entry in entries.split(b"\0"):
            key, _, value = entry.partition(b"\n")
            if key == b"extensions.partialclone" or (
                key.startswith(b"remote.") and key.endswith(b".promisor")
                and value.strip().lower() not in {b"false", b"no", b"off", b"0"}
            ):
                raise ProjectMigrationError(f"Git partial clone is unsupported: {config}")
            if key.startswith(b"includeif.") and key.endswith(b".path"):
                condition = key[len(b"includeif."):-len(b".path")]
                if not condition.startswith((b"onbranch:", b"hasconfig:remote.*.url:")):
                    raise ProjectMigrationError(f"Path-dependent or unknown Git include condition: {config}")
            elif key != b"include.path":
                continue
            if not value or value.startswith((b"~", b"%(prefix)/", b":(optional)")):
                raise ProjectMigrationError(f"Git include must be relative to its config file: {config}")
            pending.append(_check_git_reference(config.parent, Path(os.fsdecode(value)), root))


def _check_git_storage(git_dir: Path) -> None:
    if _occupied(git_dir / "commondir"):
        raise ProjectMigrationError(f"Externally managed Git repository: {git_dir}")
    for name in ("HEAD", "index", "packed-refs", "shallow"):
        path = git_dir / name
        if _occupied(path) and not stat.S_ISREG(path.lstat().st_mode):
            raise ProjectMigrationError(f"Git metadata must be a regular file: {path}")
    if _occupied(git_dir / "objects/info/alternates"):
        raise ProjectMigrationError(f"Git object alternates are unsupported: {git_dir}")

    for name in ("objects", "refs", "logs", "reftable"):
        tree = git_dir / name
        if not _occupied(tree):
            continue
        if not stat.S_ISDIR(tree.lstat().st_mode):
            raise ProjectMigrationError(f"Git metadata must be a real directory: {tree}")
        for current, dirs, files in os.walk(tree, onerror=_raise_walk_error):
            directory = Path(current)
            for entries, expected in ((dirs, stat.S_ISDIR), (files, stat.S_ISREG)):
                for entry in entries:
                    path = directory / entry
                    if not expected(path.lstat().st_mode):
                        raise ProjectMigrationError(f"Unsupported Git object or reference entry: {path}")
                    if directory == git_dir / "objects/pack" and entry.endswith(".promisor"):
                        raise ProjectMigrationError(f"Git promisor pack is unsupported: {path}")


def _check_git_history(repo: Path, git_dir: Path, root: Path, *git_options: str) -> None:
    worktree = _git(repo, *git_options, "config", "--null", "--get", "core.worktree", absent_ok=True)
    if worktree:
        _check_git_reference(git_dir, Path(os.fsdecode(worktree[:-1])), root)
    registrations = _git(repo, *git_options, "worktree", "list", "--porcelain", "-z")
    if sum(field.startswith(b"worktree ") for field in registrations.split(b"\0")) != 1:
        raise ProjectMigrationError(f"Repository has linked worktrees: {git_dir}")
    _git(repo, *git_options, "-c", f"fsck.skipList={os.devnull}", "fsck", "--full", "--no-dangling")


def _check_git_layout(repo: Path, relocation_root: Path) -> Path:
    marker = repo / ".git"
    git_dir = marker
    if marker.is_symlink() or not (marker.is_file() or marker.is_dir()):
        raise ProjectMigrationError(f"Unsupported .git entry: {repo}")
    if marker.is_file():
        pointer = marker.read_bytes().removesuffix(b"\n").removesuffix(b"\r")
        if not pointer.startswith(b"gitdir: "):
            raise ProjectMigrationError(f"Invalid .git pointer: {repo}")
        git_dir = _check_git_reference(repo, Path(os.fsdecode(pointer[8:])), relocation_root)

    _check_git_storage(git_dir)
    _check_git_configs(repo, git_dir, relocation_root)

    top = _git_path(_git(repo, "rev-parse", "--show-toplevel"))
    actual = _git_path(_git(repo, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
    common = _git_path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)
    if not top.samefile(repo) or not git_dir.samefile(actual) or actual != common:
        raise ProjectMigrationError(f"Externally managed Git repository: {repo}")
    _check_git_history(repo, git_dir, relocation_root)
    _git(repo, "ls-files", "--stage", "-z")
    return actual


def _raise_walk_error(error: OSError) -> None:
    raise error


def _check_stored_submodules(root: Path, inspected: set[Path]) -> None:
    pending = [git_dir / "modules" for git_dir in inspected]
    while pending:
        modules = pending.pop()
        if not _occupied(modules):
            continue
        if not stat.S_ISDIR(modules.lstat().st_mode):
            raise ProjectMigrationError(f"Git modules path must be a real directory: {modules}")
        for current, dirs, files in os.walk(modules, onerror=_raise_walk_error):
            git_dir = Path(current)
            if {"HEAD", "config"}.intersection(files) or {"objects", "refs"}.issubset(dirs):
                dirs.clear()
                if git_dir in inspected:
                    continue
                inspected.add(git_dir)
                pending.append(git_dir / "modules")
                _check_git_storage(git_dir)
                _check_git_configs(root, git_dir, root)
                _check_git_history(root, git_dir, root, f"--git-dir={git_dir}", f"--work-tree={root}")
            elif any((git_dir / name).is_symlink() for name in (*dirs, *files)):
                raise ProjectMigrationError(f"Symlinked Git modules entry: {git_dir}")


def _repo_identity(repo: Path) -> tuple[int, ...]:
    if repo.is_symlink() or not repo.is_dir() or not (repo / ".git").is_dir():
        raise ProjectMigrationError(f"Expected a standalone Git worktree with a .git directory: {repo}")
    inspected = set()
    for current, dirs, files in os.walk(repo, onerror=_raise_walk_error):
        if ".git" in dirs or ".git" in files:
            inspected.add(_check_git_layout(Path(current), repo))
        if ".git" in dirs:
            dirs.remove(".git")
    _check_stored_submodules(repo, inspected)

    identity = []
    for path in (repo, repo / ".git", repo / ".git/objects"):
        info = path.lstat()
        birth = getattr(info, "st_birthtime_ns", 0) or int(getattr(info, "st_birthtime", 0) * 1e9)
        identity.extend((info.st_dev, info.st_ino, birth))
    return tuple(identity)


def _inventory(source: Path, destination: Path, max_depth: int,
               skipped: list[str], errors: list[str]) -> list[Path]:
    if not source.is_dir():
        raise ProjectMigrationError(f"Source is not a directory: {source}")
    repos = []
    home = Path.home().resolve()
    tools = tuple(home / path for path in (
        ".agents/skills", ".cargo/checkout", ".cargo/git", ".cargo/registry",
        ".cache", ".codex", ".npm", ".nvm", ".pyenv",
    ))

    def onerror(error: OSError) -> None:
        errors.append(f"Cannot scan {error.filename}: {error.strerror}")

    for current, dirs, files in os.walk(source, onerror=onerror):
        path = Path(current)
        if _contains(destination, path) or _contains(SKILL_ROOT, path):
            skipped.append(f"{path}: destination or active skill")
            dirs.clear()
            continue
        if any(_contains(tool, path) for tool in tools):
            skipped.append(f"{path}: tool tree")
            dirs.clear()
            continue
        if ".git" in dirs or ".git" in files:
            repos.append(path)
            dirs.clear()
            continue
        depth = len(path.relative_to(source).parts)
        for name in sorted(dirs):
            child = path / name
            if child.is_symlink():
                reason = "directory symlink"
            elif name.startswith(".") or name == "node_modules" or (
                path == home and name in {"Applications", "Library"}
            ):
                reason = "hidden directory or tool tree"
            elif depth >= max_depth:
                reason = "depth limit"
            else:
                continue
            skipped.append(f"{child}: {reason}")
            dirs.remove(name)
    return repos


def _validate_plan(plan: MigrationPlan, *, allow_errors: bool = False) -> None:
    if plan.errors and not allow_errors:
        raise ProjectMigrationError("Plan contains errors: " + "; ".join(plan.errors))
    root = _absolute_path(plan.destination_root)
    case_sensitive = _case_sensitive(_existing_ancestor(root))
    names: dict[str, Path] = {}
    sources: list[Path] = []
    for project in plan.projects:
        source = _absolute_path(project.source)
        target = _absolute_path(project.destination)
        if (
            project.kind != "git" or not source.name or source.name != project.name
            or target != root / project.name
        ):
            raise ProjectMigrationError(f"Inconsistent project paths: {source} -> {target}")
        key = unicodedata.normalize("NFD", project.name) if case_sensitive else _name_key(project.name)
        if key in names:
            raise ProjectMigrationError(f"Destination name collision: {names[key]} and {source}")
        names[key] = source
        sources.append(source)
    for index, source in enumerate(sources):
        # A completed move may have an old-path symlink pointing at its destination.
        # Such an alias cannot serve as a source; _state checks its exact target.
        if source.is_relative_to(root) or (not source.is_symlink() and _contains(root, source)):
            raise ProjectMigrationError(f"Source is already under the destination: {source}")
        if _contains(source, root) or _contains(source, SKILL_ROOT):
            raise ProjectMigrationError(f"Source contains the destination or active skill: {source}")
        if any(_contains(other, source) or _contains(source, other) for other in sources[:index]):
            raise ProjectMigrationError(f"Overlapping migration sources: {source}")


def _absolute_path(value: str) -> Path:
    if not isinstance(value, str) or "\0" in value:
        raise ProjectMigrationError("Plan paths must be absolute path strings")
    path = Path(value)
    if not path.is_absolute() or str(path) != value or ".." in path.parts or path.anchor != "/":
        raise ProjectMigrationError(f"Plan path must be absolute and normalized: {value!r}")
    return path


def build_migration_plan(sources: Sequence[Path], destination: Path, max_depth: int = 4) -> MigrationPlan:
    """Inventory Git roots and record the physical identities needed for verification."""
    if max_depth < 0:
        raise ProjectMigrationError("max_depth must be non-negative")
    requested_root = destination.expanduser()
    _existing_ancestor(requested_root.absolute()).resolve(strict=True)
    root = requested_root.resolve()
    ancestor = _existing_ancestor(root)
    if not ancestor.is_dir():
        raise ProjectMigrationError(f"Destination has a non-directory ancestor: {ancestor}")

    skipped: list[str] = []
    errors: list[str] = []
    repos = set()
    for source in sources:
        repos.update(_inventory(source.expanduser().resolve(strict=True), root, max_depth, skipped, errors))

    projects = []
    for repo in sorted(repos):
        target = root / repo.name
        try:
            identity = _repo_identity(repo)
            projects.append(ProjectRecord(str(repo), str(target), repo.name, "git", identity))
            if _occupied(target):
                errors.append(f"Destination collision: {target}")
            if identity[0] != ancestor.stat().st_dev or identity[0] != repo.parent.stat().st_dev:
                errors.append(f"Cross-filesystem move is unsupported: {repo} -> {target}")
        except (ProjectMigrationError, OSError) as exc:
            errors.append(str(exc))

    plan = MigrationPlan(str(root), projects, sorted(set(skipped)), errors)
    try:
        _validate_plan(plan, allow_errors=True)
    except ProjectMigrationError as exc:
        errors.append(str(exc))
    return plan


def _require_identity(project: ProjectRecord) -> None:
    if not project.identity:
        raise ProjectMigrationError("Legacy plan has no repository identity. Create a new plan from the sources.")
    if len(project.identity) != 9 or any(type(value) is not int or value < 0 for value in project.identity):
        raise ProjectMigrationError(f"Invalid repository identity: {project.source}")


def _check_location(repo: Path, project: ProjectRecord) -> None:
    if repo.resolve(strict=True) != repo:
        raise ProjectMigrationError(f"Repository path is redirected: {repo}")
    if _repo_identity(repo) != tuple(project.identity):
        raise ProjectMigrationError(f"Repository identity differs from the plan: {repo}")


def _state(project: ProjectRecord, *, moving: bool) -> OperationResult:
    source, target = Path(project.source), Path(project.destination)
    action = "move" if moving else "verify"

    def result(status: str, message: str) -> OperationResult:
        return OperationResult(action, str(target), status, message)

    try:
        _require_identity(project)
        if _occupied(target):
            if _occupied(source) and not (source.is_symlink() and source.resolve(strict=True) == target):
                return result("collision", f"Source and destination both exist: {source} -> {target}")
            _check_location(target, project)
            return result("already-moved" if moving else "ok", f"Verified Git repository identity from {source}")
        if not moving or not _occupied(source):
            return result("missing", f"Destination or source is missing: {source} -> {target}")
        _check_location(source, project)
        if _contains(source, Path.cwd()):
            return result("unsafe", f"Run outside the source working directory: {source}")
        ancestor = _existing_ancestor(target.parent)
        if not ancestor.is_dir() or ancestor.resolve(strict=True) != ancestor:
            return result("unsafe", f"Unsafe destination ancestor: {ancestor}")
        if project.identity[0] != ancestor.stat().st_dev or project.identity[0] != source.parent.stat().st_dev:
            return result("unsupported", f"Cross-filesystem move is unsupported: {source} -> {target}")
        return result("dry-run", f"{source} -> {target}")
    except (OSError, RuntimeError) as exc:
        return result("bad", str(exc))


@contextmanager
def _open_directory(path: Path):
    fd = os.open(path, DIR_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _rename_exclusive(source: Path, target: Path, identity: tuple[int, ...]) -> None:
    """Rename using pinned parent directories and a kernel no-overwrite check."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = getattr(libc, "renameatx_np", None), 4  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename, flag = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, "Exclusive directory rename is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with _open_directory(source.parent) as source_fd, _open_directory(target.parent) as target_fd:
        info = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != identity[:2]:
            raise ProjectMigrationError(f"Source changed before rename: {source}")
        if rename(source_fd, os.fsencode(source.name), target_fd, os.fsencode(target.name), flag):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target))


def execute_migration_plan(plan: MigrationPlan, execute: bool = False) -> list[OperationResult]:
    """Preflight the batch and report each move, including previously completed items."""
    _validate_plan(plan)
    states = [_state(project, moving=True) for project in plan.projects]
    blocked = any(state.status not in {"dry-run", "already-moved"} for state in states)
    results = []
    for project, state in zip(plan.projects, states):
        if state.status != "dry-run":
            results.append(state)
            continue
        if blocked:
            results.append(OperationResult("move", state.path, "blocked", "Another planned move failed"))
            continue
        if not execute:
            results.append(state)
            continue

        source, target = Path(project.source), Path(project.destination)
        try:
            root = target.parent
            if root.resolve() != root:
                raise ProjectMigrationError(f"Destination workspace was redirected: {root}")
            root.mkdir(parents=True, exist_ok=True)
            current = _state(project, moving=True)
            if current.status == "dry-run":
                _rename_exclusive(source, target, project.identity)
                verified = _state(project, moving=False)
                if verified.status != "ok":
                    raise ProjectMigrationError(f"Rename completed, but verification failed: {verified.message}")
                current = OperationResult("move", str(target), "moved", state.message)
        except OSError as exc:
            status = {errno.EEXIST: "collision", errno.EXDEV: "unsupported"}.get(exc.errno, "failed")
            current = OperationResult("move", str(target), status, f"{source} -> {target}: {exc}")
        except RuntimeError as exc:
            current = OperationResult("move", str(target), "failed", str(exc))
        blocked = current.status not in {"moved", "already-moved"}
        results.append(current)
    return results


def verify_migration_plan(plan: MigrationPlan) -> list[OperationResult]:
    """Verify Git usability, repository identity, and source vacancy or a valid old-path alias."""
    _validate_plan(plan)
    return [_state(project, moving=False) for project in plan.projects]


def _plan_from_json(path: Path) -> MigrationPlan:
    try:
        with _open_regular(path) as file:
            raw = json.loads(file.read().decode("utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("expected a JSON object")
        projects = raw.get("projects")
        if not isinstance(projects, list) or not all(isinstance(item, dict) for item in projects):
            raise TypeError("projects must be an array of objects")
        records = []
        for fields in projects:
            identity = fields.get("identity", [])
            if not isinstance(identity, list) or any(type(value) is not int for value in identity):
                raise TypeError("identity must be an array of integers")
            records.append(ProjectRecord(**{**fields, "identity": tuple(identity)}))
        skipped, errors = raw.get("skipped", []), raw.get("errors", [])
        if not all(isinstance(items, list) and all(isinstance(item, str) for item in items)
                   for items in (skipped, errors)):
            raise TypeError("skipped and errors must be arrays of strings")
        return MigrationPlan(raw["destination_root"], records, skipped, errors)
    except (OSError, UnicodeError, KeyError, TypeError, ValueError) as exc:
        raise ProjectMigrationError(f"Cannot read migration plan {path}: {exc}") from exc


def _write_temp(parent: Path, prefix: str, content: bytes, mode: int = 0o600) -> Path:
    fd, name = tempfile.mkstemp(dir=parent, prefix=prefix)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _write_plan_json(plan: MigrationPlan, output: Path | None) -> None:
    content = json.dumps(asdict(plan), ensure_ascii=False, indent=2) + "\n"
    if output is None:
        print(content, end="")
        return
    temp = _write_temp(output.parent, ".migration-plan-", content.encode("utf-8"))
    try:
        os.link(temp, output)  # Atomic create; even a dangling symlink counts as occupied.
    finally:
        temp.unlink()


def _trust_changes(parsed: dict, plan: MigrationPlan, trust_level: str | None,
                   include_workspace: bool) -> tuple[TrustChange, ...]:
    projects = parsed.get("projects", {})
    if not isinstance(projects, dict):
        raise ProjectMigrationError("Expected a Codex projects table")

    def explicit(path: str) -> str | None:
        entry = projects.get(path, {})
        if not isinstance(entry, dict):
            raise ProjectMigrationError(f"Expected a Codex project table for {path}")
        value = entry.get("trust_level")
        if value is not None and value not in TRUST_LEVELS:
            raise ProjectMigrationError(f"Invalid existing trust level for {path}")
        return value

    changes = []
    for project in plan.projects:
        old = explicit(project.source)
        new = explicit(project.destination)
        desired = new or old or trust_level
        if new is None and desired is not None:
            action = "transfer" if old is not None else "add"
            changes.append(TrustChange(action, project.destination, None, desired,
                                       project.source if action == "transfer" else None))
        if old is not None:
            changes.append(TrustChange("remove", project.source, old, None))
    if include_workspace and explicit(plan.destination_root) is None:
        changes.append(TrustChange("add", plan.destination_root, None, trust_level))
    return tuple(changes)


def _same_toml(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_toml(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_toml(a, b) for a, b in zip(left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


def _prepare_config(content: bytes, plan: MigrationPlan, trust_level: str | None,
                    include_workspace: bool) -> tuple[bytes, tuple[TrustChange, ...]]:
    original = content.decode("utf-8")
    expected = tomllib.loads(original)
    changes = _trust_changes(expected, plan, trust_level, include_workspace)
    if not changes:
        return content, changes

    try:
        import tomlkit
        from tomlkit.exceptions import TOMLKitError
        from tomlkit.items import InlineTable
    except ImportError as exc:
        raise ProjectMigrationError("Install requirements.txt to edit Codex trust configuration") from exc

    expected_projects = expected.setdefault("projects", {})
    try:
        document = tomlkit.parse(original)
        if "projects" not in document:
            document["projects"] = tomlkit.table()
        projects = document["projects"]
        for change in changes:
            path, level = change.path, change.after
            if level is None:
                del projects[path]["trust_level"]
                del expected_projects[path]["trust_level"]
                continue
            if path not in projects:
                projects[path] = tomlkit.inline_table() if isinstance(projects, InlineTable) else tomlkit.table()
            projects[path]["trust_level"] = level
            expected_projects.setdefault(path, {})["trust_level"] = level
        candidate = document.as_string()
    except TOMLKitError as exc:
        raise ProjectMigrationError(f"Cannot edit Codex trust tables: {exc}") from exc
    actual = tomllib.loads(candidate)
    for change in changes:
        # With dotted assignments the old table disappears when its final key is removed.
        if change.after is None and not expected_projects[change.path] and change.path not in actual.get("projects", {}):
            del expected_projects[change.path]
    if not _same_toml(actual, expected):
        raise ProjectMigrationError("TOML edit would change unrelated configuration")
    return candidate.encode("utf-8"), changes


@contextmanager
def _open_regular(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ProjectMigrationError(f"Expected a regular file: {path}")
        yield file


def _config_identity(info: os.stat_result | None) -> tuple[int, ...] | None:
    if info is None:
        return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_config(path: Path) -> tuple[bytes, os.stat_result | None]:
    try:
        with _open_regular(path) as config:
            info = os.fstat(config.fileno())
            original = config.read()
            if _config_identity(os.fstat(config.fileno())) != _config_identity(info):
                raise ProjectMigrationError(f"Codex config changed while reading: {path}")
            return original, info
    except FileNotFoundError:
        return b"", None


def _verify_for_trust(plan: MigrationPlan) -> None:
    failures = [result for result in verify_migration_plan(plan) if result.status != "ok"]
    if failures:
        raise ProjectMigrationError("Cannot update trust: " + "; ".join(result.message for result in failures))


def _replace_config(path: Path, original: bytes, info: os.stat_result | None,
                    candidate: bytes, directory_fd: int, plan: MigrationPlan) -> Path | None:
    mode = stat.S_IMODE(info.st_mode) & 0o777 if info else 0o600
    temp = _write_temp(path.parent, f".{path.name}.pending-", candidate, mode)
    backup = None
    try:
        if info:
            backup = _write_temp(path.parent, f"{path.name}.before-", original)
            os.fsync(directory_fd)
        _verify_for_trust(plan)
        if not os.path.samestat(os.fstat(directory_fd), path.parent.stat()):
            raise ProjectMigrationError(f"Codex config directory was replaced: {path.parent}")
        current, current_info = _read_config(path)
        if current != original or _config_identity(current_info) != _config_identity(info):
            raise ProjectMigrationError(f"Codex config changed before replacement: {path}")
        if info:
            os.replace(temp.name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        else:
            os.link(temp.name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        temp.unlink(missing_ok=True)
    try:
        os.fsync(directory_fd)
    except OSError as exc:
        recovery = f"; original backup: {backup}" if backup else ""
        raise ProjectMigrationError(f"Config replaced but directory sync failed: {path}{recovery}") from exc
    return backup


def update_codex_trust_paths(
    plan: MigrationPlan,
    config_path: Path,
    execute: bool = False,
    trust_level: str | None = None,
    *,
    include_workspace: bool = False,
) -> TrustResult:
    """Transfer explicit trust; grant new project or workspace trust only when requested."""
    if trust_level is not None and trust_level not in TRUST_LEVELS:
        raise ProjectMigrationError(f"Invalid trust level: {trust_level!r}")
    if include_workspace and (trust_level is None or not plan.projects):
        raise ProjectMigrationError("Workspace trust requires an explicit level and a nonempty verified plan")
    config_path = config_path.expanduser().absolute()
    config_path = config_path.parent.resolve() / config_path.name

    def prepare() -> tuple[bytes, os.stat_result | None, bytes, tuple[TrustChange, ...]]:
        _verify_for_trust(plan)
        original, info = _read_config(config_path)
        candidate, changes = _prepare_config(original, plan, trust_level, include_workspace)
        return original, info, candidate, changes

    try:
        if not execute:
            _, _, _, changes = prepare()
            message = f"{len(changes)} trust settings to change" if changes else "No trust settings to change"
            return TrustResult("trust", str(config_path), "dry-run", message, changes)

        if not config_path.parent.exists():
            _, _, _, changes = prepare()
            if not changes:
                return TrustResult("trust", str(config_path), "unchanged", "No trust settings to change")
            config_path.parent.mkdir(parents=True, exist_ok=True)
        with _open_directory(config_path.parent) as directory_fd:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            original, info, candidate, changes = prepare()
            if not changes:
                return TrustResult("trust", str(config_path), "unchanged", "No trust settings to change")
            backup = _replace_config(config_path, original, info, candidate, directory_fd, plan)
    except (OSError, ValueError) as exc:
        raise ProjectMigrationError(f"Cannot update Codex config {config_path}: {exc}") from exc
    message = f"Changed {len(changes)} trust settings"
    if backup:
        message += f"; backup: {backup}"
    return TrustResult("trust", str(config_path), "updated", message, changes)


def _print_results(results: Sequence[OperationResult]) -> None:
    print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="Inventory Git roots and save a new plan")
    plan.add_argument("--source", action="append", required=True, help="Source root to scan")
    plan.add_argument("--destination", required=True, help="Destination workspace root")
    plan.add_argument("--max-depth", type=int, default=4)
    plan.add_argument("--output", type=Path, help="Create a private JSON file at this unused path")

    execute = sub.add_parser("execute", help="Preview or move the repositories in a saved plan")
    execute.add_argument("--plan", type=Path, required=True)
    execute.add_argument("--execute", action="store_true", help="Actually move directories")

    verify = sub.add_parser("verify", help="Verify repository identity and Git usability")
    verify.add_argument("--plan", type=Path, required=True)

    trust = sub.add_parser("trust", help="Transfer explicit trust settings after verification")
    trust.add_argument("--plan", type=Path, required=True)
    trust.add_argument("--config", type=Path, default="~/.codex/config.toml")
    trust.add_argument("--trust-level", choices=TRUST_LEVELS, help="Add this level only to projects without a setting")
    trust.add_argument("--include-workspace", action="store_true", help="Also set the workspace to the explicit level")
    trust.add_argument("--execute", action="store_true", help="Actually write config")

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "plan":
            plan = build_migration_plan([Path(source) for source in args.source], Path(args.destination), args.max_depth)
            _write_plan_json(plan, args.output)
            return 2 if plan.errors else 0

        plan = _plan_from_json(args.plan)
        if args.command == "execute":
            results = execute_migration_plan(plan, execute=args.execute)
            success = {"dry-run", "already-moved", "moved"}
        elif args.command == "verify":
            results = verify_migration_plan(plan)
            success = {"ok"}
        else:
            result = update_codex_trust_paths(plan, args.config, execute=args.execute, trust_level=args.trust_level,
                                              include_workspace=args.include_workspace)
            results, success = [result], {"dry-run", "unchanged", "updated"}
        _print_results(results)
        return int(any(result.status not in success for result in results))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"project_migrator: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
