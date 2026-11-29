"""Volume evidence, metadata-preserving copies, and private migration records."""

from __future__ import annotations

import ctypes as C
import errno
import fcntl
import hashlib
import json
import os
import stat
import struct
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple


class ProjectMigrationError(RuntimeError):
    """The requested operation cannot establish a safe migration state."""


class InspectionChanged(ProjectMigrationError):
    """An entry's stat evidence changed during traversal."""


DARWIN = sys.platform == "darwin"
LIBC = C.CDLL(None, use_errno=True)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class AttrList(C.Structure):
    _fields_ = [("count", C.c_uint16), ("reserved", C.c_uint16)] + [
        (name, C.c_uint32) for name in ("common", "volume", "directory", "file", "fork")
    ]


def spelling(path: Path) -> Path:
    """Resolve an existing directory's physical spelling, including APFS aliases."""
    path = path.resolve(strict=True)
    if not DARWIN:
        return path
    fd = os.open(path, DIR_FLAGS)
    try:
        result = fcntl.fcntl(fd, 50, bytes(1024))  # Darwin F_GETPATH
    finally:
        os.close(fd)
    return Path(os.fsdecode(result.split(b"\0", 1)[0]))


def _volume_attribute(path: Path, attribute: int, size: int) -> bytes | None:
    if not DARWIN:
        return None
    attrs = AttrList(5, 0, 0, 0x80000000 | attribute, 0, 0, 0)  # ATTR_VOL_INFO
    result = C.create_string_buffer(size)
    get_attrs = LIBC.getattrlist
    get_attrs.argtypes = [C.c_char_p, C.POINTER(AttrList), C.c_void_p, C.c_size_t, C.c_ulong]
    if get_attrs(os.fsencode(path), C.byref(attrs), result, len(result), 0) != 0:
        return None
    return result.raw


def volume_uuid(path: Path) -> str | None:
    result = _volume_attribute(path, 0x40000, 20)  # ATTR_VOL_UUID
    if result is None:
        return None
    value = uuid.UUID(bytes=result[4:])
    return str(value) if value.int else None


def filesystem_type(path: Path) -> str | None:
    result = _volume_attribute(path, 0x100000, 256)  # ATTR_VOL_FSTYPENAME
    if result is None:
        return None
    _, offset, size = struct.unpack_from("=IiI", result)
    return os.fsdecode(result[4 + offset:4 + offset + size].rstrip(b"\0"))


