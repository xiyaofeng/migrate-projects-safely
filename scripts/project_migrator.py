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
import re
import stat
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import unquote, urlsplit

if sys.version_info < (3, 11):
    raise SystemExit("project_migrator requires Python 3.11+. Use the skill's .venv/bin/python if installed.")

import tomllib
import cross_volume as cross
from cross_volume import ProjectMigrationError



@dataclass(frozen=True)
class ProjectRecord:
    source: str
    destination: str
    name: str
    kind: str
    identity: tuple[int, ...] = ()
    method: str = "rename"
    operation_id: str | None = None
    source_volume: dict | None = None
    target_volume: dict | None = None
    source_spellings: tuple[str, ...] = ()
    source_case_sensitive: bool = True
    estimated_bytes: int | None = None
    available_bytes: int | None = None
    retain_original: bool = False


@dataclass(frozen=True)
class MigrationPlan:
    destination_root: str
    projects: list[ProjectRecord]
    skipped: list[str]
    errors: list[str]
    state_dir: str | None = None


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


def _volume_name(name: str, *, case_sensitive: bool, filesystem: str | None) -> str:
    # APFS and HFS compare canonically equivalent Unicode names. Other known
    # formats keep their own spelling rules. Unknown rules remain conservative.
    if filesystem in {"apfs", "hfs", None}:
        name = unicodedata.normalize("NFD", name)
    if case_sensitive:
        return name
    # A one-code-point fold avoids treating names such as ß and ss as aliases.
    return "".join(folded if len(folded := char.casefold()) == 1 else char.lower() for char in name)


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


def _check_git_history(repo: Path, git_dir: Path, root: Path, *git_options: str, history=True) -> None:
    worktree = _git(repo, *git_options, "config", "--null", "--get", "core.worktree", absent_ok=True)
    if worktree:
        _check_git_reference(git_dir, Path(os.fsdecode(worktree[:-1])), root)
    registrations = _git(repo, *git_options, "worktree", "list", "--porcelain", "-z")
    if sum(field.startswith(b"worktree ") for field in registrations.split(b"\0")) != 1:
        raise ProjectMigrationError(f"Repository has linked worktrees: {git_dir}")
    if history:
        _git(repo, *git_options, "-c", f"fsck.skipList={os.devnull}", "fsck", "--full", "--no-dangling")


def _check_git_layout(repo: Path, relocation_root: Path, *, history=True) -> Path:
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
    _check_git_history(repo, git_dir, relocation_root, history=history)
    _git(repo, "ls-files", "--stage", "-z")
    return actual


def _raise_walk_error(error: OSError) -> None:
    raise error


def _check_stored_submodules(root: Path, inspected: set[Path], *, history=True) -> None:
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
                _check_git_history(root, git_dir, root, f"--git-dir={git_dir}", f"--work-tree={root}", history=history)
            elif any((git_dir / name).is_symlink() for name in (*dirs, *files)):
                raise ProjectMigrationError(f"Symlinked Git modules entry: {git_dir}")


def _config_entries(repo: Path, *options: str):
    data = _git(repo, "config", "--null", *options, "--list")
    for item in data.rstrip(b"\0").split(b"\0"):
        key, _, value = item.partition(b"\n")
        yield os.fsdecode(key), os.fsdecode(value)


def _module_entries(repo: Path):
    config = repo / ".gitmodules"
    if not _occupied(config):
        return {}
    if not stat.S_ISREG(config.lstat().st_mode):
        raise ProjectMigrationError(f"Expected a regular .gitmodules file: {config}")
    return dict(_config_entries(repo, "--file", str(config), "--no-includes"))


def _local_url(value: str) -> Path | None:
    if value.startswith("file://"):
        url = urlsplit(value)
        return Path(unquote(url.path)) if url.hostname in (None, "localhost") else None
    if "://" in value or re.match(r"^[^/]+:", value):
        return None
    return Path(value).expanduser() if value else None


def _dependency_rules(directory: Path) -> tuple[bool, str]:
    filesystem = cross.filesystem_type(directory)
    if cross.DARWIN and filesystem:
        try:
            return os.pathconf(directory, 11) == 1, filesystem  # Darwin _PC_CASE_SENSITIVE
        except OSError:
            pass
    return True, "unknown"


def _dependency_name(name: str, rules: tuple[bool, str]) -> str:
    sensitive, filesystem = rules
    return _volume_name(name, case_sensitive=sensitive, filesystem=filesystem)


