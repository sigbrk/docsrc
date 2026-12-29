"""Directory-descriptor-relative verified deletion and restart-safe quarantine.

No directory tree is recursively removed. Moving a file before unlinking it
preserves unexpected edits instead of replacing or deleting them blindly.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Iterator

from .commands import IntegrityError

@contextmanager
def directory(root: Path, parts: tuple[str,...]) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root,flags)
    try:
        for part in parts:
            if part in {"",".",".."} or "/" in part or "\\" in part:
                raise IntegrityError("invalid deletion directory component")
            next_fd = os.open(part,flags,dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def path_parts(relative: str) -> tuple[str,...]:
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or path.as_posix()!=relative or ".." in path.parts or "\\" in relative:
        raise IntegrityError("invalid deletion path")
    return path.parts


def exists(fd: int, name: str) -> bool:
    try:
        os.stat(name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def signature(s):
    return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_nlink


def verify_at(fd: int, name: str, digest: str, size: int, *, exclusive: bool = False):
    if type(size) is not int or size < 0:
        raise IntegrityError("invalid deletion manifest size")
    handle = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    with os.fdopen(handle,"rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size!=size or (exclusive and before.st_nlink!=1):
            raise IntegrityError("not a regular exclusively owned file of the registered size")
        from .file_work import current, BULK
        batch = current.get()
        if size >= BULK and batch is not None:
            # Inspect the very same descriptor and name, even when the
            # expensive content verification completed on a worker.
            expected = batch.deletion_proofs.get((before.st_dev, before.st_ino, digest))
            if expected is None:
                raise IntegrityError("deletion file changed after verification")
            named = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if any(signature(s) != expected for s in (before, named)):
                raise IntegrityError("deletion file changed after verification")
            return
        checksum = hashlib.sha256()
        count = 0
        while data:=stream.read(65536):
            count+=len(data)
            if count>size:
                raise IntegrityError("file changed while verifying deletion")
            checksum.update(data)
        after=os.fstat(stream.fileno())
        named=os.stat(name,dir_fd=fd,follow_symlinks=False)
        if signature(before)!=signature(after) or signature(after)!=signature(named) or count!=size or checksum.hexdigest()!=digest:
            raise IntegrityError("file differs from registered deletion manifest")
        return signature(after)


def inspect_file(root: Path, entry: dict, *, exclusive: bool):
    parts=path_parts(entry["path"])
    with directory(root,parts[:-1]) as parent:
        return verify_at(parent,parts[-1],entry["sha256"],entry["size"],exclusive=exclusive)


def quarantine(root: Path, parts: tuple[str,...], operation: str) -> tuple[str,...]:
    # Same root/filesystem as original files. Refuse cross-device moves rather
    # than copy and unlink. The private directory is allocated by the intent.
    with directory(root,parts) as parent:
        name="delete-"+operation
        try:
            os.mkdir(name,mode=0o700,dir_fd=parent)
        except FileExistsError:
            pass
        info=os.stat(name,dir_fd=parent,follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
            raise IntegrityError("unsafe deletion quarantine")
        os.fsync(parent)
    return (*parts,name)


def remove_empty(root: Path, parts: tuple[str,...]) -> None:
    with directory(root,parts[:-1]) as parent:
        try:
            os.rmdir(parts[-1],dir_fd=parent)
        except FileNotFoundError:
            return
        os.fsync(parent)