def directory_identity(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ProjectMigrationError(f"Expected a physical directory: {path}")
    birth = getattr(info, "st_birthtime_ns", 0) or int(getattr(info, "st_birthtime", 0) * 1e9)
    return info.st_dev, info.st_ino, birth


def identity_matches(actual, expected, *, persistent=False) -> bool:
    if len(actual) != len(expected):
        return False
    return all(a == b for index, (a, b) in enumerate(zip(actual, expected))
               if not persistent or index % 3 != 0)


def repository_identity(path: Path) -> tuple[int, ...]:
    return tuple(value for item in (path, path / ".git", path / ".git/objects")
                 for value in directory_identity(item))


def _mount_session(path: Path) -> list[str] | None:
    if not sys.platform.startswith("linux"):
        return None
    fd = os.open(path, DIR_FLAGS)
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        mount = next(line.split(":", 1)[1].strip() for line in lines if line.startswith("mnt_id:"))
        return [boot, mount]
    except (OSError, StopIteration):
        return None
    finally:
        os.close(fd)


def volume_evidence(path: Path) -> dict:
    anchor = spelling(path)
    persistent = volume_uuid(anchor)
    evidence = {"uuid": persistent, "anchor": str(anchor), "filesystem": filesystem_type(anchor),
                "identity": list(directory_identity(anchor))}
    if not persistent:
        evidence["mount_session"] = _mount_session(anchor)
    return evidence


def assert_volume(path: Path, evidence: dict) -> None:
    anchor = Path(evidence["anchor"])
    persistent = evidence["uuid"]
    if persistent:
        if not os.path.lexists(anchor):
            raise ProjectMigrationError(f"Planned volume anchor is unavailable (possibly unmounted): {anchor} (expected {persistent})")
        observed = volume_uuid(anchor)
        if observed != persistent:
            raise ProjectMigrationError(f"Volume identity mismatch at {anchor}: expected {persistent}, observed {observed}")
    current = path
    while not os.path.lexists(current):
        current = current.parent
    if spelling(current) != current or not current.is_relative_to(anchor):
        raise ProjectMigrationError(f"Path changed or was redirected since planning: {path}")
    if persistent and (volume_uuid(current) != persistent or volume_uuid(anchor) != persistent):
        raise ProjectMigrationError(f"Volume changed or is no longer mounted: {path} (expected {persistent})")
    if not persistent and (not evidence.get("mount_session")
                           or _mount_session(current) != evidence["mount_session"]):
        raise ProjectMigrationError(f"Cannot confirm the planned volume session for {path}. Inspect it and re-plan.")
    original = evidence["identity"]
    if not identity_matches(directory_identity(anchor), original, persistent=bool(persistent)):
        raise ProjectMigrationError(f"Planned volume anchor was replaced: {anchor}")
    if current.stat().st_dev != anchor.stat().st_dev:
        raise ProjectMigrationError(f"Another mount now intervenes at {path}")


def _mac_metadata(path: Path) -> tuple:
    encoded = os.fsencode(path)
    list_xattr = LIBC.listxattr
    list_xattr.argtypes = [C.c_char_p, C.c_void_p, C.c_size_t, C.c_int]
    list_xattr.restype = C.c_ssize_t
    get_xattr = LIBC.getxattr
    get_xattr.argtypes = [C.c_char_p, C.c_char_p, C.c_void_p, C.c_size_t, C.c_uint32, C.c_int]
    get_xattr.restype = C.c_ssize_t
    size = list_xattr(encoded, None, 0, 1)  # XATTR_NOFOLLOW
    attrs = []
    if size < 0:
        raise OSError(C.get_errno(), "Cannot list extended attributes", str(path))
    if size > 0:
        names = C.create_string_buffer(size)
        if list_xattr(encoded, names, size, 1) != size:
            raise ProjectMigrationError(f"Extended attributes changed while reading {path}")
        for name in sorted(names.raw.rstrip(b"\0").split(b"\0")):
            size = get_xattr(encoded, name, None, 0, 0, 1)
            if size < 0:
                raise OSError(C.get_errno(), "Cannot size extended attribute", str(path))
            value = C.create_string_buffer(size)
            if get_xattr(encoded, name, value, size, 0, 1) != size:
                raise ProjectMigrationError(f"Extended attribute changed while reading {path}")
            attrs.append((name.hex(), hashlib.sha256(value.raw).hexdigest()))

    get_acl = LIBC.acl_get_link_np
    get_acl.argtypes = [C.c_char_p, C.c_int]
    get_acl.restype = C.c_void_p
    LIBC.acl_to_text.argtypes = [C.c_void_p, C.POINTER(C.c_ssize_t)]
    LIBC.acl_to_text.restype = C.c_void_p
    LIBC.acl_free.argtypes = [C.c_void_p]
    acl = get_acl(encoded, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        if C.get_errno() != errno.ENOENT:
            raise OSError(C.get_errno(), "Cannot read ACL", str(path))
        return attrs, None
    try:
        length = C.c_ssize_t()
        text = LIBC.acl_to_text(acl, C.byref(length))
        if not text:
            raise OSError(C.get_errno(), "Cannot serialize ACL", str(path))
        try:
            return attrs, C.string_at(text, length.value).hex()
        finally:
            LIBC.acl_free(text)
    finally:
        LIBC.acl_free(acl)


def sync_dir(path: Path, *, required=False) -> None:
    fd = os.open(path, DIR_FLAGS)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if required or exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(fd)


def mkdir_durable(path: Path, mode: int = 0o777, *, required=False) -> None:
    missing = []
    ancestor = path
    while not os.path.lexists(ancestor):
        missing.append(ancestor)
        ancestor = ancestor.parent
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    for item in reversed(missing):
        sync_dir(item.parent, required=required)


class Tree(NamedTuple):
    digest: str
    estimated_bytes: int
    symlinks: bool
    executable: bool
    ownership: tuple[tuple[int, int, int], ...]
    copy_digest: str
    digests_without_root_xattr: tuple[str, ...]

    def matches_before_rename(self, digest: str) -> bool:
        # Matching the digest with the root attribute omitted proves it was
        # absent before the rename. A replacement or removal cannot match.
        return self.digest == digest or digest in self.digests_without_root_xattr


PROVENANCE = b"com.apple.provenance".hex()
MACL = b"com.apple.macl".hex()
INSPECTION_FIELDS = ("st_dev", "st_ino", "st_size", "st_ctime_ns", "st_mtime_ns")


def _without_xattr(row, attribute):
    metadata = row[5]
    if metadata is None:
        return row
    attrs, acl = metadata
    return (*row[:5], ([item for item in attrs if item[0] != attribute], acl), row[6])


def portable_row(row):
    return _without_xattr(row, PROVENANCE)


def tree(path: Path, allocation: int = 4096, *, contents=True, durable=False, entries=None,
         added_root_xattrs=()) -> Tree:
    """Hash path names, types, contents and required metadata without following links."""
    checksum = hashlib.sha256()
    copy_checksum = hashlib.sha256()
    before_rename_checksums = []
    blocks = 0
    symlinks = executable = False
    hardlinks = {}
    ownership = set()
    root_dev = path.lstat().st_dev

    def visit(entry: Path, relative: str) -> None:
        nonlocal blocks, symlinks, executable
        info = entry.lstat()
        kind = stat.S_IFMT(info.st_mode)
        before = tuple(getattr(info, field) for field in INSPECTION_FIELDS)
        if info.st_dev != root_dev or kind not in (stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK):
            raise ProjectMigrationError(f"Cross-volume copy cannot preserve special or mounted entry: {entry}")
        ownership.add((kind, info.st_uid, info.st_gid))
        blocks += allocation
        if kind == stat.S_IFREG:
            blocks += max(info.st_blocks * 512, ((info.st_size + allocation - 1) // allocation) * allocation)
            executable |= bool(info.st_mode & 0o111)
        symlinks |= kind == stat.S_IFLNK
        if contents:
            payload = None
            if kind == stat.S_IFREG:
                fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as file:
                    opened = os.fstat(file.fileno())
                    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != before[:2]:
                        raise ProjectMigrationError(f"File changed before reading: {entry}")
                    digest = hashlib.file_digest(file, "sha256").hexdigest()
                    if durable:
                        os.fsync(file.fileno())
                first = hardlinks.setdefault(before[:2], relative) if info.st_nlink > 1 else relative
                payload = [digest, first]
            elif kind == stat.S_IFLNK:
                payload = os.readlink(entry)
            row = (relative, info.st_mode, info.st_uid, info.st_gid,
                   getattr(info, "st_flags", 0), _mac_metadata(entry) if DARWIN else None, payload)
            strict = json.dumps(row, ensure_ascii=True).encode() + b"\n"
            portable = json.dumps(portable_row(row), ensure_ascii=True).encode() + b"\n"
            checksum.update(strict)
            copy_checksum.update(portable)
            if not relative and kind == stat.S_IFDIR:
                # Each candidate omits exactly one root attribute and retains
                # every other strict row, including the other root attributes.
                for attribute in added_root_xattrs:
                    alternate = _without_xattr(row, attribute)
                    if alternate != row:
                        before_rename_checksums.append(hashlib.sha256(
                            json.dumps(alternate, ensure_ascii=True).encode() + b"\n"))
            else:
                for candidate in before_rename_checksums:
                    candidate.update(strict)
            if entries is not None:
                entries[relative] = row[1:]
        elif DARWIN:
            _mac_metadata(entry)
        if kind == stat.S_IFDIR:
            for child in sorted(entry.iterdir()):
                visit(child, f"{relative}/{child.name}" if relative else child.name)
            if durable:
                sync_dir(entry)
        after = entry.lstat()
        changed = [field for field, value in zip(INSPECTION_FIELDS, before) if value != getattr(after, field)]
        if changed:
            raise InspectionChanged(f"Source or copy changed during inspection: {entry} ({', '.join(changed)})")

    visit(path, "")
    return Tree(checksum.hexdigest(), blocks, symlinks, executable, tuple(sorted(ownership)), copy_checksum.hexdigest(),
                tuple(candidate.hexdigest() for candidate in before_rename_checksums))


def copy_repository(source: Path, stage: Path) -> None:
    if not DARWIN:
        raise ProjectMigrationError("Cross-volume metadata-preserving copy is supported on macOS")
    copyfile = LIBC.copyfile
    copyfile.argtypes = [C.c_char_p, C.c_char_p, C.c_void_p, C.c_uint32]
    fcopyfile = LIBC.fcopyfile
    fcopyfile.argtypes = [C.c_int, C.c_int, C.c_void_p, C.c_uint32]
    metadata = 7  # COPYFILE_ACL | COPYFILE_STAT | COPYFILE_XATTR
    nofollow = (1 << 18) | (1 << 19)
    origin_device = source.lstat().st_dev
    hardlinks = {}

    def copy_entry(origin: Path, target: Path) -> None:
        info = origin.lstat()
        if info.st_dev != origin_device:
            raise ProjectMigrationError(f"Source mount changed during copy: {origin}")
        if stat.S_ISREG(info.st_mode):
            identity = (info.st_dev, info.st_ino)
            if identity in hardlinks:
                os.link(hardlinks[identity], target, follow_symlinks=False)
                return
            source_fd = os.open(origin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                actual = os.fstat(source_fd)
                if not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino) != identity:
                    raise ProjectMigrationError(f"File changed before copy: {origin}")
                target_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    if fcopyfile(source_fd, target_fd, None, metadata | 8):  # COPYFILE_DATA
                        raise OSError(C.get_errno(), "macOS file and metadata copy failed", str(origin))
                finally:
                    os.close(target_fd)
            finally:
                os.close(source_fd)
            if info.st_nlink > 1:
                hardlinks[identity] = target
            return
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(mode=0o700)
            for child in sorted(origin.iterdir()):
                copy_entry(child, target / child.name)
        elif stat.S_ISLNK(info.st_mode):
            target.symlink_to(os.readlink(origin))
        else:
            raise ProjectMigrationError(f"Special entry appeared during copy: {origin}")
        if copyfile(os.fsencode(origin), os.fsencode(target), None, metadata | nofollow):
            raise OSError(C.get_errno(), "macOS entry metadata copy failed", str(origin))

    copy_entry(source, stage)


def compare_entries(expected, actual):
    count = 0
    for path in sorted(expected.keys() | actual.keys()):
        if path not in expected or path not in actual:
            return f"entry differs: {path or '.'}", 0
        a, b = expected[path], actual[path]
        if a[4] is not None and b[4] is not None:
            count += dict(a[4][0]).get(PROVENANCE) != dict(b[4][0]).get(PROVENANCE)
        left, right = portable_row((path, *a))[1:], portable_row((path, *b))[1:]
        if left != right:
            names = ("type/permissions", "owner", "group", "file flags", "ACL/xattrs", "content or links")
            fields = [name for name, a, b in zip(names, left, right) if a != b]
            return f"{path or '.'}: {', '.join(fields)}", 0
    return None, count


class RecordStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def locked(self):
        mkdir_durable(self.path, 0o700, required=True)
        self._check_directory()
        fd = os.open(self.path, DIR_FLAGS)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _check_directory(self):
        info = self.path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProjectMigrationError(f"Migration state directory must be a private physical directory: {self.path}")

    def read(self, record_id: str) -> dict | None:
        file = self.record_path(record_id)
        if not os.path.lexists(self.path):
            return None
        self._check_directory()
        try:
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ProjectMigrationError(f"Migration record must be a private regular file: {file}")
            try:
                record = json.load(stream)
            except (ValueError, UnicodeError) as exc:
                raise ProjectMigrationError(f"Cannot decode migration record: {file}: {exc}") from exc
        if (not isinstance(record, dict) or record.get("id") != record_id or
                type(record.get("version")) is not int or record["version"] not in (1, 2)):
            raise ProjectMigrationError(f"Invalid migration record: {file}")
        phase = record.get("phase")
        required = {"source", "target", "source_identity", "source_volume", "target_volume", "container", "digest"}
        if phase in ("publish", "retain", "complete"):
            required |= {"target_identity", "container_identity"}
            if record["version"] == 2:
                required |= {"stage_digest", "provenance_count"}
        if phase in ("retain", "complete"):
            required.add("backup")
        if phase == "complete":
            required.add("backup_identity")
        if phase not in ("copying", "publish", "retain", "complete") or not required <= record.keys():
            raise ProjectMigrationError(f"Incomplete or unknown migration record format: {file}")
        if record["version"] == 2 and (record.get("digest_format") != "strict-v1+copy-v2" or
                (phase != "copying" and (type(record["provenance_count"]) is not int or record["provenance_count"] < 0))):
            raise ProjectMigrationError(f"Unknown migration digest format: {file}")
        for key in ("digest", "stage_digest", "target_digest"):
            if key in record and (not isinstance(record[key], str) or len(record[key]) != 64 or
                                  any(ch not in "0123456789abcdef" for ch in record[key])):
                raise ProjectMigrationError(f"Invalid {key} in migration record: {file}")
        for key in ("source", "target", "container", "backup"):
            if key in record and (not isinstance(record[key], str) or not Path(record[key]).is_absolute() or
                                  ".." in Path(record[key]).parts or "\0" in record[key]):
                raise ProjectMigrationError(f"Invalid {key} path in migration record: {file}")
        for key, length in (("source_identity", 9), ("target_identity", 9), ("backup_identity", 9), ("container_identity", 3)):
            if key in record and (not isinstance(record[key], list) or len(record[key]) != length or
                                  any(type(value) is not int or value < 0 for value in record[key])):
                raise ProjectMigrationError(f"Invalid {key} in migration record: {file}")
        for key in ("source_volume", "target_volume"):
            volume = record[key]
            if not isinstance(volume, dict) or not {"uuid", "anchor", "identity"} <= volume.keys():
                raise ProjectMigrationError(f"Invalid {key} in migration record: {file}")
        return record

    def record_path(self, record_id: str) -> Path:
        if len(record_id) != 32 or any(char not in "0123456789abcdef" for char in record_id):
            raise ProjectMigrationError("Invalid migration record ID")
        return self.path / (record_id + ".json")

    def records(self):
        if os.path.lexists(self.path):
            self._check_directory()
            for item in sorted(self.path.glob("*.json")):
                yield self.read(item.stem)

    def write(self, record: dict, *, new=False):
        file = self.record_path(record["id"])
        fd, name = tempfile.mkstemp(dir=self.path, prefix=".pending-")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
                if DARWIN:
                    fcntl.fcntl(stream.fileno(), 51)  # F_FULLFSYNC
            if new:
                os.link(temp, file)
            else:
                os.replace(temp, file)
            sync_dir(self.path, required=True)
        finally:
            temp.unlink(missing_ok=True)


def record_matches(project, record: dict) -> None:
    if (record["source"], record["target"], record["source_identity"],
        record["source_volume"], record["target_volume"]) != (
        project.source, project.destination, list(project.identity), project.source_volume, project.target_volume
    ):
        raise ProjectMigrationError("Migration record does not match the approved plan")
    source, target = Path(project.source), Path(project.destination)
    if Path(record["container"]) != target.parent / (".migration-" + project.operation_id):
        raise ProjectMigrationError("Unexpected staging directory in record")
    if "backup" in record:
        backup = Path(record["backup"])
        if backup.parent != source.parent or not backup.name.startswith(source.name + "-") \
                or not backup.name.endswith("-" + project.operation_id):
            raise ProjectMigrationError("Unexpected rollback path in record")


def check_repository(path, expected, identify):
    if spelling(path) != path or path.is_symlink():
        raise ProjectMigrationError(f"Repository path was redirected: {path}")
    actual = identify(path)
    if not identity_matches(actual, expected, persistent=True):
        raise ProjectMigrationError(f"Repository identity differs from the migration record: {path}")
    return actual


def completed(project, record, identify) -> str:
    source, target = Path(project.source), Path(project.destination)
    record_matches(project, record)
    if record["phase"] != "complete":
        raise ProjectMigrationError(f"Cross-volume migration is incomplete ({record['phase']})")
    check_repository(target, record["target_identity"], identify)
    if os.path.lexists(source) and not (source.is_symlink() and source.exists() and source.samefile(target)):
        raise ProjectMigrationError(f"Original path is occupied or has a dangling link: {source}")
    backup = Path(record["backup"])
    historical = ""
    if record["version"] == 2:
        historical = f" At initial copy verification: {copy_report(record['provenance_count'])}"
    if not os.path.lexists(backup):
        return f"Migration complete. Runbook record retained. Rollback copy is no longer available: {backup}.{historical}"
    if not identity_matches(repository_identity(backup), record["backup_identity"], persistent=True):
        raise ProjectMigrationError(f"Registered rollback copy identity differs: {backup}")
    return f"Migration complete. Retained original: {backup}.{historical}"


def copy_report(count: int) -> str:
    return (f"Only com.apple.provenance differed on {count} entries." if count else
            "No cross-copy metadata or content differences.")


def _probe_ownership(directory: Path, required: Tree) -> None:
    sample = directory / "ownership-sample"
    for kind, owner, group in required.ownership:
        if kind == stat.S_IFDIR:
            sample.mkdir(mode=0o700)
        elif kind == stat.S_IFLNK:
            sample.symlink_to("file")
        else:
            sample.touch(mode=0o600, exist_ok=False)
        try:
            current = sample.lstat()
            if (current.st_uid, current.st_gid) == (owner, group):
                continue
            message = f"Target volume cannot preserve owner UID {owner} and group GID {group} before copy: {directory}"
            try:
                os.chown(sample, owner, group, follow_symlinks=False)
            except OSError as exc:
                raise ProjectMigrationError(f"{message}: {exc.strerror or exc}") from exc
            current = sample.lstat()
            if (current.st_uid, current.st_gid) != (owner, group):
                raise ProjectMigrationError(f"{message}; volume reports UID {current.st_uid}, GID {current.st_gid}")
        finally:
            if kind == stat.S_IFDIR:
                sample.rmdir()
            else:
                sample.unlink()


def _probe(container: Path, required: Tree, rename) -> None:
    first, second = container / "probe", container / "renamed"
    first.mkdir(mode=0o700)
    item = first / "file"
    item.touch(mode=0o600)
    item.chmod(0o700 if required.executable else 0o600)
    if stat.S_IMODE(item.stat().st_mode) != (0o700 if required.executable else 0o600):
        raise ProjectMigrationError(f"Target volume cannot preserve file permissions: {container}")
    if required.symlinks:
        (first / "link").symlink_to("file")
        if os.readlink(first / "link") != "file":
            raise ProjectMigrationError(f"Target volume cannot preserve symbolic links: {container}")
    _probe_ownership(first, required)
    rename(first, second, directory_identity(first))
    item = second / "file"
    item.unlink()
    if required.symlinks:
        (second / "link").unlink()
    second.rmdir()


def transfer(project, store: RecordStore, identify, rename) -> str:
    try:
        return _transfer(project, store, identify, rename)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        try:
            record = store.read(project.operation_id)
            detail = recovery_detail(project, store, record)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as read_error:
            detail = f"Record unavailable: {store.record_path(project.operation_id)}: {read_error}"
        if isinstance(exc, OSError):
            raise OSError(exc.errno, f"{exc}; {detail}") from exc
        raise ProjectMigrationError(f"{exc}; {detail}") from exc


def recovery_detail(project, store, record):
    source, target = Path(project.source), Path(project.destination)
    stage = target.parent / (".migration-" + project.operation_id) / "repository"
    phase = record["phase"] if record else "not recorded"
    backup = record.get("backup", "not recorded") if record else "not recorded"
    publication = "not present at the final pathname"
    if os.path.lexists(target):
        publication = "occupied; publication unconfirmed"
        if record and record.get("target_identity") and not os.path.lexists(stage):
            try:
                if spelling(target) == target and identity_matches(repository_identity(target), record["target_identity"], persistent=True):
                    publication = "recorded target identity present; Git and content not reverified here"
            except (OSError, RuntimeError, ValueError):
                pass
    next_step = (
        "Keep both repositories quiescent. Retry the same plan after resolving the failed check."
        if phase == "retain" and record["version"] == 2 else
        "Retry only after inspection; a partial stage cannot be overwritten or resumed by copying again. "
        "Re-plan from the original only after independently verifying its contents and that no target was published."
    )
    return (f"Phase: {phase}; source: {source} (exists: {os.path.lexists(source)}; content not reverified); "
            f"stage: {stage} (exists: {os.path.lexists(stage)}); final target: {target} "
            f"({publication}); backup: {backup}; "
            f"record: {store.record_path(project.operation_id)}. Preserve all paths. {next_step}")


def _transfer(project, store: RecordStore, identify, rename) -> str:
    """Continue only from a durable phase and its matching on-disk identities."""
    from datetime import date, timedelta

    source, target = Path(project.source), Path(project.destination)

    def current_backup():
        return source.with_name(f"{source.name}-{date.today() + timedelta(days=30)}-{project.operation_id}")

    with store.locked():
        def check_volumes():
            assert_volume(source.parent, project.source_volume)
            assert_volume(target.parent, project.target_volume)

        check_volumes()
        record = store.read(project.operation_id)
        if record:
            record_matches(project, record)
            if record["phase"] == "complete":
                return completed(project, record, identify)
            if record["version"] == 1:
                raise ProjectMigrationError("Legacy v1 incomplete record; automatic cutover disabled")
        else:
            if os.path.lexists(target):
                raise FileExistsError(errno.EEXIST, "Destination already exists", str(target))
            check_repository(source, project.identity, identify)
            fs = os.statvfs(Path(project.target_volume["anchor"]))
            required = tree(source, fs.f_frsize or fs.f_bsize)
            if required.estimated_bytes > fs.f_bavail * (fs.f_frsize or fs.f_bsize):
                raise OSError(errno.ENOSPC, "Estimated copy exceeds available space", str(target))
            container = target.parent / (".migration-" + project.operation_id)
            if os.path.lexists(container):
                raise FileExistsError(errno.EEXIST, "Staging path already exists", str(container))
            record = {"version": 2, "digest_format": "strict-v1+copy-v2", "id": project.operation_id, "phase": "copying",
                      "source": str(source), "target": str(target), "source_identity": list(project.identity),
                      "source_volume": project.source_volume, "target_volume": project.target_volume,
                      "digest": required.digest, "container": str(container)}
            store.write(record, new=True)
            check_volumes()
            mkdir_durable(target.parent)
            check_volumes()
            container.mkdir(mode=0o700)
            record["container_identity"] = directory_identity(container)
            store.write(record)
            _probe(container, required, rename)
            check_volumes()
            copy_repository(source, container / "repository")

        container = Path(record["container"])
        stage = container / "repository"
        if record["phase"] == "copying":
            if (not record.get("container_identity") or not os.path.lexists(container)
                    or not identity_matches(directory_identity(container), record["container_identity"], persistent=True)):
                raise ProjectMigrationError(f"Cannot confirm staging ownership: {container}")
            if not stage.is_dir() or stage.is_symlink():
                raise ProjectMigrationError(f"Copy did not reach a verifiable stage. Source retained: {container}")
            check_repository(source, project.identity, identify)
            expected, actual = {}, {}
            original_tree = tree(source, entries=expected)
            if original_tree.digest != record["digest"]:
                raise ProjectMigrationError(f"Source changed during the copy: {source}")
            staged_tree = tree(stage, durable=True, entries=actual)
            detail, count = compare_entries(expected, actual)
            if detail or staged_tree.copy_digest != original_tree.copy_digest:
                raise ProjectMigrationError(f"Staged copy is incomplete or its metadata differs: {detail or 'copy digest mismatch'}. Stage: {stage}")
            candidate = identify(stage)
            sync_dir(container)
            sync_dir(container.parent)
            record.update(phase="publish", target_identity=candidate, stage_digest=staged_tree.digest,
                          provenance_count=count)
            store.write(record)

        if record["phase"] == "publish":
            check_volumes()
            check_repository(source, project.identity, identify)
            if not os.path.lexists(target):
                if not identity_matches(directory_identity(container), record["container_identity"], persistent=True):
                    raise ProjectMigrationError(f"Staging identity changed: {container}")
                candidate = check_repository(stage, record["target_identity"], identify)
                if tree(stage).digest != record["stage_digest"] or tree(source).digest != record["digest"]:
                    raise ProjectMigrationError("Source or staging content changed before publication")
                rename(stage, target, candidate)
            elif os.path.lexists(stage):
                raise FileExistsError(errno.EEXIST, "Final target is occupied while staging still exists", str(target))
            sync_dir(target.parent)
            actual = check_repository(target, record["target_identity"], identify)
            published_tree = tree(target, added_root_xattrs=(PROVENANCE,))
            if not published_tree.matches_before_rename(record["stage_digest"]) or tree(source).digest != record["digest"]:
                raise ProjectMigrationError("Final target or source differs from the verified copy")
            backup = current_backup()
            if os.path.lexists(backup):
                raise FileExistsError(errno.EEXIST, "Rollback copy path is occupied", str(backup))
            record.update(phase="retain", backup=str(backup), target_identity=actual,
                          target_digest=published_tree.digest)
            store.write(record)

        if record["phase"] != "retain":
            raise ProjectMigrationError(f"Unknown migration phase: {record['phase']}")
        check_volumes()
        backup = Path(record["backup"])
        check_repository(target, record["target_identity"], identify)
        if os.path.lexists(source):
            actual = check_repository(source, project.identity, identify)
            target_digest = record.get("target_digest", record["stage_digest"])
            if tree(target).digest != target_digest or tree(source).digest != record["digest"]:
                raise ProjectMigrationError("Source or target changed before retaining the original")
            # A durable intent may have been prepared on an earlier day.
            # The existing name stays authoritative once the source is gone.
            while True:
                if os.path.lexists(backup):
                    raise FileExistsError(errno.EEXIST, "Rollback copy path is occupied", str(backup))
                proposed = current_backup()
                if proposed == backup:
                    break
                if os.path.lexists(proposed):
                    raise FileExistsError(errno.EEXIST, "Rollback copy path is occupied", str(proposed))
                backup = proposed
                record["backup"] = str(backup)
                store.write(record)
            rename(source, backup, actual)
        sync_dir(source.parent)
        original = check_repository(backup, project.identity, identify)
        if os.path.lexists(source):
            raise ProjectMigrationError(f"Original path is occupied after retaining the original: {source}")
        retained_tree = tree(backup, added_root_xattrs=(PROVENANCE, MACL))
        if not retained_tree.matches_before_rename(record["digest"]):
            raise ProjectMigrationError(f"Cannot verify the retained original: stable digest differs at {backup}")
        check_volumes()
        check_repository(target, record["target_identity"], repository_identity)
        check_repository(backup, original, repository_identity)
        if os.path.lexists(source):
            raise ProjectMigrationError(f"Original path became occupied during retain verification: {source}")
        record.update(phase="complete", backup_identity=original)
        store.write(record)
        if (os.path.lexists(container)
                and identity_matches(directory_identity(container), record["container_identity"], persistent=True)
                and not any(container.iterdir())):
            container.rmdir()
        return (f"Migration complete. Retained original: {backup}. Record: {store.record_path(project.operation_id)}. "
                f"Verified copy: {copy_report(record['provenance_count'])}")