class _BatchPaths:
    """A read-only view of the approved layout, including a partly finished batch."""

    def __init__(self, workspace: Path, projects: Sequence[ProjectRecord]):
        self.workspace = workspace
        self.rules = _dependency_rules(_existing_ancestor(workspace))
        self.workspace_parts = {part.parent: part for part in (workspace, *workspace.parents)
                                if part.parent != part}
        self.targets = {}
        self.sources = {}
        self.source_identities = {}
        self.source_parents = {}
        for project in projects:
            source, target = Path(project.source), Path(project.destination)
            self.targets[_dependency_name(target.name, self.rules)] = (source, target)
            self.sources[source] = target
            try:
                info = source.lstat()
                if stat.S_ISDIR(info.st_mode):
                    self.source_identities[info.st_dev, info.st_ino] = source
            except FileNotFoundError:
                pass
            if source.parent.is_dir():
                parent = source.parent.stat()
                parent_id = parent.st_dev, parent.st_ino
                if parent_id not in self.source_parents:
                    self.source_parents[parent_id] = (_dependency_rules(source.parent), {})
                rules, names = self.source_parents[parent_id]
                names[_dependency_name(source.name, rules)] = source

    def _workspace_spelling(self, entry: Path) -> Path:
        expected = self.workspace_parts.get(entry.parent)
        if expected is None or expected == entry:
            return entry
        if _occupied(entry):
            return expected if not entry.is_symlink() and expected.exists() and entry.samefile(expected) else entry
        if (not _occupied(expected)
                and _dependency_name(entry.name, self.rules) == _dependency_name(expected.name, self.rules)):
            return expected
        return entry

    def _source_spelling(self, entry: Path) -> Path | None:
        if entry in self.sources:
            return entry
        if not self.sources or not entry.parent.is_dir():
            return None
        parent = entry.parent.stat()
        record = self.source_parents.get((parent.st_dev, parent.st_ino))
        if record is None:
            return None
        rules, names = record
        return names.get(_dependency_name(entry.name, rules))

    def resolve(self, path: Path, *, future: bool = True, source_backing=False) -> os.stat_result | None:
        """Resolve a Git dependency against future or original directory placement."""
        parent = Path(path.anchor)
        pending = deque(path.parts[1:])
        links = 0
        # Each virtual root is backed by the real tree on the other side of its move.
        overlay = None
        while pending:
            part = pending.popleft()
            if part == "..":
                if overlay and parent == overlay[0]:
                    overlay = None
                parent = parent.parent
                continue
            entry = parent / part
            if overlay:
                virtual_root, real_root, virtual_rules, backing_rules = overlay
                directory = real_root / parent.relative_to(virtual_root)
                if virtual_rules != backing_rules:
                    key = _dependency_name(part, virtual_rules)
                    matches = [child.name for child in directory.iterdir()
                               if _dependency_name(child.name, virtual_rules) == key]
                    if len(matches) != 1:
                        return None
                    part = matches[0]
                    entry = parent / part
                backing = directory / part
            else:
                if future:
                    entry = self._workspace_spelling(entry)
                backing = entry
                occupied = _occupied(entry)
                planned = self.targets.get(_dependency_name(entry.name, self.rules)) if (
                    future and entry.parent == self.workspace
                ) else None
                if not occupied:
                    old = self._source_spelling(entry)
                    if future and old is not None:
                        raise ProjectMigrationError(f"Dependency enters a path vacated by this batch: {old}")
                    if old is not None:
                        entry, backing = old, self.sources[old]
                        overlay = (entry, backing, _dependency_rules(old.parent), self.rules)
                if planned:
                    source, target = planned
                    verified_spelling = occupied and target.exists() and not entry.is_symlink() and entry.samefile(target)
                    if (not occupied and not _occupied(target)) or (
                        source_backing and verified_spelling and source.is_dir() and not source.is_symlink()
                    ):
                        entry, backing = target, source
                        overlay = (entry, backing, self.rules, _dependency_rules(backing.parent))

            try:
                info = backing.lstat()
            except FileNotFoundError:
                if overlay or not future or entry not in self.workspace_parts.values():
                    return None
                parent = entry  # Missing workspace parents are created by the move.
                continue
            except NotADirectoryError:
                return None
            if not overlay and future and (removed := self.source_identities.get((info.st_dev, info.st_ino))):
                target = self.sources[removed]
                if entry.parent != self.workspace or not target.exists() or not entry.samefile(target):
                    raise ProjectMigrationError(f"Dependency enters a path vacated by this batch: {removed}")
            if stat.S_ISLNK(info.st_mode):
                links += 1
                if links > 40:
                    return None
                target = Path(os.readlink(backing))
                parts = target.parts
                if target.is_absolute():
                    parent, parts = Path(target.anchor), parts[1:]
                    overlay = None
                pending.extendleft(reversed(parts))
            else:
                if not pending:
                    return info
                if not stat.S_ISDIR(info.st_mode):
                    return None
                parent = entry

        # A terminal link to "." or ".." resolves to the current parent.
        backing = overlay[1] / parent.relative_to(overlay[0]) if overlay else parent
        try:
            return backing.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None


def _check_relocated_paths(repo: Path, root: Path, destination: Path, modules: dict, paths: _BatchPaths) -> None:
    config = dict(_config_entries(repo))
    moved = destination / repo.relative_to(root)

    def check(path: Path | None, setting: str) -> None:
        if path is None:
            return
        before = repo / path
        try:
            original = before.stat()
        except (FileNotFoundError, NotADirectoryError):
            # Batch state checks validate any target used to recover the original placement.
            original = paths.resolve(before, future=False)
            if original is None:
                return
        try:
            projected = paths.resolve(moved / path)
            if projected is not None and not os.path.samestat(original, projected) and root in paths.sources:
                # A published cross-volume copy has new inodes before the source is retained.
                # Compare the old dependency with its source-side counterpart; cutover
                # independently checks the actual destination and its copied tree.
                projected = paths.resolve(moved / path, source_backing=True)
        except ProjectMigrationError as exc:
            raise ProjectMigrationError(f"Local path would break after relocation ({setting}): {before}. {exc}") from exc
        if projected is None or not os.path.samestat(original, projected):
            raise ProjectMigrationError(f"Local path would break after relocation ({setting}): {before}")

    hooks = config.get("core.hookspath")
    if hooks:
        check(Path(hooks).expanduser(), "core.hooksPath")
    for key, value in _config_entries(repo):
        if key.startswith("remote.") and key.endswith((".url", ".pushurl")):
            check(_local_url(value), key)
    branch = os.fsdecode(_git(repo, "symbolic-ref", "-q", "--short", "HEAD", absent_ok=True)).rstrip("\n")
    default = config.get(f"branch.{branch}.remote", "origin")
    base_url = config.get(f"remote.{default}.url") if default != "." else None
    for section in (key.removesuffix(".path") for key in modules
                    if key.startswith("submodule.") and key.endswith(".path")):
        key = section + ".url"
        if key in config:
            # Git gives a configured override directly to clone. Only a URL
            # initialized from .gitmodules is resolved against the default remote.
            check(_local_url(config[key]), key)
            continue
        value = modules.get(key, "")
        if value.startswith(("./", "../")) and base_url:
            base = _local_url(base_url)
            check(base / value if base is not None else None, key)
        else:
            check(_local_url(value), key)


def _repo_identity(repo: Path, *, destination: Path | None = None,
                   paths: _BatchPaths | None = None, history: bool = True) -> tuple[int, ...]:
    if repo.is_symlink() or not repo.is_dir() or not (repo / ".git").is_dir():
        raise ProjectMigrationError(f"Expected a standalone Git worktree with a .git directory: {repo}")
    inspected = set()
    known = {}
    for current, dirs, files in os.walk(repo, onerror=_raise_walk_error):
        if ".git" in dirs or ".git" in files:
            worktree = Path(current)
            if worktree != repo:
                parent = next(parent for parent in worktree.parents if parent in known)
                entries = known[parent]
                relative = str(worktree.relative_to(parent))
                links = _git(parent, "ls-files", "--stage", "-z", "--", f":(literal){relative}")
                registered = any(k.startswith("submodule.") and k.endswith(".path") and v == relative
                                 for k, v in entries.items())
                if not registered or not any(
                    record.startswith(b"160000 ") and record.partition(b"\t")[2] == os.fsencode(relative)
                    for record in links.split(b"\0")
                ):
                    raise ProjectMigrationError(f"Independent nested Git repository: {worktree}")
                if ".git" in dirs:
                    raise ProjectMigrationError(f"Old-style submodule has an embedded .git directory: {worktree}")
            inspected.add(_check_git_layout(worktree, repo, history=history))
            known[worktree] = _module_entries(worktree)
            if destination is not None and paths is not None:
                _check_relocated_paths(worktree, repo, destination, known[worktree], paths)
        if ".git" in dirs:
            dirs.remove(".git")
    _check_stored_submodules(repo, inspected, history=history)

    return cross.repository_identity(repo)


def _inventory(source: Path, destination: Path, max_depth: int,
               skipped: list[str], errors: list[str], excluded: Sequence[Path]) -> list[Path]:
    if not source.is_dir():
        raise ProjectMigrationError(f"Source is not a directory: {source}")
    repos = []
    home = Path.home().resolve()
    tools = tuple(home / path for path in (
        ".agents/skills", ".cargo/checkout", ".cargo/git", ".cargo/registry",
        ".cache", ".codex", ".npm", ".nvm", ".pyenv",
    ))
    home_special = tuple(home / name for name in ("Applications", "Library", "Movies", "Music", "Pictures", "Public"))

    def onerror(error: OSError) -> None:
        errors.append(f"Cannot scan {error.filename}: {error.strerror}")

    def exclusion(path: Path) -> str | None:
        if any(_contains(parent, path) for parent in excluded):
            return "explicit exclusion or registered rollback copy"
        if _contains(destination, path) or _contains(SKILL_ROOT, path):
            return "destination or active skill"
        if any(_contains(tool, path) for tool in tools):
            return "tool tree"
        return None

    for current, dirs, files in os.walk(source, onerror=onerror):
        path = Path(current)
        reason = exclusion(path)
        if reason:
            skipped.append(f"{path}: {reason}")
            dirs.clear()
            continue
        if ".git" in dirs or ".git" in files:
            repos.append(path)
            dirs.clear()
            continue
        depth = len(path.relative_to(source).parts)
        for name in sorted(dirs):
            child = path / name
            reason = exclusion(child)
            if reason:
                pass
            elif child.is_symlink():
                reason = "directory symlink"
            elif name.startswith(".") or name in {"node_modules", "__pycache__"} or (
                home.exists() and path.samefile(home)
                and any(known.exists() and child.samefile(known) for known in home_special)
            ):
                reason = "hidden directory or tool tree"
            elif depth >= max_depth:
                reason = "depth limit"
            else:
                try:
                    if not (child / "pyvenv.cfg").is_file():
                        continue
                except OSError as exc:
                    onerror(exc)
                    dirs.remove(name)
                    continue
                reason = "Python virtual environment"
            skipped.append(f"{child}: {reason}")
            dirs.remove(name)
    return repos


def _validate_plan(plan: MigrationPlan, *, allow_errors: bool = False) -> None:
    if plan.errors and not allow_errors:
        raise ProjectMigrationError("Plan contains errors: " + "; ".join(plan.errors))
    root = _absolute_path(plan.destination_root)
    ancestor = _existing_ancestor(root)
    case_sensitive = _case_sensitive(ancestor)
    filesystem = cross.filesystem_type(ancestor)
    names: dict[str, Path] = {}
    sources: list[Path] = []
    conflicts = []
    for project in plan.projects:
        source = _absolute_path(project.source)
        target = _absolute_path(project.destination)
        if (
            project.kind != "git" or not source.name or source.name != project.name
            or target != root / project.name
        ):
            raise ProjectMigrationError(f"Inconsistent project paths: {source} -> {target}")
        if project.method not in {"rename", "copy"}:
            raise ProjectMigrationError(f"Invalid migration method: {project.method}")
        if project.method == "copy" and (
            not cross.DARWIN or not project.operation_id or not project.source_volume or not project.target_volume
            or not project.source_volume.get("uuid") or not project.target_volume.get("uuid")
            or project.source_volume["uuid"] == project.target_volume["uuid"]
        ):
            raise ProjectMigrationError("Cross-volume plan requires distinct, persistent volume identities on macOS")
        key = _volume_name(project.name, case_sensitive=case_sensitive, filesystem=filesystem)
        if key in names:
            conflicts.append(f"Destination name collision: {names[key]} and {source}")
        names[key] = source
        sources.append(source)
    for index, source in enumerate(sources):
        # A completed move may have an old-path symlink pointing at its destination.
        # Such an alias cannot serve as a source; _state checks its exact target.
        if source.is_relative_to(root) or (not source.is_symlink() and _contains(root, source)):
            conflicts.append(f"Source is already under the destination: {source}")
        if _contains(source, root) or _contains(source, SKILL_ROOT):
            conflicts.append(f"Source contains the destination or active skill: {source}")
        for other in sources[:index]:
            if _contains(other, source) or _contains(source, other):
                conflicts.append(f"Overlapping migration sources: {other} and {source}")
    if conflicts:
        raise ProjectMigrationError("; ".join(conflicts))


def _absolute_path(value: str) -> Path:
    if not isinstance(value, str) or "\0" in value:
        raise ProjectMigrationError("Plan paths must be absolute path strings")
    path = Path(value)
    if not path.is_absolute() or str(path) != value or ".." in path.parts or path.anchor != "/":
        raise ProjectMigrationError(f"Plan path must be absolute and normalized: {value!r}")
    return path


def _store(state_dir: str | Path | None = None) -> cross.RecordStore:
    default = Path.home() / ".local/state/migrate-projects-safely"
    path = Path(state_dir or os.environ.get("PROJECT_MIGRATOR_STATE_DIR") or default).expanduser().absolute()
    return cross.RecordStore(path.parent.resolve() / path.name)


def _rollback_exclusions(store: cross.RecordStore, errors: list[str], sources: Sequence[Path], skipped: list[str]) -> list[Path]:
    excluded = []
    try:
        for record in store.records():
            if not record.get("backup"):
                continue
            backup = Path(record["backup"])
            try:
                if not _occupied(backup):
                    continue
                excluded.append(backup)
                cross.assert_volume(backup.parent, record["source_volume"])
                identity = record.get("backup_identity", record["source_identity"])
                if not cross.identity_matches(cross.repository_identity(backup), identity, persistent=True):
                    raise ProjectMigrationError(f"Registered rollback copy identity differs: {backup}")
            except (OSError, ValueError, TypeError, KeyError, ProjectMigrationError) as exc:
                if any(_contains(root, backup) or _contains(backup, root) for root in sources):
                    errors.append(str(exc))
                else:
                    skipped.append(f"Warning: unrelated registered rollback copy: {backup}: {exc}")
    except (OSError, ValueError, TypeError, KeyError, ProjectMigrationError) as exc:
        errors.append(f"Cannot inspect rollback records: {exc}")
    return excluded


def build_migration_plan(
    sources: Sequence[Path], destination: Path, max_depth: int = 4, *,
    exclude: Sequence[Path] = (), state_dir: Path | None = None,
) -> MigrationPlan:
    """Inventory Git roots and bind the paths and volumes for an approved move."""
    if max_depth < 0:
        raise ProjectMigrationError("max_depth must be non-negative")
    try:
        requested = destination.expanduser().absolute()
        existing = _existing_ancestor(requested)
        ancestor = cross.spelling(existing)
        root = ancestor / requested.relative_to(existing)
        source_inputs = [(item.expanduser().absolute(), cross.spelling(item.expanduser())) for item in sources]
        excluded = [item.expanduser().resolve() for item in exclude]
        target_volume = cross.volume_evidence(ancestor)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProjectMigrationError(f"Cannot resolve a plan path: {exc}") from exc

    skipped: list[str] = []
    errors: list[str] = []
    store = _store(state_dir)
    excluded.extend(_rollback_exclusions(store, errors, [source for _, source in source_inputs], skipped))
    repos: dict[Path, set[str]] = {}
    for original, source in source_inputs:
        try:
            for path in _inventory(source, root, max_depth, skipped, errors, excluded):
                repo = cross.spelling(path)
                repos.setdefault(repo, set()).add(str(original / path.relative_to(source)))
        except OSError as exc:
            errors.append(f"Cannot scan {source}: {exc}")

    projects = []
    discovered = [ProjectRecord(str(repo), str(root / repo.name), repo.name, "git") for repo in sorted(repos)]
    try:
        _validate_plan(MigrationPlan(str(root), discovered, [], []), allow_errors=True)
    except ProjectMigrationError as exc:
        errors.append(str(exc))
    paths = _BatchPaths(root, discovered)
    for repo, aliases in sorted(repos.items()):
        target = root / repo.name
        try:
            identity = _repo_identity(repo, destination=target, paths=paths)
            source_volume = cross.volume_evidence(repo.parent)
            if identity[0] != repo.parent.stat().st_dev:
                raise ProjectMigrationError(f"Repository root is itself a mount: {repo}")
            method = "rename" if identity[0] == ancestor.stat().st_dev else "copy"
            estimated = available = None
            if method == "copy":
                if not cross.DARWIN or not source_volume["uuid"] or not target_volume["uuid"]:
                    raise ProjectMigrationError(f"Cross-volume move lacks supported metadata or persistent volume evidence: {repo}")
                if cross.volume_uuid(_existing_ancestor(store.path)) == target_volume["uuid"]:
                    raise ProjectMigrationError(f"Keep the migration state directory off the destination volume ({target_volume['uuid']}): {store.path}. Choose --state-dir PATH on another volume, outside the source repository.")
                if _contains(repo, store.path):
                    raise ProjectMigrationError("Keep the migration state directory outside the source repository")
                name_limit = os.pathconf(repo.parent, "PC_NAME_MAX")
                if name_limit > 0 and len(os.fsencode(repo.name)) + 44 > name_limit:
                    raise ProjectMigrationError(f"Rollback name would exceed the source volume limit: {repo.name}")
                fs = os.statvfs(ancestor)
                unit = fs.f_frsize or fs.f_bsize
                estimated = cross.tree(repo, unit, contents=False).estimated_bytes
                available = fs.f_bavail * unit
                if estimated > available:
                    errors.append(f"Estimated copy exceeds available space: {repo}")
            projects.append(ProjectRecord(
                str(repo), str(target), repo.name, "git", identity, method,
                uuid.uuid4().hex if method == "copy" else None, source_volume, target_volume,
                tuple(sorted(aliases)), _case_sensitive(repo.parent) if cross.DARWIN else True,
                estimated, available, method == "copy",
            ))
            if _occupied(target):
                errors.append(f"Destination collision: {target}")
        except (ProjectMigrationError, OSError) as exc:
            errors.append(str(exc))

    return MigrationPlan(str(root), projects, sorted(set(skipped)), errors, str(store.path))


def _require_identity(project: ProjectRecord) -> None:
    if not project.identity:
        raise ProjectMigrationError("Legacy plan has no repository identity. Create a new plan from the sources.")
    if len(project.identity) != 9 or any(type(value) is not int or value < 0 for value in project.identity):
        raise ProjectMigrationError(f"Invalid repository identity: {project.source}")


def _check_location(repo: Path, project: ProjectRecord, paths: _BatchPaths, *, history=True) -> None:
    if cross.spelling(repo) != repo or repo.is_symlink():
        raise ProjectMigrationError(f"Repository path is redirected: {repo}")
    actual = _repo_identity(repo, destination=Path(project.destination), paths=paths, history=history)
    if not cross.identity_matches(actual, project.identity, persistent=bool(
        project.source_volume and project.source_volume.get("uuid")
    )):
        raise ProjectMigrationError(f"Repository identity differs from the plan: {repo}")


def _state(project: ProjectRecord, paths: _BatchPaths, *, moving: bool, store=None, history=True) -> OperationResult:
    source, target = Path(project.source), Path(project.destination)
    action = "move" if moving else "verify"

    def result(status: str, message: str) -> OperationResult:
        return OperationResult(action, str(target), status, message)

    try:
        _require_identity(project)
        source_error = None
        try:
            if project.source_volume:
                cross.assert_volume(source.parent, project.source_volume)
        except (OSError, ProjectMigrationError) as exc:
            source_error = exc
        try:
            if project.target_volume:
                cross.assert_volume(target.parent, project.target_volume)
        except (OSError, ProjectMigrationError) as exc:
            return result("unsafe", str(exc))
        if project.method == "copy":
            try:
                record = store.read(project.operation_id)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
                return result("bad", f"Record unreadable: {store.record_path(project.operation_id)}: {exc}")
            if source_error:
                if record and record["phase"] == "complete":
                    cross.record_matches(project, record)
                    cross.check_repository(target, record["target_identity"], lambda path: _repo_identity(
                        path, destination=target, paths=paths, history=True))
                    return result("unsafe", f"Target identity and Git verified; source volume/path not verified: {source_error}")
                return result("unsafe", f"Source volume/path not verified: {source_error}; record {'incomplete' if record else 'unavailable'}: {store.record_path(project.operation_id)}")
            if record:
                cross.record_matches(project, record)
                if record["phase"] == "complete":
                    message = cross.completed(project, record, lambda path: _repo_identity(
                        path, destination=target, paths=paths, history=history
                    ))
                    return result("already-moved" if moving else "ok", message)
                if moving and source.is_dir() and _contains(source, Path.cwd()):
                    return result("unsafe", f"Run outside the source working directory: {source}")
                phase = record["phase"]
                if record["version"] == 1:
                    evidence = []
                    for candidate, expected in ((source, record["source_identity"]),
                                                (target, record.get("target_identity")),
                                                (Path(record["backup"]) if record.get("backup") else None,
                                                 record["source_identity"])):
                        if candidate is not None and expected and _occupied(candidate):
                            try:
                                cross.check_repository(candidate, expected, lambda path: _repo_identity(
                                    path, destination=target, paths=paths, history=True))
                                evidence.append(f"Identity and Git verified at {candidate}; legacy digest not reverified")
                            except (OSError, RuntimeError, ValueError) as exc:
                                evidence.append(f"Cannot confirm {candidate}: {exc}")
                    return result("incomplete", "Legacy v1 incomplete record; automatic cutover disabled. " +
                                  "; ".join(evidence) + ". " + cross.recovery_detail(project, store, record))
                if moving:
                    if source.is_dir():
                        _check_location(source, project, paths, history=False)
                    elif phase == "retain" and target.is_dir():
                        cross.check_repository(target, record["target_identity"], lambda path: _repo_identity(
                            path, destination=target, paths=paths, history=False
                        ))
                if phase == "publish":
                    phase = "target pathname occupied; publication needs verification" if _occupied(target) else "staged; publication pending"
                elif phase == "retain":
                    phase = "source pathname vacant; retained original needs verification" if not _occupied(source) else "source rename pending"
                return result("dry-run" if moving else "incomplete",
                              f"{phase}. {cross.recovery_detail(project, store, record)}")
            if _occupied(target):
                return result("collision", f"Unrecorded destination exists: {target}")
            if not moving:
                return result("incomplete", "No durable completion record for cross-volume migration")
            _check_location(source, project, paths, history=history)
            if _contains(source, Path.cwd()):
                return result("unsafe", f"Run outside the source working directory: {source}")
            return result("dry-run", f"Copy, verify, publish, and retain original: {source} -> {target}")
        if source_error:
            return result("unsafe", str(source_error))
        if _occupied(target):
            if _occupied(source) and not (source.is_symlink() and source.exists() and source.samefile(target)):
                return result("collision", f"Source and destination both exist: {source} -> {target}")
            _check_location(target, project, paths, history=history)
            return result("already-moved" if moving else "ok", f"Verified Git repository identity from {source}")
        if not moving or not _occupied(source):
            return result("missing", f"Destination or source is missing: {source} -> {target}")
        _check_location(source, project, paths, history=history)
        if _contains(source, Path.cwd()):
            return result("unsafe", f"Run outside the source working directory: {source}")
        ancestor = _existing_ancestor(target.parent)
        if not ancestor.is_dir() or ancestor.resolve(strict=True) != ancestor:
            return result("unsafe", f"Unsafe destination ancestor: {ancestor}")
        if source.stat().st_dev != ancestor.stat().st_dev or source.stat().st_dev != source.parent.stat().st_dev:
            return result("unsupported", f"Cross-filesystem move is unsupported: {source} -> {target}")
        return result("dry-run", f"{source} -> {target}")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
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
    store = _store(plan.state_dir)
    paths = _BatchPaths(Path(plan.destination_root), plan.projects)
    states = []
    for project in plan.projects:
        state = _state(project, paths, moving=True, store=store, history=not execute)
        if execute and state.status == "already-moved":
            state = _state(project, paths, moving=True, store=store)
        states.append(state)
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
            if project.method == "copy":
                def identify(path):
                    return _repo_identity(path, destination=target if path in (source, target) else None, paths=paths)

                message = cross.transfer(project, store, identify, _rename_exclusive)
                current = OperationResult("move", str(target), "moved", message)
                results.append(current)
                continue
            root = target.parent
            if root.resolve() != root:
                raise ProjectMigrationError(f"Destination workspace was redirected: {root}")
            current = _state(project, paths, moving=True, store=store)
            if current.status == "dry-run":
                root.mkdir(parents=True, exist_ok=True)
                if project.target_volume:
                    cross.assert_volume(root, project.target_volume)
                _rename_exclusive(source, target, (source.parent.stat().st_dev, *project.identity[1:]))
                verified = _state(project, paths, moving=False, store=store)
                if verified.status != "ok":
                    raise ProjectMigrationError(f"Rename completed, but verification failed: {verified.message}")
                current = OperationResult("move", str(target), "moved", state.message)
        except OSError as exc:
            status = {errno.EEXIST: "collision", errno.EXDEV: "unsupported", errno.ENOTSUP: "unsupported",
                      errno.ENOSYS: "unsupported"}.get(exc.errno, "failed")
            current = OperationResult("move", str(target), status, f"{source} -> {target}: {exc}")
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            current = OperationResult("move", str(target), "failed", str(exc))
        blocked = current.status not in {"moved", "already-moved"}
        results.append(current)
    return results


def verify_migration_plan(plan: MigrationPlan) -> list[OperationResult]:
    """Verify Git usability, repository identity, and source vacancy or a valid old-path alias."""
    _validate_plan(plan)
    store = _store(plan.state_dir)
    paths = _BatchPaths(Path(plan.destination_root), plan.projects)
    return [_state(project, paths, moving=False, store=store) for project in plan.projects]


def _plan_from_json(path: Path) -> MigrationPlan:
    path = path.expanduser()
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
        return MigrationPlan(raw["destination_root"], records, skipped, errors, raw.get("state_dir"))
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
    output = output.expanduser()
    temp = _write_temp(output.parent, ".migration-plan-", content.encode("utf-8"))
    try:
        os.link(temp, output)  # Atomic create; even a dangling symlink counts as occupied.
    finally:
        temp.unlink()


def _link_endpoints(path: Path):
    """Yield terminal spellings along a symlink chain, even when the old path is gone."""
    if not path.is_absolute():
        return
    parent = Path(path.anchor)
    pending = deque(path.parts[1:])
    followed = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            parent = parent.parent
            if followed and not pending:
                yield parent
            continue
        entry = parent / part
        if followed and not pending:
            yield entry
        try:
            link = Path(os.readlink(entry))
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EINVAL):
                raise
            parent = entry
        else:
            followed += 1
            if followed > 40:
                return
            parts = link.parts
            if link.is_absolute():
                parent, parts = Path(link.anchor), parts[1:]
            pending.extendleft(reversed(parts))
            if not pending:
                yield parent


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

    def directory_alias(key: str, path: str) -> bool:
        if key == path:
            return True
        candidate = Path(key)
        if not candidate.is_absolute():
            return False
        if candidate.is_dir():
            return candidate.samefile(path)
        if (cross.DARWIN and _name_key(key) == _name_key(path)
                and not _case_sensitive(Path(path))):
            raise ProjectMigrationError(f"Cannot verify whether project key is a target alias: {key}")
        return False

    def old_spelling(key: str, project: ProjectRecord) -> bool:
        if key == project.source or key in project.source_spellings:
            return True
        path, source = Path(key), Path(project.source)
        if not path.is_absolute():
            return False
        if not project.source_volume:
            if (cross.DARWIN and _name_key(path.name) == _name_key(source.name)
                    and path.parent.is_dir() and path.parent.samefile(source.parent)
                    and (not path.exists() or (source.is_symlink() and source.samefile(path)))):
                raise ProjectMigrationError(f"Legacy plan cannot establish old source alias: {key}")
            return False
        def source_name(value):
            fs = project.source_volume.get("filesystem") if cross.DARWIN else "linux"
            return _volume_name(value, case_sensitive=project.source_case_sensitive, filesystem=fs)

        if source_name(path.name) != source_name(source.name):
            if (not project.source_volume.get("filesystem") and _name_key(path.name) == _name_key(source.name)
                    and path.parent.is_dir() and path.parent.samefile(source.parent)
                    and (not path.exists() or (source.is_symlink() and source.samefile(path)))):
                raise ProjectMigrationError(f"Unknown volume name rules for possible old source alias: {key}")
            return False
        if path.exists() and not (source.is_symlink() and source.exists() and source.samefile(path)):
            return False
        if path.parent.is_dir():
            return path.parent.samefile(source.parent)
        if _name_key(str(path.parent)) == _name_key(str(source.parent)):
            raise ProjectMigrationError(f"Cannot verify whether project key is an old source alias: {key}")
        return False

    def agree(paths: list[str], label: str) -> str | None:
        levels = {value for path in paths if (value := explicit(path)) is not None}
        if len(levels) > 1:
            raise ProjectMigrationError(f"Conflicting trust levels for equivalent {label} keys: {paths}")
        return next(iter(levels), None)

    changes = []
    old_keys = {}
    keys = list(projects)
    for project in plan.projects:
        old_keys[project.source] = [key for key in keys if old_spelling(key, project)]
    claimed = [key for group in old_keys.values() for key in group]
    if len(set(claimed)) != len(claimed):
        raise ProjectMigrationError("A project config key matches multiple old sources")
    current_keys = [key for key in keys if key not in claimed]
    for key in current_keys:
        entry = projects[key]
        if not isinstance(entry, dict) or "trust_level" not in entry:
            continue
        for endpoint in _link_endpoints(Path(key)):
            source = next((project.source for project in plan.projects if old_spelling(str(endpoint), project)), None)
            if source is not None:
                raise ProjectMigrationError(
                    f"Unrecorded Codex trust alias {key} leads to old source {source}. "
                    "Review its original identity and update the configuration explicitly."
                )
    for project in plan.projects:
        sources = old_keys[project.source]
        old = agree(sources, "source")
        targets = [key for key in current_keys if directory_alias(key, project.destination)]
        new = agree(targets, "target")
        desired = new or old or trust_level
        if explicit(project.destination) is None and desired is not None:
            action = "alias" if new is not None else "transfer" if old is not None else "add"
            origin = next((key for key in targets if explicit(key) == new), None) if new is not None else next(
                (key for key in sources if explicit(key) == old), None
            ) if old is not None else None
            changes.append(TrustChange(action, project.destination, None, desired,
                                       origin))
        if old is not None:
            changes.extend(TrustChange("remove", key, old, None) for key in sources if explicit(key) is not None)
    if include_workspace:
        paths = [key for key in current_keys if directory_alias(key, plan.destination_root)]
        value = agree(paths, "workspace")
        if explicit(plan.destination_root) is None:
            origin = next((key for key in paths if explicit(key) == value), None) if value else None
            changes.append(TrustChange("alias" if value else "add", plan.destination_root, None,
                                       value or trust_level, origin))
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
    if path.is_symlink():
        raise ProjectMigrationError(f"Config is a symbolic link. Pass the actual configuration file path: {path}")
    try:
        with _open_regular(path) as config:
            info = os.fstat(config.fileno())
            original = config.read()
            if _config_identity(os.fstat(config.fileno())) != _config_identity(info):
                raise ProjectMigrationError(f"Codex config changed while reading: {path}")
            return original, info
    except FileNotFoundError:
        return b"", None


def _verify_for_trust(plan: MigrationPlan, *, history=True) -> None:
    _validate_plan(plan)
    store = _store(plan.state_dir)
    paths = _BatchPaths(Path(plan.destination_root), plan.projects)
    failures = [result for project in plan.projects
                if (result := _state(project, paths, moving=False, store=store, history=history)).status != "ok"]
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
    except (OSError, RuntimeError, ValueError) as exc:
        recovery = f" Original backup: {backup}." if backup else ""
        raise ProjectMigrationError(f"Config was not replaced: {exc}.{recovery}") from exc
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
        _verify_for_trust(plan, history=not execute)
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
                _verify_for_trust(plan)
                return TrustResult("trust", str(config_path), "unchanged", "No trust settings to change")
            config_path.parent.mkdir(parents=True, exist_ok=True)
        with _open_directory(config_path.parent) as directory_fd:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            original, info, candidate, changes = prepare()
            if not changes:
                _verify_for_trust(plan)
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
    plan.add_argument("--exclude", type=Path, action="append", default=[], help="Exclude this path from inventory")
    plan.add_argument("--state-dir", type=Path, help="Private persistent migration record directory")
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
            plan = build_migration_plan([Path(source) for source in args.source], Path(args.destination), args.max_depth,
                                        exclude=args.exclude, state_dir=args.state_dir)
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
